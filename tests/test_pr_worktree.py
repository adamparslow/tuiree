import pytest
from test_pr_inbox import inbox_pr

from tuiree.config import Config
from tuiree.git import list_worktrees
from tuiree.pr_worktree import create_pr_worktree, repository_identity
from tuiree.process import run


@pytest.mark.parametrize(
    "url",
    [
        "git@github.com:o/r.git",
        "ssh://git@github.com/o/r.git",
        "https://github.com/o/r.git",
    ],
)
def test_repository_remote_identity(url):
    assert repository_identity(url) == "github.com/o/r"


async def test_pr_worktree_fetches_pr_ref_and_reuses_existing_without_reset(
    repo,
    remote_repo,
    tmp_path,
    monkeypatch,
):
    await run("git", "update-ref", "refs/pull/42/head", "main", cwd=remote_repo)
    pr = inbox_pr(repo)
    config = Config([repo], worktrees_path=str(tmp_path / "trees"))
    actual_run = run
    fetches = []

    async def local_remote(*args, **kwargs):
        if args[:3] == ("git", "remote", "get-url"):
            return "git@github.com:o/r.git"
        if args[:2] == ("git", "fetch"):
            fetches.append(args)
        return await actual_run(*args, **kwargs)

    monkeypatch.setattr("tuiree.pr_worktree.run", local_remote)
    tree, created = await create_pr_worktree(config, pr)
    assert created
    assert tree.branch == "pr/42"
    assert tree.path == tmp_path / "trees/example/pr/42"
    assert "origin" in fetches[0]
    assert "+refs/pull/42/head:refs/tuiree/pull/42/head" in fetches[0]
    assert len(await list_worktrees(repo)) == 2
    assert (
        await run("git", "config", "branch.pr/42.tuiree-pr", cwd=repo.directory)
    ).strip() == pr.url
    (tree.path / "local.txt").write_text("keep this")
    existing, created = await create_pr_worktree(config, pr)
    assert not created
    assert existing.path == tree.path
    assert (tree.path / "local.txt").read_text() == "keep this"
    await run(
        "git",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "--allow-empty",
        "-m",
        "local work",
        cwd=tree.path,
    )
    head = await run("git", "rev-parse", "HEAD", cwd=tree.path)
    with pytest.raises(ValueError, match="commits are kept"):
        await create_pr_worktree(config, pr)
    assert await run("git", "rev-parse", "HEAD", cwd=tree.path) == head
