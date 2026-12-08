from __future__ import annotations

import asyncio
import time
from dataclasses import asdict, replace

from rich.text import Text
from textual import on, work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, VerticalScroll
from textual.screen import Screen
from textual.timer import Timer
from textual.widgets import (
    Button,
    Checkbox,
    DataTable,
    Footer,
    Header,
    Input,
    Label,
    Static,
    Tab,
    Tabs,
)

from tuiree.config import Config
from tuiree.git import worktree_destination
from tuiree.pr_inbox import InboxPR, InboxSnapshot, fetch_inbox
from tuiree.pr_worktree import create_pr_worktree
from tuiree.process import CommandError, run
from tuiree.screens import Dialog


class PRQueryScreen(Dialog):
    BINDINGS = [*Dialog.BINDINGS, Binding("ctrl+enter", "save", "Save")]

    def compose(self) -> ComposeResult:
        with VerticalScroll(classes="dialog"):
            yield Label("COLLEAGUES / GITHUB SEARCH QUERY", classes="title")
            yield Static("Your account is detected from gh for each GitHub host.", markup=False)
            yield Label("Query for My colleagues · GitHub PR search syntax")
            yield Input(self.app.config.github_pr_query, id="pr-query")
            yield Static(
                'Examples: author:alice author:bob · review-requested:your-login · label:"ready"\n'
                "Scoped to open PRs in registered repositories. Mine always shows your PRs.\n"
                "An empty query shows only your PRs.",
                markup=False,
            )
            yield Static("", id="error", markup=False)
            with Horizontal(classes="buttons"):
                yield Button("Save", id="save-pr-query", variant="primary")
                yield Button("Cancel", id="cancel-pr-query")

    def action_save(self) -> None:
        try:
            value = self.query_one("#pr-query", Input).value.strip()
            config = replace(self.app.config, github_pr_query=value)
            config.save(self.app.config_path)
            self.app.config = config
            self.dismiss(True)
        except (ValueError, OSError) as error:
            self.error(str(error))

    @on(Button.Pressed, "#save-pr-query")
    @on(Input.Submitted, "#pr-query")
    def save(self) -> None:
        self.action_save()

    @on(Button.Pressed, "#cancel-pr-query")
    def cancel(self) -> None:
        self.action_cancel()


class PRWorktreeScreen(Dialog):
    def __init__(self, config: Config, pr: InboxPR) -> None:
        super().__init__()
        self.config, self.pr = config, pr

    def compose(self) -> ComposeResult:
        destination = worktree_destination(self.config, self.pr.repo, f"pr/{self.pr.number}")
        with VerticalScroll(classes="dialog"):
            yield Label("PR WORKTREE", classes="title")
            yield Static(Text(f"{self.pr.repo.name} #{self.pr.number}: {self.pr.title}"))
            yield Static(
                f"Branch: pr/{self.pr.number}\n"
                f"Destination: {destination}\n"
                "Fetches the current PR head, including fork PRs.",
                markup=False,
            )
            yield Checkbox(
                "Run repository setup script", value=bool(self.pr.repo.setup), id="pr-setup"
            )
            with Horizontal(classes="buttons"):
                yield Button("Create worktree", id="confirm-pr-worktree", variant="primary")
                yield Button("Cancel", id="cancel-pr-worktree")

    @on(Button.Pressed, "#confirm-pr-worktree")
    def confirm(self) -> None:
        self.dismiss(self.query_one("#pr-setup", Checkbox).value)

    @on(Button.Pressed, "#cancel-pr-worktree")
    def cancel(self) -> None:
        self.action_cancel()


