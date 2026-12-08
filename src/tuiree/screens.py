from __future__ import annotations

from dataclasses import replace

from rich.text import Text
from textual import on, work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.events import Key
from textual.screen import ModalScreen
from textual.widgets import Button, Checkbox, Input, Label, OptionList, Static, TextArea

from tuiree.config import Config, Repository, expand
from tuiree.git import RemoteBranch, list_remote_branches, repository_root, worktree_destination
from tuiree.process import CommandError, run


class Dialog(ModalScreen):
    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def action_cancel(self) -> None:
        self.dismiss(None)

    def error(self, message: str) -> None:
        self.query_one("#error", Static).update(message)


class RepositoryScreen(Dialog):
    def __init__(self, repository: Repository | None = None) -> None:
        super().__init__()
        self.repository = repository

    def compose(self) -> ComposeResult:
        repo = self.repository or Repository("", "")
        with VerticalScroll(classes="dialog"):
            yield Label(
                "EDIT REPOSITORY" if self.repository else "REGISTER REPOSITORY", classes="title"
            )
            yield Label("Git checkout path")
            yield Input(repo.path, placeholder="~/code/my-repo", id="repo-path")
            yield Label("Display name (also used for the worktree folder)")
            yield Input(repo.name, placeholder="my-repo", id="repo-name")
            yield Label("Default base ref · empty = origin/HEAD, main, master, HEAD")
            yield Input(repo.base, placeholder="origin/main", id="repo-base")
            yield Label("Worktrees root override · empty = global setting")
            yield Input(repo.worktrees_path, placeholder="~/worktrees", id="repo-root")
            yield Label("GitHub override · optional OWNER/REPO or HOST/OWNER/REPO")
            yield Input(repo.github, placeholder="owner/repo", id="repo-github")
            yield Label("Open command · empty = global setting; ${path} is shell-quoted")
            yield Input(
                repo.open_command, placeholder="~/bin/open-worktree ${path}", id="repo-open"
            )
            yield Label("Setup script · runs in each new worktree; Ctrl+Enter saves")
            yield TextArea(repo.setup, id="setup-command")
            yield Static("", id="error", markup=False)
            with Horizontal(classes="buttons"):
                yield Button("Save", variant="primary", id="save")
                yield Button("Cancel", id="cancel")

    BINDINGS = [*Dialog.BINDINGS, Binding("ctrl+enter", "save", "Save")]

    def action_save(self) -> None:
        self.run_worker(self.save(), exclusive=True)

    @on(Button.Pressed, "#save")
    async def save(self) -> None:
        try:
            directory = await repository_root(expand(self.query_one("#repo-path", Input).value))
            name = self.query_one("#repo-name", Input).value.strip() or directory.name
            if name in {".", ".."} or "/" in name or "\\" in name:
                raise ValueError("Name must be a single folder name")
            for other in self.app.config.repositories:
                if other is self.repository:
                    continue
                if other.name == name or other.directory == directory:
                    raise ValueError("That repository path or display name is already registered")
            repo = Repository(
                name=name,
                path=str(directory),
                base=self.query_one("#repo-base", Input).value.strip(),
                setup=self.query_one("#setup-command", TextArea).text,
                worktrees_path=self.query_one("#repo-root", Input).value.strip(),
                github=self.query_one("#repo-github", Input).value.strip(),
                open_command=self.query_one("#repo-open", Input).value.strip(),
            )
            self.dismiss(repo)
        except (CommandError, ValueError, OSError) as error:
            self.error(str(error))

    @on(Button.Pressed, "#cancel")
    def cancel(self) -> None:
        self.action_cancel()


