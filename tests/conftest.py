from __future__ import annotations

import subprocess

import pytest

from tuiree.config import Repository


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
