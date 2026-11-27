import asyncio
import json

import pytest

from tuiree.config import Config, Repository
from tuiree.setup import SetupRun, run_setup


def test_config_roundtrip_and_explicit_forestree_import(tmp_path):
    forestree = tmp_path / ".forestree"
    forestree.write_text(
        json.dumps(
            {
                "actions": {"setup": "npm ci", "open": "~/bin/herdr-open ${path}"},
                "worktreesPath": "~/dev/trees",
                "sections": [
                    {"name": "One", "path": str(tmp_path / "one")},
                    {
                        "name": "Two",
                        "path": str(tmp_path / "two"),
                        "actions": {"setup": "uv sync", "open": "custom-open ${path}"},
                    },
                ],
            }
        )
    )
    config = Config()
    assert config.import_forestree(forestree) == 2
    assert config.import_forestree(forestree) == 0
    assert [repo.setup for repo in config.repositories] == ["npm ci", "uv sync"]
    assert config.open_command == "~/bin/herdr-open ${path}"
    assert [repo.open_command for repo in config.repositories] == ["", "custom-open ${path}"]
    path = tmp_path / "config/config.json"
    config.save(path)
    assert Config.load(path) == config
    assert json.loads(forestree.read_text())["actions"]["setup"] == "npm ci"


def test_bad_config_fails_without_overwriting(tmp_path):
    path = tmp_path / "config.json"
    path.write_text('{"refresh_seconds": "sixty"}')
    with pytest.raises(ValueError, match="refresh_seconds"):
        Config.load(path)
    assert path.read_text() == '{"refresh_seconds": "sixty"}'


async def test_setup_runs_in_worktree_with_context_and_captures_failure(tmp_path):
    repo = Repository(
        "repo",
        str(tmp_path),
        setup='printf "%s" "$TUIREE_BRANCH" > branch.txt; printf "setup output"; exit 7',
    )
    state = SetupRun()
    await run_setup(repo, tmp_path, "feature/test", state, lambda: None)
    assert (tmp_path / "branch.txt").read_text() == "feature/test"
    assert state.status == "failed"
    assert state.returncode == 7
    assert "setup output" in "".join(state.lines)


async def test_setup_cancellation_terminates_child_processes(tmp_path):
    repo = Repository("repo", str(tmp_path), setup="sleep 30 & wait")
    state = SetupRun()
    task = asyncio.create_task(run_setup(repo, tmp_path, "feature", state, lambda: None))
    await asyncio.sleep(0.1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 5)
    assert state.status == "cancelled"
