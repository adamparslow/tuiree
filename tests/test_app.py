import asyncio
import shlex

import pytest
from textual.widgets import DataTable, Input, ListView, OptionList, Static, TextArea

from tuiree.app import Tuiree
from tuiree.config import Config, Repository
from tuiree.git import create_worktree
from tuiree.github import GitHubSnapshot, PullRequest
from tuiree.process import run
from tuiree.screens import CreateScreen, HelpScreen, QuitScreen, RepositoryScreen


async def settle(app, pilot):
    await app.workers.wait_for_complete()
    await pilot.pause()


async def test_vim_navigation_filter_dialogs_and_pr_stack(repo, tmp_path, monkeypatch):
    config = Config([repo], worktrees_path=str(tmp_path / "trees"))
    await create_worktree(config, repo, "foundation", "main")
    await create_worktree(config, repo, "feature/ui", "foundation")

    async def github(*args):
        return GitHubSnapshot(
            {
                "foundation": PullRequest(1, "Foundation", "url", "OPEN", "foundation", "main"),
                "feature/ui": PullRequest(
                    2, "UI change", "url", "OPEN", "feature/ui", "foundation", checks="passing"
                ),
            }
        )

    monkeypatch.setattr("tuiree.app.fetch_github", github)
    app = Tuiree(config, tmp_path / "config.json")
    async with app.run_test(size=(160, 48), notifications=True) as pilot:
        await settle(app, pilot)
        assert len(app.filtered_trees) == 3
        await pilot.press("enter")
        assert isinstance(app.focused, DataTable)
        await pilot.press("j", "j", "k")
        assert app.selected().branch == "feature/ui"
        assert "BRANCH DEPENDENCIES" in str(app.query_one("#details", Static).content)
        await pilot.press("g", "g")
        assert app.selected().branch == "main"
        await pilot.press("G")
        assert app.selected().branch == "foundation"
        await pilot.press("/")
        await pilot.press(*"UI change")
        assert len(app.filtered_trees) == 1
        await pilot.press("escape")
        assert len(app.filtered_trees) == 3
        await pilot.press("?")
        assert isinstance(app.screen, HelpScreen)
        await pilot.press("escape", "e")
        assert isinstance(app.screen, RepositoryScreen)
        assert app.screen.query_one("#setup-command", TextArea)
        await pilot.press("escape", "c")
        await settle(app, pilot)
        assert isinstance(app.screen, CreateScreen)
        await pilot.press("escape", "h")
        assert isinstance(app.focused, ListView)


async def test_create_through_dialog_runs_setup_and_selects_new_branch(repo, tmp_path, monkeypatch):
    repo.setup = 'printf "bootstrapped" > setup.txt'
    config = Config([repo], worktrees_path=str(tmp_path / "trees"))

    async def github(*args):
        return GitHubSnapshot()

    monkeypatch.setattr("tuiree.app.fetch_github", github)
    app = Tuiree(config, tmp_path / "config.json")
    async with app.run_test(size=(140, 44), notifications=True) as pilot:
        await settle(app, pilot)
        await pilot.press("c")
        await settle(app, pilot)
        app.screen.query_one("#branch", Input).value = "feature/new"
        await pilot.pause()
        assert await pilot.click("#create")
        await settle(app, pilot)
        await asyncio.gather(*app.setup_tasks.values())
        await settle(app, pilot)
        assert app.selected().branch == "feature/new", (
            app.messages,
            app.setups,
            app.preferred_path,
        )
        assert (app.selected().path / "setup.txt").read_text() == "bootstrapped"
        assert app.setups[app.selected().path].status == "passed"
        assert app.query_one("#tree-table", DataTable).row_count == 2


async def test_remote_branch_search_fetch_and_creation(repo, remote_repo, tmp_path, monkeypatch):
    async def github(*args):
        return GitHubSnapshot()

    monkeypatch.setattr("tuiree.app.fetch_github", github)
    repo.setup = 'printf "bootstrapped" > setup.txt'
    app = Tuiree(Config([repo], worktrees_path=str(tmp_path / "trees")), tmp_path / "config.json")
    async with app.run_test(size=(100, 40), notifications=True) as pilot:
        await settle(app, pilot)
        await pilot.press("c")
        await settle(app, pilot)
        await pilot.click("#remote-mode")
        await settle(app, pilot)
        options = app.screen.query_one("#remote-branches", OptionList)
        assert options.option_count == 2
        assert app.focused.id == "branch-search"
        await pilot.press(*"REMOTE")
        assert options.option_count == 1
        assert app.focused.id == "branch-search"
        await pilot.press(*"missing")
        assert options.option_count == 0
        await pilot.press("enter")
        assert isinstance(app.screen, CreateScreen)
        assert "Select a remote branch" in str(app.screen.query_one("#error", Static).content)
        await run("git", "branch", "feature/new-remote", "main", cwd=remote_repo)
        app.screen.query_one("#branch-search", Input).value = "new-remote"
        await pilot.click("#fetch-remotes")
        await settle(app, pilot)
        assert options.option_count == 1
        assert "feature/new-remote" in str(app.screen.query_one("#preview", Static).content)
        app.screen.query_one("#branch-search", Input).focus()
        await pilot.press("down")
        assert app.focused is options
        await pilot.press("enter")
        await settle(app, pilot)
        await asyncio.gather(*app.setup_tasks.values())
        await settle(app, pilot)
        assert app.selected().branch == "feature/new-remote"
        assert app.selected().upstream == "origin/feature/new-remote"
        assert (app.selected().path / "setup.txt").read_text() == "bootstrapped"


