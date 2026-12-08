from __future__ import annotations

import subprocess

import pytest

from tuiree.config import Repository
from tuiree.process import run


@pytest.fixture
def repo(tmp_path):
    path = tmp_path / "source repo"
    path.mkdir()

    def git(*args):
        return subprocess.run(
            ["git", *args], cwd=path, check=True, text=True, capture_output=True
        ).stdout.strip()

    git("init", "-b", "main")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Tuiree Test")
    git("-c", "commit.gpgsign=false", "commit", "--allow-empty", "-m", "initial")
    return Repository("example", str(path))


@pytest.fixture
async def remote_repo(repo, tmp_path):
    remote = tmp_path / "remote.git"
    await run("git", "clone", "--bare", str(repo.directory), str(remote), cwd=tmp_path)
    await run("git", "branch", "feature/remote", "main", cwd=remote)
    await run("git", "remote", "add", "origin", str(remote), cwd=repo.directory)
    await run("git", "fetch", "origin", cwd=repo.directory)
    await run(
        "git",
        "symbolic-ref",
        "refs/remotes/origin/HEAD",
        "refs/remotes/origin/main",
        cwd=repo.directory,
    )
    return remote
