from __future__ import annotations

import asyncio
import os
import re
import shlex
import subprocess
import time
from pathlib import Path

from rich.text import Text
from textual import on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.events import Resize
from textual.widgets import DataTable, Footer, Header, Input, Label, ListItem, ListView, Static

from tuiree.config import Config, Repository
from tuiree.git import Worktree, create_worktree, default_base, list_worktrees, remove_worktree
from tuiree.github import GitHubSnapshot, fetch_github, stack_for
from tuiree.pr_page import PullRequestsScreen
from tuiree.process import CommandError, run
from tuiree.screens import (
    ConfirmScreen,
    CreateScreen,
    HelpScreen,
    QuitScreen,
    RepositoryScreen,
    updated_config,
)
from tuiree.setup import SetupRun, run_setup

ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\))")
COLORS = {"OPEN": "#8bd5ca", "DRAFT": "#a5adcb", "MERGED": "#c6a0f6", "CLOSED": "#ed8796"}


class Tuiree(App):
    TITLE = "tuiree"
    SUB_TITLE = "worktrees · branches · pull requests"
    CSS_PATH = "app.tcss"
    BINDINGS = [
        Binding("j", "down", "Down", show=False),
        Binding("k", "up", "Up", show=False),
        Binding("h", "repos", "Repos", show=False),
        Binding("l", "trees", "Worktrees", show=False),
        Binding("g", "first", "First", show=False),
        Binding("G", "last", "Last", show=False),
        Binding("a", "add_repo", "Add repo"),
        Binding("e", "edit_repo", "Edit repo", show=False),
        Binding("c", "create", "Create"),
        Binding("enter", "shell", "Shell", show=False),
        Binding("o", "open", "Open", show=False),
        Binding("p", "pr", "PR", show=False),
        Binding("i", "inspect", "Details", show=False),
        Binding("s", "setup", "Setup"),
        Binding("x", "cancel_setup", "Cancel setup", show=False),
        Binding("d", "remove", "Remove", show=False),
        Binding("f", "fetch", "Fetch", show=False),
        Binding("r", "refresh", "Refresh"),
        Binding("P", "pull_requests", "PR page"),
        Binding("ctrl+p", "pull_requests", "Switch page", priority=True),
        Binding("slash", "filter", "Filter"),
        Binding("escape", "clear_filter", "Clear", show=False),
        Binding("question_mark", "help", "Help"),
        Binding("q", "quit", "Quit"),
        Binding("ctrl+q", "quit", "Quit", show=False, priority=True),
    ]

    def __init__(self, config: Config, config_path: Path) -> None:
        super().__init__()
        self.config, self.config_path = config, config_path
        self.repo: Repository | None = None
        self.trees: dict[str, list[Worktree]] = {}
        self.github: dict[str, GitHubSnapshot] = {}
        self.filtered_trees: list[Worktree] = []
        self.setups: dict[Path, SetupRun] = {}
        self.setup_tasks: dict[Path, asyncio.Task] = {}
        self.busy = False
        self.git_loading = False
        self.gh_loading = False
        self.g_pressed = 0.0
        self.messages: list[str] = []
        self.preferred_path: Path | None = None
        self.pending_selection: tuple[str, Path] | None = None
        self.stopping = False
        self.opening_paths: set[Path] = set()

    def compose(self) -> ComposeResult:
        yield Header()
        with Horizontal(id="workspace"):
            with Vertical(id="repositories"):
                yield Label("REPOSITORIES", classes="pane-title")
                yield ListView(id="repo-list")
                yield Static("a register  ·  e configure", classes="hint")
            with Vertical(id="worktrees"):
                yield Label("WORKTREES", id="tree-title", classes="pane-title")
                yield Input(placeholder="/ filter branches or PR titles", id="filter")
                yield DataTable(id="tree-table", cursor_type="row", zebra_stripes=True)
                yield Static("", id="empty", markup=False)
            with Vertical(id="inspector"):
                yield Label("DETAILS / GITHUB", classes="pane-title")
                with VerticalScroll(id="detail-scroll"):
                    yield Static("Select a worktree", id="details", markup=False)
                yield Label("SETUP / ACTIVITY", classes="pane-title")
                with VerticalScroll(id="log-scroll"):
                    yield Static("", id="logs", markup=False)
        yield Static("", id="status", markup=False)
        yield Footer()

    async def on_mount(self) -> None:
        self.query_one("#tree-table", DataTable).add_columns(
            "Branch", "Git", "PR", "CI", "Stack", "Setup"
        )
        await self.populate_repositories()
        self.set_interval(self.config.refresh_seconds, self.periodic_refresh)
        if not self.config.repositories:
            self.query_one("#empty", Static).update(
                "No repositories yet. Press a to register a Git checkout."
            )
            self.render_status()

    def on_resize(self, event: Resize) -> None:
        self.screen.set_class(event.size.width < 120, "-compact")

    async def populate_repositories(
        self, select: str | None = None, worktree: Path | None = None
    ) -> None:
        if select and worktree:
            self.pending_selection = (select, worktree)
        listing = self.query_one("#repo-list", ListView)
        await listing.clear()
        await listing.extend(ListItem(Label(Text(repo.name))) for repo in self.config.repositories)
        if self.config.repositories:
            index = next(
                (i for i, repo in enumerate(self.config.repositories) if repo.path == select), 0
            )
            listing.index = index
        listing.focus()

    @on(ListView.Highlighted, "#repo-list")
    def select_repository(self, event: ListView.Highlighted) -> None:
        index = event.list_view.index
        if index is None or index >= len(self.config.repositories):
            return
        self.repo = self.config.repositories[index]
        self.preferred_path = (
            self.pending_selection[1]
            if self.pending_selection and self.pending_selection[0] == self.repo.path
            else None
        )
        self.render_table()
        self.refresh_repository(self.repo)

    @on(ListView.Selected, "#repo-list")
    def enter_repository(self) -> None:
        self.action_trees()

    def periodic_refresh(self) -> None:
        if any(isinstance(screen, PullRequestsScreen) for screen in self.screen_stack):
            return
        if self.repo and not self.busy and not self.git_loading and not self.gh_loading:
            self.refresh_repository(self.repo)

    @work(exclusive=True, group="refresh")
    async def refresh_repository(self, repo: Repository) -> None:
        self.git_loading = True
        self.gh_loading = False
        self.render_status()
        try:
            self.trees[repo.path] = await list_worktrees(repo)
        except (CommandError, OSError) as error:
            self.trees[repo.path] = []
            self.report(str(error), error=True)
            return
        finally:
            self.git_loading = False
            self.render_table()
        self.gh_loading = True
        self.render_status()
        try:
            self.github[repo.path] = await fetch_github(
                repo, [tree.branch for tree in self.trees[repo.path]]
            )
        finally:
            self.gh_loading = False
            self.render_table()

    def selected(self) -> Worktree | None:
        table = self.query_one("#tree-table", DataTable)
        if self.filtered_trees and 0 <= table.cursor_row < len(self.filtered_trees):
            return self.filtered_trees[table.cursor_row]
        return None

    def render_table(self) -> None:
        if not self.is_mounted or self.stopping:
            return
        table = self.query_one("#tree-table", DataTable)
        previous = self.selected()
        selected_path = self.preferred_path or (previous.path if previous else None)
        query = self.query_one("#filter", Input).value.lower()
        table.clear()
        self.filtered_trees = []
        snapshot = (
            self.github.get(self.repo.path, GitHubSnapshot()) if self.repo else GitHubSnapshot()
        )
        for tree in self.trees.get(self.repo.path, []) if self.repo else []:
            pr = snapshot.prs.get(tree.branch)
            if query and query not in f"{tree.label} {tree.path} {pr.title if pr else ''}".lower():
                continue
            self.filtered_trees.append(tree)
            git_status = f"● {tree.dirty}" if tree.dirty else "clean"
            if tree.ahead or tree.behind:
                git_status += f" ↑{tree.ahead} ↓{tree.behind}"
            if tree.error or tree.prunable:
                git_status = "unavailable"
            if tree.locked:
                git_status += " locked"
            pr_text = (
                Text(f"#{pr.number} {pr.status}", style=COLORS.get(pr.status, "white"))
                if pr
                else Text("—")
            )
            chain = stack_for(pr, snapshot.prs) if pr else []
            stack = (
                f"{pr.stack_position}/{pr.stack_size}"
                if pr and pr.stack_size
                else (f"{len(chain)} linked" if chain else "—")
            )
            setup = self.setups.get(tree.path)
            table.add_row(
                Text(tree.label),
                Text(git_status),
                pr_text,
                pr.checks if pr else "—",
                stack,
                setup.status if setup else "—",
                key=str(tree.path),
            )
        row = next(
            (i for i, tree in enumerate(self.filtered_trees) if tree.path == selected_path), 0
        )
        if self.filtered_trees:
            table.move_cursor(row=row)
        if self.preferred_path and any(
            tree.path == self.preferred_path for tree in self.filtered_trees
        ):
            self.preferred_path = None
            self.pending_selection = None
        self.query_one("#tree-title", Label).update(
            Text(f"WORKTREES / {self.repo.name if self.repo else '—'}")
        )
        self.query_one("#empty", Static).update(
            ""
            if self.filtered_trees
            else (
                "Loading worktrees…"
                if self.git_loading
                else "No matching worktrees. Press c to create one."
            )
        )
        self.render_details()
        self.render_status()

    @on(DataTable.RowHighlighted, "#tree-table")
    def highlight_tree(self) -> None:
        self.render_details()

    @on(Input.Changed, "#filter")
    def filter_changed(self) -> None:
        self.render_table()

    def render_details(self) -> None:
        if self.stopping:
            return
        tree = self.selected()
        details = Text()
        if tree and self.repo:
            details.append(tree.label + "\n", style="bold #8bd5ca")
            details.append(f"{tree.path}\n\n")
            details.append(f"Working copy: {tree.dirty} changed files\n")
            details.append(f"Upstream: {tree.upstream or 'not configured'}\n")
            details.append(f"Sync: ↑ {tree.ahead} ahead · ↓ {tree.behind} behind\n", style="dim")
            if tree.locked:
                details.append("Worktree is locked\n", style="#eed49f")
            if tree.error:
                details.append(tree.error + "\n", style="#ed8796")
            snapshot = self.github.get(self.repo.path, GitHubSnapshot())
            pr = snapshot.prs.get(tree.branch)
            if pr:
                details.append(
                    f"\n#{pr.number} {pr.status}\n", style=f"bold {COLORS.get(pr.status, 'white')}"
                )
                details.append(pr.title + "\n")
                details.append(f"{pr.branch} → {pr.base}\n", style="dim")
                details.append(
                    f"Review: {pr.review.lower().replace('_', ' ') or 'awaiting review'}\n"
                )
                details.append(f"CI: {pr.checks}\n{pr.url}\n")
                if pr.stack_size:
                    details.append(f"\nGITHUB STACK #{pr.stack_number}\n", style="bold #c6a0f6")
                    details.append(f"Layer {pr.stack_position} of {pr.stack_size}\n")
                    if pr.stack_number:
                        layers = sorted(
                            (
                                item
                                for item in snapshot.prs.values()
                                if item.stack_number == pr.stack_number
                            ),
                            key=lambda item: item.stack_position,
                        )
                        for item in layers:
                            marker = "▸" if item.number == pr.number else "·"
                            details.append(
                                f"{marker} {item.stack_position}. #{item.number} {item.branch}\n"
                            )
                chain = stack_for(pr, snapshot.prs)
                if chain:
                    details.append("\nBRANCH DEPENDENCIES\n", style="bold #c6a0f6")
                    for depth, item in chain:
                        marker = "▸" if item.number == pr.number else "·"
                        details.append(
                            f"{'  ' * depth}{marker} #{item.number} {item.branch}\n",
                            style="bold" if item.number == pr.number else "",
                        )
                        details.append(
                            f"{'  ' * depth}  {item.status.lower()} · CI {item.checks}\n",
                            style="dim",
                        )
            else:
                details.append(
                    "\n"
                    + ("Loading GitHub…" if self.gh_loading else "No PR found for this branch.")
                    + "\n",
                    style="dim",
                )
            if snapshot.error:
                label = "GitHub refresh incomplete" if snapshot.prs else "GitHub unavailable"
                details.append(
                    f"\n{label}: {snapshot.error}\nPress r to retry.\n",
                    style="#eed49f",
                )
            if snapshot.truncated:
                details.append(
                    "\nShowing up to 200 open PRs; dependency tree may be incomplete.\n",
                    style="#eed49f",
                )
            details.append("\nSETUP COMMAND\n", style="bold")
            details.append(self.repo.setup or "No setup configured. Press e to add a script.")
        else:
            details.append(
                "Select a worktree.\n\na register repository\nc create worktree\n? key bindings"
            )
        self.query_one("#details", Static).update(details)
        self.render_logs()

    def render_logs(self) -> None:
        if self.stopping:
            return
        tree = self.selected()
        state = self.setups.get(tree.path) if tree else None
        text = (
            ANSI.sub("", "".join(state.lines)).replace("\r", "\n")
            if state
            else "\n".join(self.messages[-100:])
        )
        self.query_one("#logs", Static).update(
            Text(text or "Setup output and activity appear here.")
        )
        if state and state.status == "running":
            self.query_one("#log-scroll", VerticalScroll).scroll_end(animate=False)

    def render_status(self) -> None:
        if not self.is_mounted or self.stopping:
            return
        state = (
            "Working…"
            if self.busy
            else "GitHub…"
            if self.gh_loading
            else "Git…"
            if self.git_loading
            else "Ready"
        )
        self.query_one("#status", Static).update(
            f" {state}  ·  {len(self.filtered_trees)} worktrees  ·  {self.config_path}"
        )

    def report(self, message: str, error: bool = False) -> None:
        if self.stopping:
            return
        self.messages.append(message)
        del self.messages[:-100]
        self.notify(
            message,
            severity="error" if error else "information",
            timeout=10 if error else 4,
            markup=False,
        )
        self.render_logs()

    def action_down(self) -> None:
        if isinstance(self.focused, (ListView, DataTable)):
            self.focused.action_cursor_down()
        elif isinstance(self.focused, VerticalScroll):
            self.focused.scroll_down()

    def action_up(self) -> None:
        if isinstance(self.focused, (ListView, DataTable)):
            self.focused.action_cursor_up()
        elif isinstance(self.focused, VerticalScroll):
            self.focused.scroll_up()

    def action_repos(self) -> None:
        self.query_one("#repo-list").focus()

    def action_trees(self) -> None:
        self.screen.remove_class("-inspect")
        self.query_one("#tree-table").focus()

    def action_inspect(self) -> None:
        if self.screen.has_class("-compact"):
            self.screen.toggle_class("-inspect")
            if not self.screen.has_class("-inspect"):
                self.action_trees()
                return
        self.query_one("#detail-scroll").focus()

    def action_first(self) -> None:
        now = time.monotonic()
        if now - self.g_pressed < 0.5:
            if isinstance(self.focused, ListView):
                self.focused.index = 0 if self.config.repositories else None
            elif isinstance(self.focused, DataTable):
                self.focused.move_cursor(row=0)
            self.g_pressed = 0
        else:
            self.g_pressed = now

    def action_last(self) -> None:
        if isinstance(self.focused, ListView):
            self.focused.index = (
                len(self.config.repositories) - 1 if self.config.repositories else None
            )
        elif isinstance(self.focused, DataTable) and self.filtered_trees:
            self.focused.move_cursor(row=len(self.filtered_trees) - 1)

    def action_filter(self) -> None:
        self.screen.remove_class("-inspect")
        self.query_one("#filter").focus()

    def action_clear_filter(self) -> None:
        self.query_one("#filter", Input).value = ""
        self.action_trees()

    def action_help(self) -> None:
        self.push_screen(HelpScreen())

    def action_pull_requests(self) -> None:
        if isinstance(self.screen, PullRequestsScreen):
            self.pop_screen()
        elif not self.screen.is_modal:
            if not self.is_screen_installed("pull-requests"):
                self.install_screen(PullRequestsScreen(), "pull-requests")
            self.push_screen("pull-requests")

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if action in {binding.action for binding in self.BINDINGS} and any(
            isinstance(screen, PullRequestsScreen) for screen in self.screen_stack
        ):
            return action in {"quit", "help", "first", "pull_requests"}
        return True

    def action_quit(self) -> None:
        if isinstance(self.screen, QuitScreen):
            return
        running = sum(not task.done() for task in self.setup_tasks.values())
        self.push_screen(QuitScreen(running), self.confirm_quit)

    def confirm_quit(self, confirmed: bool | None) -> None:
        if confirmed:
            self.stopping = True
            self.exit()

    def action_add_repo(self) -> None:
        self.push_screen(RepositoryScreen(), lambda repo: self.save_repo(None, repo))

    def action_edit_repo(self) -> None:
        if self.repo:
            old = self.repo
            self.push_screen(RepositoryScreen(old), lambda repo: self.save_repo(old, repo))

    async def save_repo(self, old: Repository | None, new: Repository | None) -> None:
        if not new:
            return
        config = updated_config(self.config, old, new)
        try:
            config.save(self.config_path)
        except OSError as error:
            self.report(str(error), error=True)
            return
        self.config = config
        await self.populate_repositories(new.path)
        self.report(f"Registered {new.name}")

    @work(group="create-dialog", exclusive=True)
    async def action_create(self) -> None:
        if not self.repo or self.busy:
            return
        repo = self.repo
        base = await default_base(repo)
        self.push_screen(
            CreateScreen(self.config, repo, base), lambda result: self.begin_create(repo, result)
        )

    def begin_create(self, repo: Repository, result: tuple | None) -> None:
        if result and not self.busy:
            self.create(repo, *result)

    @work(group="mutation", exclusive=False)
    async def create(
        self,
        repo: Repository,
        branch: str,
        base: str,
        setup: bool,
        fetch: bool,
        remote: bool = False,
    ) -> None:
        self.busy = True
        self.render_status()
        try:
            if fetch:
                await run("git", "fetch", "origin", cwd=repo.directory, timeout=120)
            tree = await create_worktree(self.config, repo, branch, base, remote=remote)
            self.report(f"Created {branch} at {tree.path}")
            if self.repo is repo:
                self.query_one("#filter", Input).value = ""
                self.preferred_path = tree.path
                self.action_trees()
            if setup and repo.setup:
                self.start_setup(repo, tree)
        except (CommandError, ValueError, OSError) as error:
            self.report(str(error), error=True)
        finally:
            self.busy = False
            if self.repo:
                self.refresh_repository(self.repo)
            self.render_status()

    def action_setup(self) -> None:
        tree = self.selected()
        if tree and self.repo:
            if not self.repo.setup:
                self.action_edit_repo()
            elif not tree.bare and not tree.prunable:
                self.start_setup(self.repo, tree)

    def start_setup(self, repo: Repository, tree: Worktree) -> None:
        if tree.path in self.setup_tasks and not self.setup_tasks[tree.path].done():
            self.report("Setup is already running")
            return
        state = SetupRun(lines=[f"$ {repo.setup}\n\n"])
        self.setups[tree.path] = state

        def update() -> None:
            if self.is_running and not self.stopping:
                self.render_setup_status(tree.path, state)

        task = asyncio.create_task(run_setup(repo, tree.path, tree.branch, state, update))
        self.setup_tasks[tree.path] = task
        task.add_done_callback(lambda _: self.setup_finished(repo, tree, state))
        self.render_table()

    def setup_finished(self, repo: Repository, tree: Worktree, state: SetupRun) -> None:
        if self.is_running and not self.stopping:
            self.report(f"Setup {state.status}: {tree.branch}", error=state.status == "failed")
            if self.repo is repo:
                self.refresh_repository(repo)

    def render_setup_status(self, path: Path, state: SetupRun) -> None:
        table = self.query_one("#tree-table", DataTable)
        if any(tree.path == path for tree in self.filtered_trees):
            column = list(table.columns)[5]
            table.update_cell(str(path), column, state.status, update_width=True)
        tree = self.selected()
        if tree and tree.path == path:
            self.render_logs()

    def action_cancel_setup(self) -> None:
        tree = self.selected()
        if tree and tree.path in self.setup_tasks:
            self.setup_tasks[tree.path].cancel()

    def action_remove(self) -> None:
        tree = self.selected()
        if not tree or not self.repo or self.busy:
            return
        if tree.path in self.setup_tasks and not self.setup_tasks[tree.path].done():
            self.report("Cancel setup with x before removing this worktree", error=True)
            return
        repo = self.repo
        self.push_screen(
            ConfirmScreen(
                f"Remove {tree.label}?\n\n{tree.path}\n\n"
                "Git refuses dirty or locked worktrees. The branch is kept."
            ),
            lambda yes: self.delete(repo, tree) if yes else None,
        )

    @work(group="mutation")
    async def delete(self, repo: Repository, tree: Worktree) -> None:
        if self.busy:
            return
        self.busy = True
        self.render_status()
        try:
            await remove_worktree(repo, tree)
            self.report(f"Removed {tree.path}; branch {tree.branch} retained")
        except (CommandError, ValueError) as error:
            self.report(str(error), error=True)
        finally:
            self.busy = False
            if self.repo:
                self.refresh_repository(self.repo)
            self.render_status()

    def action_refresh(self) -> None:
        if self.repo:
            self.refresh_repository(self.repo)

    @work(group="mutation")
    async def action_fetch(self) -> None:
        if not self.repo or self.busy:
            return
        repo = self.repo
        self.busy = True
        self.render_status()
        try:
            await run("git", "fetch", "origin", cwd=repo.directory, timeout=120)
            self.report(f"Fetched origin for {repo.name}")
        except CommandError as error:
            self.report(str(error), error=True)
        finally:
            self.busy = False
            if self.repo:
                self.refresh_repository(self.repo)
            self.render_status()

    @work(group="open-pr", exclusive=True)
    async def action_pr(self) -> None:
        tree = self.selected()
        if tree and self.repo:
            pr = self.github.get(self.repo.path, GitHubSnapshot()).prs.get(tree.branch)
            if pr:
                try:
                    args = ["--repo", self.repo.github] if self.repo.github else []
                    await run(
                        "gh", "pr", "view", str(pr.number), *args, "--web", cwd=self.repo.directory
                    )
                except CommandError as error:
                    self.report(str(error), error=True)
            else:
                self.report("No PR for this branch")

    def terminal_command(self, args: list[str]) -> None:
        tree = self.selected()
        if not tree or tree.bare or tree.prunable:
            return
        try:
            with self.suspend():
                environment = {**os.environ, "TUIREE_WORKTREE_PATH": str(tree.path)}
                subprocess.run(args, cwd=tree.path, env=environment, check=False)
        except (OSError, ValueError) as error:
            self.report(str(error), error=True)
        self.action_refresh()

    def action_shell(self) -> None:
        # Enter on the repo list moves to its worktrees.
        if isinstance(self.focused, ListView):
            self.action_trees()
        elif isinstance(self.focused, DataTable):
            self.terminal_command([os.environ.get("SHELL", "/bin/sh"), "-i"])

    @on(DataTable.RowSelected, "#tree-table")
    def tree_enter(self) -> None:
        self.action_shell()

    @work(group="open-worktree")
    async def action_open(self) -> None:
        tree = self.selected()
        if not tree or not self.repo or tree.bare or tree.prunable:
            return
        template = self.repo.open_command or self.config.open_command
        if not template:
            self.action_editor()
            return
        if tree.path in self.opening_paths:
            return
        self.opening_paths.add(tree.path)
        try:
            command = template.replace("${path}", shlex.quote(str(tree.path)))
            await run(os.environ.get("SHELL", "/bin/sh"), "-lc", command, cwd=tree.path)
            self.report(f"Opened {tree.label}")
        except CommandError as error:
            self.report(f"Could not open {tree.label}: {error}", error=True)
        finally:
            self.opening_paths.discard(tree.path)

    def action_editor(self) -> None:
        command = self.config.editor or os.environ.get("VISUAL") or os.environ.get("EDITOR") or "vi"
        try:
            self.terminal_command([*shlex.split(command), "."])
        except ValueError as error:
            self.report(f"Invalid editor command: {error}", error=True)

    async def on_unmount(self) -> None:
        self.stopping = True
        tasks = list(self.setup_tasks.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
