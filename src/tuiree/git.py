from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from tuiree.config import Config, Repository, expand
from tuiree.process import CommandError, run


@dataclass
class Worktree:
    path: Path
    branch: str = ""
    head: str = ""
    bare: bool = False
    locked: bool = False
    prunable: bool = False
    dirty: int = 0
    ahead: int = 0
    behind: int = 0
    upstream: str = ""
    error: str = ""

    @property
    def label(self) -> str:
        return self.branch or ("(bare)" if self.bare else f"(detached {self.head[:8]})")


def parse_worktrees(output: str) -> list[Worktree]:
    """Parse -z porcelain, including spaces/newlines in worktree paths."""
    result: list[Worktree] = []
    current: Worktree | None = None
    for item in output.split("\0"):
        if not item:
            continue
        key, _, value = item.partition(" ")
        if key == "worktree":
            current = Worktree(Path(value))
            result.append(current)
        elif current:
            if key == "branch":
                current.branch = value.removeprefix("refs/heads/")
            elif key == "HEAD":
                current.head = value
            elif key in {"bare", "locked", "prunable"}:
                setattr(current, key, True)
    return result


async def repository_root(path: Path) -> Path:
    root = await run("git", "rev-parse", "--show-toplevel", cwd=path)
    return Path(root.strip()).resolve()


async def default_base(repo: Repository) -> str:
    if repo.base:
        return repo.base
    try:
        return (
            await run(
                "git", "symbolic-ref", "--short", "refs/remotes/origin/HEAD", cwd=repo.directory
            )
        ).strip()
    except CommandError:
        for candidate in ("main", "master"):
            try:
                await run(
                    "git", "rev-parse", "--verify", f"{candidate}^{{commit}}", cwd=repo.directory
                )
                return candidate
            except CommandError:
                pass
        return "HEAD"


async def list_worktrees(repo: Repository) -> list[Worktree]:
    trees = parse_worktrees(
        await run("git", "worktree", "list", "--porcelain", "-z", cwd=repo.directory)
    )
    for tree in trees:
        if tree.bare or tree.prunable:
            continue
        try:
            status = await run("git", "status", "--porcelain=v1", "-z", cwd=tree.path)
            entries = iter(status.split("\0"))
            for entry in entries:
                if entry:
                    tree.dirty += 1
                    if "R" in entry[:2] or "C" in entry[:2]:
                        next(entries, None)
            try:
                tree.upstream = (
                    await run("git", "rev-parse", "--abbrev-ref", "@{upstream}", cwd=tree.path)
                ).strip()
                counts = await run(
                    "git",
                    "rev-list",
                    "--left-right",
                    "--count",
                    "HEAD...@{upstream}",
                    cwd=tree.path,
                )
                tree.ahead, tree.behind = map(int, counts.split())
            except CommandError:
                pass
        except CommandError as error:
            tree.error = str(error)
    return trees


def worktree_destination(config: Config, repo: Repository, branch: str) -> Path:
    root = expand(repo.worktrees_path or config.worktrees_path) / repo.name
    destination = (root / branch).resolve()
    if not destination.is_relative_to(root.resolve()) or destination == root.resolve():
        raise ValueError("Branch must resolve to a path inside the worktree directory")
    return destination


async def create_worktree(config: Config, repo: Repository, branch: str, base: str) -> Worktree:
    branch = branch.strip()
    base = base.strip()
    if not branch or branch.startswith("-"):
        raise ValueError("Enter a valid new branch name")
    if not base or base.startswith("-"):
        raise ValueError("Enter a valid base ref")
    await run("git", "check-ref-format", "--branch", branch, cwd=repo.directory)
    await run("git", "rev-parse", "--verify", f"{base}^{{commit}}", cwd=repo.directory)
    destination = worktree_destination(config, repo, branch)
    if destination.exists():
        raise ValueError(f"Path already exists: {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    await run("git", "worktree", "add", "-b", branch, str(destination), base, cwd=repo.directory)
    return Worktree(destination, branch=branch)


async def remove_worktree(repo: Repository, tree: Worktree) -> None:
    trees = parse_worktrees(
        await run("git", "worktree", "list", "--porcelain", "-z", cwd=repo.directory)
    )
    if not trees or tree.path.resolve() == trees[0].path.resolve():
        raise ValueError("The primary checkout cannot be removed")
    if tree.path.resolve() == repo.directory:
        raise ValueError("The registered repository cannot be removed")
    # Git rechecks cleanliness and locks at deletion time; never force it.
    await run("git", "worktree", "remove", "--", str(tree.path), cwd=repo.directory)