class PullRequestsScreen(Screen):
    BINDINGS = [
        Binding("escape", "clear_or_back", "Back", show=False),
        Binding("w,P", "back", "Worktrees"),
        Binding("e", "query", "Edit query"),
        Binding("1", "mine", "Mine", show=False),
        Binding("2", "colleagues", "My colleagues", show=False),
        Binding("r", "refresh", "Refresh"),
        Binding("o,p,enter", "open_pr", "Open GitHub"),
        Binding("c", "create_worktree", "Worktree"),
        Binding("slash", "filter", "Filter"),
        Binding("n", "needs_review", "Needs review"),
        Binding("j", "down", "Down", show=False),
        Binding("k", "up", "Up", show=False),
        Binding("G", "last", "Last", show=False),
    ]

    def __init__(self) -> None:
        super().__init__()
        self.snapshots: dict[str, InboxSnapshot] = {}
        self.rows: list[InboxPR] = []
        self.loading = False
        self.review_only = False
        self.last_refresh = 0.0
        self.refresh_key: tuple | None = None
        self.render_timer: Timer | None = None

    def compose(self) -> ComposeResult:
        yield Header()
        yield Label("PULL REQUESTS / ALL REGISTERED REPOSITORIES", classes="pane-title")
        yield Input(placeholder="/ filter author, repository, title or PR number", id="pr-filter")
        yield Static("", id="pr-summary", markup=False)
        yield Tabs(Tab("Mine", id="mine"), Tab("My colleagues", id="colleagues"), id="pr-groups")
        yield DataTable(id="pr-table", cursor_type="row", zebra_stripes=True)
        yield Static("", id="pr-empty", markup=False)
        with VerticalScroll(id="pr-detail-scroll"):
            yield Static("", id="pr-details", markup=False)
        yield Static("", id="pr-errors", markup=False)
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#pr-table", DataTable).add_columns(
            "Repository", "PR", "Author", "Review", "Title"
        )
        self.query_one("#pr-table").focus()
        self.set_interval(self.app.config.refresh_seconds, self.periodic_refresh)

    def config_key(self) -> tuple:
        return (
            self.app.config.github_pr_query,
            tuple(tuple(asdict(repo).values()) for repo in self.app.config.repositories),
        )

    def on_screen_resume(self) -> None:
        if self.config_key() != self.refresh_key or (
            not self.loading
            and time.monotonic() - self.last_refresh >= self.app.config.refresh_seconds
        ):
            self.action_refresh()

    def periodic_refresh(self) -> None:
        if not self.loading and not self.app.stopping:
            self.action_refresh()

    def action_refresh(self) -> None:
        key = self.config_key()
        if key != self.refresh_key:
            self.snapshots.clear()
        self.loading = True
        self.refresh_key = key
        self.render_rows()
        self.refresh_inbox()

    @work(group="pr-inbox", exclusive=True)
    async def refresh_inbox(self) -> None:
        semaphore = asyncio.Semaphore(3)
        repositories = list(self.app.config.repositories)
        query = self.app.config.github_pr_query
        self.snapshots = {
            repo.path: self.snapshots[repo.path]
            for repo in repositories
            if repo.path in self.snapshots
        }

        async def load(repo) -> None:
            async with semaphore:
                cached = self.snapshots.get(repo.path, InboxSnapshot())

                def update(snapshot: InboxSnapshot) -> None:
                    # Keep cached rows usable until this repository's refresh
                    # finishes, even while search/review metadata streams in.
                    prs = {pr.key: pr for pr in cached.prs}
                    prs.update((pr.key, pr) for pr in snapshot.prs)
                    self.snapshots[repo.path] = InboxSnapshot(
                        list(prs.values()), list(snapshot.errors), snapshot.viewer
                    )
                    if self.render_timer is None:
                        self.render_timer = self.set_timer(0.05, self.render_rows)

                self.snapshots[repo.path] = await fetch_inbox(repo, query, on_update=update)
                self.render_rows()

        await asyncio.gather(*(load(repo) for repo in repositories))
        self.loading = False
        self.last_refresh = time.monotonic()
        self.render_rows()

    def selected(self) -> InboxPR | None:
        index = self.query_one("#pr-table", DataTable).cursor_row
        return self.rows[index] if 0 <= index < len(self.rows) else None

    def render_rows(self) -> None:
        if self.render_timer is not None:
            self.render_timer.stop()
            self.render_timer = None
        previous = self.selected()
        query = self.query_one("#pr-filter", Input).value.casefold()
        all_prs = [pr for snapshot in self.snapshots.values() for pr in snapshot.prs]
        mine = self.query_one("#pr-groups", Tabs).active == "mine"
        self.rows = sorted(
            (
                pr
                for pr in all_prs
                if pr.own == mine
                and (not self.review_only or pr.needs_review)
                and query
                in f"{pr.repo.name} {pr.number} {pr.author} {pr.title} {pr.branch}".casefold()
            ),
            key=lambda pr: (not pr.needs_review, pr.repo.name.casefold(), -pr.number),
        )
        table = self.query_one("#pr-table", DataTable)
        table.clear()
        for pr in self.rows:
            review = Text(pr.review, style="bold #eed49f" if pr.needs_review else "#a5adcb")
            table.add_row(
                Text(pr.repo.name),
                f"#{pr.number}",
                Text(pr.author),
                review,
                Text(("[Draft] " if pr.draft else "") + pr.title),
                key=pr.key,
            )
        if self.rows:
            table.move_cursor(
                row=next(
                    (
                        index
                        for index, pr in enumerate(self.rows)
                        if previous and pr.key == previous.key
                    ),
                    0,
                )
            )
        prefix = "Loading… · " if self.loading else ""
        self.query_one("#mine", Tab).label = f"Mine ({sum(pr.own for pr in all_prs)})"
        self.query_one(
            "#colleagues", Tab
        ).label = f"My colleagues ({sum(not pr.own for pr in all_prs)})"
        colleague_query = self.app.config.github_pr_query or "none — press e to configure"
        self.query_one("#pr-summary", Static).update(
            f"{prefix}{sum(pr.own for pr in all_prs)} yours · "
            f"{sum(not pr.own for pr in all_prs)} colleagues · "
            f"{sum(pr.needs_review for pr in all_prs)} need review\n"
            f"Query: {colleague_query}" + (" · Needs-review filter ON" if self.review_only else "")
        )
        self.query_one("#pr-empty", Static).update(
            ""
            if self.rows
            else "Loading open PRs…"
            if self.loading
            else "No matching open PRs in this category. Press e to edit the query, r to refresh."
        )
        errors = [
            f"{repo.name}: {error}"
            for repo in self.app.config.repositories
            for error in self.snapshots.get(repo.path, InboxSnapshot()).errors
        ]
        self.query_one("#pr-errors", Static).update("\n".join(errors))
        self.render_details()

    @on(DataTable.RowHighlighted, "#pr-table")
    def render_details(self) -> None:
        pr = self.selected()
        self.query_one("#pr-details", Static).update(
            f"{pr.title}\n{pr.branch} → {pr.base}\n{pr.reason}\n{pr.url}"
            if pr
            else "Select a PR to open GitHub or create a worktree."
        )

    @on(Input.Changed, "#pr-filter")
    def filter_changed(self) -> None:
        self.render_rows()

    def action_filter(self) -> None:
        self.query_one("#pr-filter").focus()

    def action_needs_review(self) -> None:
        self.review_only = not self.review_only
        if self.review_only:
            self.query_one("#pr-groups", Tabs).active = "colleagues"
        self.render_rows()

    @on(Tabs.TabActivated, "#pr-groups")
    def group_changed(self) -> None:
        self.render_rows()

    def action_mine(self) -> None:
        self.review_only = False
        self.query_one("#pr-groups", Tabs).active = "mine"
        self.render_rows()

    def action_colleagues(self) -> None:
        self.query_one("#pr-groups", Tabs).active = "colleagues"

    def action_down(self) -> None:
        self.query_one("#pr-table", DataTable).action_cursor_down()

    def action_up(self) -> None:
        self.query_one("#pr-table", DataTable).action_cursor_up()

    def action_last(self) -> None:
        self.query_one("#pr-table", DataTable).move_cursor(row=max(0, len(self.rows) - 1))

    def action_clear_or_back(self) -> None:
        query = self.query_one("#pr-filter", Input)
        if query.value:
            query.value = ""
            self.query_one("#pr-table").focus()
        else:
            self.action_back()

    def action_back(self) -> None:
        self.app.pop_screen()

    def action_query(self) -> None:
        self.app.push_screen(
            PRQueryScreen(), lambda saved: self.action_refresh() if saved else None
        )

    @on(DataTable.RowSelected, "#pr-table")
    def open_selected(self) -> None:
        self.action_open_pr()

    @work(group="inbox-open-pr", exclusive=True)
    async def action_open_pr(self) -> None:
        if pr := self.selected():
            try:
                await run("gh", "pr", "view", pr.url, "--web", cwd=pr.repo.directory)
            except (CommandError, OSError) as error:
                self.app.report(str(error), error=True)

    def action_create_worktree(self) -> None:
        if (pr := self.selected()) and not self.app.busy:
            self.app.push_screen(
                PRWorktreeScreen(self.app.config, pr),
                lambda setup: (
                    self.app.run_worker(
                        self.create_worktree(pr, setup), group="inbox-create-worktree"
                    )
                    if setup is not None
                    else None
                ),
            )

    async def create_worktree(self, pr: InboxPR, setup: bool) -> None:
        if self.app.busy:
            return
        self.app.busy = True
        self.app.report(f"Fetching PR #{pr.number} and preparing its worktree…")
        try:
            tree, created = await create_pr_worktree(self.app.config, pr)
            self.app.report(f"{'Created' if created else 'Existing worktree'}: {tree.path}")
            if setup and created and pr.repo.setup:
                self.app.start_setup(pr.repo, tree)
            if self.app.screen is self:
                self.app.pop_screen()
                await self.app.populate_repositories(pr.repo.path, tree.path)
                self.app.query_one("#filter", Input).value = ""
                self.app.action_trees()
        except (CommandError, ValueError, OSError) as error:
            self.app.report(str(error), error=True)
        finally:
            self.app.busy = False
