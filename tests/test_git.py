from pathlib import Path

import pytest

from tuiree.config import Config
from tuiree.git import (
    create_worktree,
    default_base,
    list_worktrees,
    parse_worktrees,
    remove_worktree,
)
from tuiree.process import CommandError, run


async def test_create_branch_and_worktree_then_remove_without_deleting_branch(repo, tmp_path):
    config = Config(worktrees_path=str(tmp_path / "work trees"))
    tree = await create_worktree(config, repo, "feature/nested", await default_base(repo))
    assert tree.path == tmp_path / "work trees/example/feature/nested"
    assert await run("git", "branch", "--show-current", cwd=tree.path) == "feature/nested\n"
    trees = await list_worktrees(repo)
    assert [item.branch for item in trees] == ["main", "feature/nested"]
    await remove_worktree(repo, tree)
    assert not tree.path.exists()
    assert await run("git", "rev-parse", "--verify", "feature/nested", cwd=repo.directory)


async def test_removal_refuses_primary_dirty_and_locked_worktrees(repo, tmp_path):
    primary = (await list_worktrees(repo))[0]
    with pytest.raises(ValueError, match="primary"):
        await remove_worktree(repo, primary)
    tree = await create_worktree(
        Config(worktrees_path=str(tmp_path / "trees")), repo, "feature", "main"
    )
    (tree.path / "untracked").write_text("work in progress")
    assert (await list_worktrees(repo))[1].dirty == 1
    with pytest.raises(CommandError):
        await remove_worktree(repo, tree)
    (tree.path / "untracked").unlink()
    await run("git", "worktree", "lock", str(tree.path), cwd=repo.directory)
    with pytest.raises(CommandError):
        await remove_worktree(repo, tree)


@pytest.mark.parametrize("branch", ["../outside", "-bad", "bad branch", "main"])
async def test_invalid_or_existing_branches_do_not_create_worktrees(repo, tmp_path, branch):
    before = await list_worktrees(repo)
    with pytest.raises((ValueError, CommandError)):
        await create_worktree(Config(worktrees_path=str(tmp_path / "trees")), repo, branch, "main")
    assert len(await list_worktrees(repo)) == len(before)


async def test_missing_base_does_not_create_branch(repo, tmp_path):
    with pytest.raises(CommandError):
        await create_worktree(
            Config(worktrees_path=str(tmp_path / "trees")), repo, "feature", "missing"
        )
    with pytest.raises(CommandError):
        await run("git", "show-ref", "--verify", "refs/heads/feature", cwd=repo.directory)


def test_porcelain_accepts_newlines_spaces_and_detached_trees():
    trees = parse_worktrees(
        "worktree /tmp/a b\nc\0HEAD abc12345\0branch refs/heads/one\0\0"
        "worktree /tmp/detached\0HEAD def12345\0detached\0locked reason\0\0"
    )
    assert trees[0].path == Path("/tmp/a b\nc")
    assert trees[1].locked
    assert trees[1].label == "(detached def12345)"
