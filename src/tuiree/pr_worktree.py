from __future__ import annotations

from urllib.parse import urlparse

from tuiree.config import Config
from tuiree.git import Worktree, create_worktree, list_worktrees, worktree_destination
from tuiree.pr_inbox import InboxPR
from tuiree.process import run


def repository_identity(url: str) -> str:
    """Match GitHub HTTPS, ssh:// and scp-style remote URLs."""
    if "://" not in url and ":" in url:
        host, path = url.split(":", 1)
        return f"{host.split('@')[-1]}/{path}".removesuffix(".git").rstrip("/").casefold()
    parsed = urlparse(url)
    return f"{parsed.hostname}{parsed.path}".removesuffix(".git").rstrip("/").casefold()


async def create_pr_worktree(config: Config, pr: InboxPR) -> tuple[Worktree, bool]:
    """Fetch GitHub's PR ref (also for forks), never reset an existing local branch."""
    repo = pr.repo
    base_url = pr.url.rsplit("/pull/", 1)[0]
    source = base_url + ".git"
    for remote in (await run("git", "remote", cwd=repo.directory)).splitlines():
        url = (await run("git", "remote", "get-url", remote, cwd=repo.directory)).strip()
        if repository_identity(url) == repository_identity(base_url):
            source = remote
            break
    ref = f"refs/tuiree/pull/{pr.number}/head"
    await run(
        "git",
        "fetch",
        "--no-tags",
        "--",
        source,
        f"+refs/pull/{pr.number}/head:{ref}",
        cwd=repo.directory,
        timeout=120,
    )
    head = (
        await run("git", "rev-parse", "--verify", f"{ref}^{{commit}}", cwd=repo.directory)
    ).strip()
    branch = f"pr/{pr.number}"

    async def link(tree: Worktree, created: bool) -> tuple[Worktree, bool]:
        await run("git", "config", f"branch.{branch}.tuiree-pr", pr.url, cwd=repo.directory)
        return tree, created

    trees = await list_worktrees(repo)
    for tree in trees:
        if tree.branch == branch:
            if tree.prunable or tree.head != head:
                raise ValueError(
                    f"{branch} already has a worktree at {tree.path}; its commits are kept"
                )
            return await link(tree, False)
    refs = (
        await run(
            "git",
            "for-each-ref",
            "--format=%(refname) %(objectname)",
            f"refs/heads/{branch}",
            cwd=repo.directory,
        )
    ).splitlines()
    existing = next(
        (line.split()[1] for line in refs if line.split()[0] == f"refs/heads/{branch}"), None
    )
    if existing:
        if existing != head:
            raise ValueError(
                f"Local branch {branch} already exists at another commit; its commits are kept"
            )
        destination = worktree_destination(config, repo, branch)
        if destination.exists():
            raise ValueError(f"Path already exists: {destination}")
        destination.parent.mkdir(parents=True, exist_ok=True)
        await run("git", "worktree", "add", str(destination), branch, cwd=repo.directory)
        return await link(Worktree(destination, branch=branch, head=head), True)
    return await link(await create_worktree(config, repo, branch, ref), True)