class CreateScreen(Dialog):
    BINDINGS = [*Dialog.BINDINGS, Binding("ctrl+enter", "submit", "Create")]

    def __init__(self, config: Config, repo: Repository, base: str) -> None:
        super().__init__()
        self.config, self.repo, self.base = config, repo, base
        self.remote_branches: list[RemoteBranch] = []
        self.filtered_branches: list[RemoteBranch] = []
        self.loading_branches = False

    def compose(self) -> ComposeResult:
        with VerticalScroll(classes="dialog"):
            yield Label(f"NEW WORKTREE / {self.repo.name}", classes="title")
            yield Checkbox("Use existing remote branch", id="remote-mode")
            with Vertical(id="new-branch-fields"):
                yield Label("New branch")
                yield Input(placeholder="feature/my-change", id="branch")
                yield Label("Base ref · use an existing feature branch to build a stack")
                yield Input(self.base, id="base")
                yield Checkbox("Fetch origin before creating", id="fetch")
            with Vertical(id="remote-branch-fields"):
                yield Label("Search remote branches · ↓ to browse, Enter to create")
                yield Input(placeholder="Filter branches…", id="branch-search")
                yield OptionList(id="remote-branches")
                yield Static("", id="branch-status", markup=False)
                yield Button("Fetch remotes", id="fetch-remotes")
            yield Checkbox("Run repository setup script", value=bool(self.repo.setup), id="setup")
            yield Static("", id="preview", markup=False)
            yield Static("", id="error", markup=False)
            with Horizontal(classes="buttons"):
                yield Button("Create", variant="primary", id="create")
                yield Button("Cancel", id="cancel")

    def on_mount(self) -> None:
        self.query_one("#remote-branch-fields").display = False
        self.query_one("#branch", Input).focus()

    @on(Checkbox.Changed, "#remote-mode")
    def change_mode(self, event: Checkbox.Changed) -> None:
        self.query_one("#new-branch-fields").display = not event.value
        self.query_one("#remote-branch-fields").display = event.value
        self.error("")
        self.query_one("#preview", Static).update("")
        if event.value:
            self.query_one("#branch-search", Input).focus()
            self.load_branches()
        else:
            self.query_one("#branch", Input).focus()
            self.update_preview(self.query_one("#branch", Input).value)

    @work(group="remote-branches", exclusive=True)
    async def load_branches(self, fetch: bool = False) -> None:
        self.loading_branches = True
        self.query_one("#branch-status", Static).update("Fetching…" if fetch else "Loading…")
        self.query_one("#fetch-remotes", Button).disabled = True
        try:
            if fetch:
                await run("git", "fetch", "--all", "--prune", cwd=self.repo.directory, timeout=120)
            self.remote_branches = await list_remote_branches(self.repo)
            self.error("")
        except (CommandError, OSError) as error:
            self.error(str(error))
        finally:
            self.loading_branches = False
            self.query_one("#fetch-remotes", Button).disabled = False
            self.filter_branches()

    @on(Button.Pressed, "#fetch-remotes")
    def fetch_remotes(self) -> None:
        self.load_branches(fetch=True)

    @on(Input.Changed, "#branch-search")
    def filter_branches(self) -> None:
        query = self.query_one("#branch-search", Input).value.strip().casefold()
        self.filtered_branches = [
            branch for branch in self.remote_branches if query in branch.ref.casefold()
        ]
        options = self.query_one("#remote-branches", OptionList)
        options.clear_options()
        options.add_options(Text(branch.ref) for branch in self.filtered_branches)
        options.highlighted = 0 if self.filtered_branches else None
        if not self.loading_branches:
            message = f"{len(self.filtered_branches)} matching remote branches"
            if not self.remote_branches:
                message = "No remote branches found. Fetch remotes to refresh."
            elif not self.filtered_branches:
                message = "No matching remote branches."
            self.query_one("#branch-status", Static).update(message)
        self.remote_preview()

    def on_key(self, event: Key) -> None:
        if self.query_one("#branch-search", Input).has_focus and event.key in {"down", "up"}:
            options = self.query_one("#remote-branches", OptionList)
            options.focus()
            if event.key == "up" and self.filtered_branches:
                options.highlighted = len(self.filtered_branches) - 1
            event.stop()
            event.prevent_default()

    @on(OptionList.OptionHighlighted, "#remote-branches")
    def remote_preview(self) -> None:
        if not self.query_one("#remote-mode", Checkbox).value:
            return
        index = self.query_one("#remote-branches", OptionList).highlighted
        if index is not None and index < len(self.filtered_branches):
            self.update_preview(self.filtered_branches[index].branch)
        else:
            self.query_one("#preview", Static).update("")

    @on(Input.Changed, "#branch")
    def preview(self, event: Input.Changed) -> None:
        self.update_preview(event.value)

    def update_preview(self, branch: str) -> None:
        try:
            destination = worktree_destination(self.config, self.repo, branch)
            self.query_one("#preview", Static).update(f"Destination: {destination}")
        except ValueError as error:
            self.query_one("#preview", Static).update(str(error))

    def action_submit(self) -> None:
        branch = self.query_one("#branch", Input).value.strip()
        base = self.query_one("#base", Input).value.strip()
        remote = self.query_one("#remote-mode", Checkbox).value
        if remote:
            index = self.query_one("#remote-branches", OptionList).highlighted
            if self.loading_branches or index is None or index >= len(self.filtered_branches):
                self.error("Select a remote branch first")
                return
            selected = self.filtered_branches[index]
            branch, base = selected.branch, selected.ref
        if not branch or not base:
            self.error("Branch and base ref are required")
            return
        self.dismiss(
            (
                branch,
                base,
                self.query_one("#setup", Checkbox).value,
                self.query_one("#fetch", Checkbox).value if not remote else False,
                remote,
            )
        )

    @on(Button.Pressed, "#create")
    def submit(self) -> None:
        self.action_submit()

    @on(Input.Submitted)
    def input_submit(self) -> None:
        self.action_submit()

    @on(OptionList.OptionSelected, "#remote-branches")
    def remote_submit(self) -> None:
        self.action_submit()

    @on(Button.Pressed, "#cancel")
    def cancel(self) -> None:
        self.action_cancel()