async def test_remote_branch_empty_state_and_cancel(repo, tmp_path, monkeypatch):
    async def github(*args):
        return GitHubSnapshot()

    monkeypatch.setattr("tuiree.app.fetch_github", github)
    app = Tuiree(Config([repo]), tmp_path / "config.json")
    async with app.run_test(size=(80, 24), notifications=True) as pilot:
        await settle(app, pilot)
        await pilot.press("c")
        await settle(app, pilot)
        await pilot.click("#remote-mode")
        await settle(app, pilot)
        assert "No remote branches" in str(app.screen.query_one("#branch-status", Static).content)
        await pilot.press("escape")
        assert not isinstance(app.screen, CreateScreen)


async def test_narrow_terminal_inspector_toggle(repo, tmp_path, monkeypatch):
    async def github(*args):
        return GitHubSnapshot()

    monkeypatch.setattr("tuiree.app.fetch_github", github)
    app = Tuiree(Config([repo]), tmp_path / "config.json")
    async with app.run_test(size=(80, 24), notifications=True) as pilot:
        await settle(app, pilot)
        assert not app.query_one("#inspector").display
        await pilot.press("i")
        assert app.query_one("#inspector").display
        assert not app.query_one("#worktrees").display
        await pilot.press("l")
        assert app.query_one("#worktrees").display


async def test_app_shutdown_cancels_running_setup(repo, tmp_path, monkeypatch):
    async def github(*args):
        return GitHubSnapshot()

    monkeypatch.setattr("tuiree.app.fetch_github", github)
    repo.setup = "sleep 30 & wait"
    app = Tuiree(Config([repo]), tmp_path / "config.json")
    async with app.run_test(size=(140, 44), notifications=True) as pilot:
        await settle(app, pilot)
        await pilot.press("s")
        await pilot.pause()
        assert app.setups[repo.directory].status == "running"
    assert app.setups[repo.directory].status == "cancelled"


async def test_first_run_registration(repo, tmp_path, monkeypatch):
    async def github(*args):
        return GitHubSnapshot()

    monkeypatch.setattr("tuiree.app.fetch_github", github)
    path = tmp_path / "config.json"
    app = Tuiree(Config(), path)
    async with app.run_test(size=(140, 48), notifications=True) as pilot:
        await pilot.press("a")
        app.screen.query_one("#repo-path", Input).value = repo.path
        app.screen.query_one("#repo-name", Input).value = "registered"
        app.screen.query_one("#setup-command", TextArea).load_text("npm ci")
        await pilot.press("ctrl+enter")
        await settle(app, pilot)
        assert Config.load(path).repositories[0].setup == "npm ci"
        assert app.repo.name == "registered"
        assert len(app.filtered_trees) == 1


async def test_missing_repository_notifies_without_crashing_and_navigation_recovers(
    repo, tmp_path, monkeypatch
):
    async def github(*args):
        return GitHubSnapshot()

    monkeypatch.setattr("tuiree.app.fetch_github", github)
    missing = Repository("missing", str(tmp_path / "missing checkout"))
    app = Tuiree(Config([missing, repo]), tmp_path / "config.json")
    async with app.run_test(size=(80, 24), notifications=True) as pilot:
        await settle(app, pilot)
        assert app.repo is missing
        assert "No such file or directory" in app.messages[-1]
        assert len(app.query("Toast")) == 1
        await pilot.press("j")
        await settle(app, pilot)
        assert app.repo is repo
        assert app.selected().branch == "main"


@pytest.mark.parametrize("error", [False, True])
async def test_notifications_render_literal_messages(tmp_path, error):
    app = Tuiree(Config(), tmp_path / "config.json")
    message = "[Errno 2] missing [bold]checkout[/bold]"
    async with app.run_test(size=(100, 30), notifications=True) as pilot:
        app.report(message, error=error)
        await pilot.pause()
        toast = app.query_one("Toast")
        assert message in str(toast.render())


