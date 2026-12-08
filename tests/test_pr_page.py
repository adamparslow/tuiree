import asyncio

import pytest
from test_pr_inbox import inbox_pr
from textual.widgets import DataTable, Input, Static, Tab, Tabs

from tuiree.app import Tuiree
from tuiree.config import Config, Repository
from tuiree.git import create_worktree
from tuiree.github import GitHubSnapshot
from tuiree.pr_inbox import InboxSnapshot
from tuiree.pr_page import PRQueryScreen, PRWorktreeScreen, PullRequestsScreen


async def settle(app, pilot):
    await pilot.pause()
    while app.workers:
        await app.workers.wait_for_complete()
        await pilot.pause()


@pytest.fixture
def github_mock(monkeypatch):
    async def github(*args):
        return GitHubSnapshot()

    monkeypatch.setattr("tuiree.app.fetch_github", github)


@pytest.mark.parametrize("size", [(160, 48), (80, 24)])
async def test_pr_page_aggregate_filter_open_and_configure(
    repo, tmp_path, monkeypatch, github_mock, size
):
    other = Repository("other", repo.path + "/other")
    calls = []

    async def fetch(repository, query, *, on_update=None):
        calls.append((repository, query))
        if repository is other:
            return InboxSnapshot(errors=["Repository unavailable"])
        mine = inbox_pr(repo, own=True, review="Your PR")
        mine.number, mine.url = 1, mine.url + "-mine"
        theirs = inbox_pr(repo, review="Needs review", reason="You have not submitted a review.")
        return InboxSnapshot([mine, theirs], viewer="me")

    opened = []

    async def open_pr(*args, **kwargs):
        opened.append((args, kwargs))
        return ""

    monkeypatch.setattr("tuiree.pr_page.fetch_inbox", fetch)
    monkeypatch.setattr("tuiree.pr_page.run", open_pr)
    path = tmp_path / "config.json"
    app = Tuiree(Config([repo, other]), path)
    async with app.run_test(size=size) as pilot:
        await settle(app, pilot)
        await pilot.press("P")
        await settle(app, pilot)
        page = app.screen
        assert isinstance(page, PullRequestsScreen)
        assert len(calls) == 2
        assert page.query_one("#pr-table", DataTable).row_count == 1
        assert page.selected().own
        assert page.query_one("#pr-groups", Tabs).active == "mine"
        assert str(page.query_one("#mine", Tab).label) == "Mine (1)"
        assert str(page.query_one("#colleagues", Tab).label) == "My colleagues (1)"
        assert page.query_one("#pr-table").size.height >= 3
        await pilot.press("2")
        assert len(page.rows) == 1
        assert not page.selected().own
        assert page.selected().needs_review
        focused = app.focused
        await pilot.press("tab")
        assert app.focused is not focused
        page.query_one("#pr-table").focus()
        await pilot.press("d", "s", "a", "f", "h", "l", "i")
        assert app.screen is page
        assert not app.setup_tasks
        assert "other: Repository unavailable" in str(page.query_one("#pr-errors", Static).content)
        await pilot.press("p")
        await settle(app, pilot)
        assert opened[0][0] == ("gh", "pr", "view", page.selected().url, "--web")
        await pilot.press("n")
        assert len(page.rows) == 1
        await pilot.press("n", "/")
        await pilot.press(*"missing")
        assert not page.rows
        await pilot.press("escape")
        assert len(page.rows) == 1
        await pilot.press("e")
        assert isinstance(app.screen, PRQueryScreen)
        dialog = app.screen
        await pilot.press("ctrl+p")
        assert app.screen is dialog
        query = 'author:alice author:bob label:"ready for review" -is:draft'
        app.screen.query_one("#pr-query", Input).value = query
        await pilot.press("ctrl+enter")
        await settle(app, pilot)
        assert Config.load(path).github_pr_query == query
        assert calls[-1][1] == query
        await pilot.press("1")
        assert page.selected().own
        await pilot.press("escape")
        assert not isinstance(app.screen, PullRequestsScreen)


