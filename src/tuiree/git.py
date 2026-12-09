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


@dataclass(frozen=True)
class RemoteBranch:
    remote: str
    branch: str

    @property
    def ref(self) -> str:
        return f"{self.remote}/{self.branch}"


async def list_remote_branches(repo: Repository) -> list[RemoteBranch]:
    remotes = sorted(
        (await run("git", "remote", cwd=repo.directory)).splitlines(), key=len, reverse=True
    )
    output = await run(
        "git",
        "for-each-ref",
        "--sort=refname",
        "--format=%(refname)%09%(symref)",
        "refs/remotes/",
        cwd=repo.directory,
    )
    branches = []
    for line in output.splitlines():
        ref, _, symbolic = line.partition("\t")
        if symbolic:
            continue
        ref = ref.removeprefix("refs/remotes/")
        for remote in remotes:
            if ref.startswith(f"{remote}/"):
                branches.append(RemoteBranch(remote, ref[len(remote) + 1 :]))
                break
    return branches


async def create_worktree(
    config: Config, repo: Repository, branch: str, base: str, *, remote: bool = False
) -> Worktree:
    branch = branch.strip()
    base = base.strip()
    if not branch or branch.startswith("-"):
        raise ValueError("Enter a valid new branch name")
    if not base or base.startswith("-"):
        raise ValueError("Enter a valid base ref")
    await run("git", "check-ref-format", "--branch", branch, cwd=repo.directory)
    checkout_existing = False
    if remote:
        if not any(
            item.ref == base and item.branch == branch for item in await list_remote_branches(repo)
        ):
            raise ValueError("Select an existing remote branch")
        local_ref = f"refs/heads/{branch}"
        local = await run(
            "git",
            "for-each-ref",
            "--format=%(refname)%09%(upstream)",
            local_ref,
            cwd=repo.directory,
        )
        for line in local.splitlines():
            ref, _, upstream = line.partition("\t")
            if ref == local_ref:
                if upstream != f"refs/remotes/{base}":
                    raise ValueError(
                        f"Local branch {branch} already exists and does not track {base}"
                    )
                checkout_existing = True
        base = f"refs/remotes/{base}"
    await run("git", "rev-parse", "--verify", f"{base}^{{commit}}", cwd=repo.directory)
    destination = worktree_destination(config, repo, branch)
    if destination.exists():
        raise ValueError(f"Path already exists: {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    if checkout_existing:
        await run("git", "worktree", "add", str(destination), branch, cwd=repo.directory)
    else:
        options = ["--track", "-b"] if remote else ["--no-track", "-b"]
        await run(
            "git", "worktree", "add", *options, branch, str(destination), base, cwd=repo.directory
        )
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