@pytest.mark.parametrize("key", ["q", "ctrl+q"])
async def test_quit_requires_confirmation_and_can_be_cancelled(tmp_path, key):
    app = Tuiree(Config(), tmp_path / "config.json")
    async with app.run_test(size=(100, 30), notifications=True) as pilot:
        await pilot.press(key)
        assert isinstance(app.screen, QuitScreen)
        assert app.is_running
        await pilot.press("n")
        assert not isinstance(app.screen, QuitScreen)
        assert app.is_running
        await pilot.press(key, "escape")
        assert not isinstance(app.screen, QuitScreen)
        await pilot.press(key, "enter")
        assert not app.is_running


async def test_quit_confirmation_preserves_setup_until_confirmed(repo, tmp_path, monkeypatch):
    async def github(*args):
        return GitHubSnapshot()

    monkeypatch.setattr("tuiree.app.fetch_github", github)
    repo.setup = "sleep 30 & wait"
    app = Tuiree(Config([repo]), tmp_path / "config.json")
    async with app.run_test(size=(140, 48), notifications=True) as pilot:
        await settle(app, pilot)
        await pilot.press("s", "q")
        assert app.screen.running_setups == 1
        assert app.setups[repo.directory].status == "running"
        await pilot.click("#quit-cancel")
        assert app.setups[repo.directory].status == "running"
        await pilot.press("q")
        await pilot.click("#quit-confirm")
    assert app.setups[repo.directory].status == "cancelled"


async def test_confirm_quit_during_github_refresh_exits_cleanly(repo, tmp_path, monkeypatch):
    started = asyncio.Event()

    async def github(*args):
        started.set()
        await asyncio.sleep(30)
        return GitHubSnapshot()

    monkeypatch.setattr("tuiree.app.fetch_github", github)
    app = Tuiree(Config([repo]), tmp_path / "config.json")
    async with app.run_test(size=(100, 30), notifications=True) as pilot:
        await asyncio.wait_for(started.wait(), 5)
        await pilot.press("q", "n")
        assert app.gh_loading
        assert not app.stopping
        await pilot.press("q", "enter")
        assert app.stopping
        assert not app.is_running


@pytest.mark.parametrize("repo_override", [False, True])
async def test_open_runs_command_with_selected_worktree_path(
    repo, tmp_path, monkeypatch, repo_override
):
    async def github(*args):
        return GitHubSnapshot()

    monkeypatch.setattr("tuiree.app.fetch_github", github)
    record = tmp_path / "opened.txt"
    script = tmp_path / "open-worktree"
    script.write_text(
        '#!/bin/sh\nprintf "%s\\n" "$1" "$PWD" "$2" > ' + shlex.quote(str(record)) + "\n"
    )
    script.chmod(0o755)
    config = Config(
        [repo],
        worktrees_path=str(tmp_path / "work trees 'quoted; $HOME"),
        open_command=f"{shlex.quote(str(script))} ${{path}} global",
    )
    if repo_override:
        repo.open_command = f"{shlex.quote(str(script))} ${{path}} override"
    tree = await create_worktree(config, repo, "feature/new", "main")
    app = Tuiree(config, tmp_path / "config.json")
    async with app.run_test(size=(140, 48), notifications=True) as pilot:
        await settle(app, pilot)
        await pilot.press("l", "j", "o")
        await settle(app, pilot)
        assert record.read_text().splitlines() == [
            str(tree.path),
            str(tree.path),
            "override" if repo_override else "global",
        ]
        assert app.is_running
        assert app.messages[-1] == "Opened feature/new"


async def test_open_command_failure_is_reported_without_exiting(repo, tmp_path, monkeypatch):
    async def github(*args):
        return GitHubSnapshot()

    monkeypatch.setattr("tuiree.app.fetch_github", github)
    app = Tuiree(
        Config([repo], open_command="printf 'Herdr unavailable' >&2; exit 7"),
        tmp_path / "config.json",
    )
    async with app.run_test(size=(140, 48), notifications=True) as pilot:
        await settle(app, pilot)
        await pilot.press("l", "o")
        await settle(app, pilot)
        assert "Herdr unavailable" in app.messages[-1]
        assert app.is_running


async def test_partial_github_failure_keeps_successful_pr_data_visible(repo, tmp_path, monkeypatch):
    async def github(*args):
        return GitHubSnapshot(
            {"main": PullRequest(1, "Local PR", "url", "OPEN", "main", "base", checks="passing")},
            error="HTTP 504: Gateway Timeout",
        )

    monkeypatch.setattr("tuiree.app.fetch_github", github)
    app = Tuiree(Config([repo]), tmp_path / "config.json")
    async with app.run_test(size=(140, 48), notifications=True) as pilot:
        await settle(app, pilot)
        details = str(app.query_one("#details", Static).content)
        assert "Local PR" in details
        assert "CI: passing" in details
        assert "GitHub refresh incomplete: HTTP 504" in details
        assert "GitHub unavailable" not in details