async def test_switching_pages_keeps_loading_and_preserves_page_state(
    repo, tmp_path, monkeypatch, github_mock
):
    started = asyncio.Event()
    cancelled = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def fetch(*args, on_update=None):
        calls.append(args)
        pr = inbox_pr(repo, review="Loading")
        snapshot = InboxSnapshot([pr])
        on_update(snapshot)
        started.set()
        try:
            await release.wait()
            pr.review = "Needs review"
            on_update(snapshot)
            return snapshot
        finally:
            cancelled.set()

    monkeypatch.setattr("tuiree.pr_page.fetch_inbox", fetch)
    app = Tuiree(Config([repo]), tmp_path / "config.json")
    async with app.run_test(size=(80, 24)) as pilot:
        await settle(app, pilot)
        await pilot.press("enter")
        tree = app.selected()
        await pilot.press("ctrl+p")
        await started.wait()
        await pilot.pause(0.1)
        page = app.screen
        await pilot.press("2")
        assert page.selected().review == "Loading"
        await pilot.press("/")
        page.query_one("#pr-filter", Input).value = "useful"
        await pilot.press("ctrl+p")
        assert not isinstance(app.screen, PullRequestsScreen)
        assert app.selected().path == tree.path
        assert not cancelled.is_set()
        release.set()
        await settle(app, pilot)
        assert cancelled.is_set()
        await pilot.press("ctrl+p")
        assert app.screen is page
        assert page.query_one("#pr-groups", Tabs).active == "colleagues"
        assert page.query_one("#pr-filter", Input).value == "useful"
        assert page.selected().review == "Needs review"
        assert len(calls) == 1
        page.query_one("#pr-table").focus()
        await pilot.press("P", "P")
        assert app.screen is page
        assert len(calls) == 1


async def test_shutdown_cancels_background_pr_loading(repo, tmp_path, monkeypatch, github_mock):
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def fetch(*args, **kwargs):
        started.set()
        try:
            await asyncio.sleep(30)
        finally:
            cancelled.set()

    monkeypatch.setattr("tuiree.pr_page.fetch_inbox", fetch)
    app = Tuiree(Config([repo]), tmp_path / "config.json")
    async with app.run_test(size=(80, 24)) as pilot:
        await settle(app, pilot)
        await pilot.press("P")
        await started.wait()
        await pilot.press("ctrl+p")
        assert not isinstance(app.screen, PullRequestsScreen)
        assert not cancelled.is_set()
    assert cancelled.is_set()


async def test_background_refresh_keeps_cached_rows_until_completion(
    repo, tmp_path, monkeypatch, github_mock
):
    refreshing, release = asyncio.Event(), asyncio.Event()
    calls = 0

    async def fetch(*args, on_update=None):
        nonlocal calls
        calls += 1
        if calls == 1:
            return InboxSnapshot([inbox_pr(repo, review="Needs review")])
        on_update(InboxSnapshot())
        refreshing.set()
        await release.wait()
        return InboxSnapshot()

    monkeypatch.setattr("tuiree.pr_page.fetch_inbox", fetch)
    app = Tuiree(Config([repo]), tmp_path / "config.json")
    async with app.run_test(size=(80, 24)) as pilot:
        await settle(app, pilot)
        await pilot.press("P")
        await settle(app, pilot)
        page = app.screen
        await pilot.press("2", "ctrl+p")
        page.periodic_refresh()
        await asyncio.wait_for(refreshing.wait(), timeout=2)
        await pilot.press("ctrl+p")
        assert app.screen is page
        assert page.selected().number == 42
        assert page.loading
        assert calls == 2
        release.set()
        await settle(app, pilot)
        assert not page.rows
        assert not page.loading


async def test_pr_page_create_worktree_and_return_to_repo(repo, tmp_path, monkeypatch, github_mock):
    pr = inbox_pr(repo, review="Needs review")

    async def fetch(*args, **kwargs):
        return InboxSnapshot([pr])

    async def create(config, selected):
        assert selected is pr
        return await create_worktree(config, repo, "pr/42", "main"), True

    monkeypatch.setattr("tuiree.pr_page.fetch_inbox", fetch)
    monkeypatch.setattr("tuiree.pr_page.create_pr_worktree", create)
    app = Tuiree(Config([repo], worktrees_path=str(tmp_path / "trees")), tmp_path / "config.json")
    async with app.run_test(size=(100, 40)) as pilot:
        await settle(app, pilot)
        await pilot.press("P")
        await settle(app, pilot)
        await pilot.press("2")
        await pilot.press("c")
        assert isinstance(app.screen, PRWorktreeScreen)
        await pilot.click("#confirm-pr-worktree")
        await settle(app, pilot)
        assert not isinstance(app.screen, PullRequestsScreen)
        assert app.selected().branch == "pr/42", (
            app.messages,
            app.preferred_path,
            app.pending_selection,
            app.trees,
            list(app.workers),
        )
        assert app.focused.id == "tree-table"