class ConfirmScreen(Dialog):
    BINDINGS = [*Dialog.BINDINGS, Binding("enter", "confirm", "Confirm")]

    def __init__(self, message: str) -> None:
        super().__init__()
        self.message = message

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog compact"):
            yield Label("REMOVE WORKTREE", classes="title")
            yield Static(self.message, markup=False)
            with Horizontal(classes="buttons"):
                yield Button("Remove", variant="error", id="confirm")
                yield Button("Cancel", id="cancel")

    def action_confirm(self) -> None:
        self.dismiss(True)

    @on(Button.Pressed, "#confirm")
    def confirm(self) -> None:
        self.action_confirm()

    @on(Button.Pressed, "#cancel")
    def cancel(self) -> None:
        self.action_cancel()


class QuitScreen(Dialog):
    BINDINGS = [
        *Dialog.BINDINGS,
        Binding("enter,y", "confirm", "Quit", priority=True),
        Binding("n,q", "cancel", "Cancel"),
    ]

    def __init__(self, running_setups: int = 0) -> None:
        super().__init__()
        self.running_setups = running_setups

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog compact"):
            yield Label("QUIT TUIREE", classes="title")
            message = "Quit Tuiree?"
            if self.running_setups:
                message += f"\n\n{self.running_setups} running setup job(s) will be stopped."
            yield Static(message, markup=False)
            with Horizontal(classes="buttons"):
                yield Button("Quit", variant="primary", id="quit-confirm")
                yield Button("Cancel", id="quit-cancel")

    def action_confirm(self) -> None:
        self.dismiss(True)

    @on(Button.Pressed, "#quit-confirm")
    def confirm(self) -> None:
        self.action_confirm()

    @on(Button.Pressed, "#quit-cancel")
    def cancel(self) -> None:
        self.action_cancel()


class HelpScreen(Dialog):
    def compose(self) -> ComposeResult:
        with VerticalScroll(classes="dialog"):
            yield Label("TUIREE / KEY BINDINGS", classes="title")
            yield Static(
                "j / k, ↓ / ↑    Move selection\n"
                "h / l           Repositories / worktrees\n"
                "g g / G         First / last item\n"
                "Tab / Shift+Tab Cycle focus\n"
                "/               Filter branches and PR titles\n"
                "Esc             Clear filter / close dialog\n\n"
                "a               Register repository\n"
                "e               Edit repo / setup script\n"
                "c               Create worktree (new or remote branch)\n"
                "Enter           Shell in selected worktree (exit to return)\n"
                "o               Open selected worktree (Herdr / configured command)\n"
                "p               Open PR in browser via gh\n"
                "P               PR page: your and colleagues' open PRs\n"
                "Ctrl+P          Switch worktrees / PRs (also while filtering)\n"
                "                1 mine · 2 colleagues · e edit query\n"
                "                n needs-review filter\n"
                "                o/p open GitHub · c create PR worktree\n"
                "i               Focus details / toggle on narrow terminals\n"
                "s               Run / retry setup\n"
                "x               Cancel selected setup\n"
                "d               Remove worktree (confirmation; branch kept)\n"
                "f               Fetch origin and refresh\n"
                "r               Refresh Git + GitHub\n"
                "?               Help\n"
                "q / Ctrl+Q      Quit with confirmation\n\n"
                "Setup logs appear in the right pane. GitHub refreshes in the\n"
                "background. Git sync counts use the last fetched refs.\n"
                "Shell/editor sessions pause the TUI; close them to return.\n"
                "Esc closes this help.",
                markup=False,
            )


def updated_config(config: Config, old: Repository | None, new: Repository) -> Config:
    repos = [new if repo is old else repo for repo in config.repositories]
    if old is None:
        repos.append(new)
    return replace(config, repositories=repos)
