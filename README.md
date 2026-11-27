> [!NOTE]
> **This is an AI-generated tool.**

# Tuiree

A Vim-friendly **terminal worktree manager**. Register your repositories, create a
worktree with a new branch, run that repository's setup script, and see GitHub PR,
review, CI, and stack status without leaving the terminal.

Built with Python and [Textual](https://textual.textualize.io/). Inspired by
Forestree's repository registry and per-repository setup hooks.

## Run

Requires Python 3.11+, Git, and `gh` on your PATH. With `uv`:

```sh
# From this project directory:
uv sync --python 3.13
uv run tuiree
```

To make `tuiree` available everywhere:

```sh
uv tool install --python 3.13 /Users/adamp/code/tuiree
tuiree
```

Or install with `pip install .` inside a Python virtual environment.

For GitHub, use your existing CLI login (`gh auth status`; `gh auth login` if
needed). Local worktree management still works when GitHub is unavailable.

## First use

1. Press **a** to register a Git checkout. Give it a name and optionally a setup
   script such as `npm ci`, `uv sync`, or `./scripts/bootstrap.sh`.
2. Press **l** (or Enter on a repository) to focus its worktrees.
3. Press **c**, enter a new branch and its base ref, then Create. The worktree is
   created at `~/worktrees/<repo-name>/<branch>`. Branch names with slashes keep
   their directory structure. You can choose to fetch origin first and skip setup.
4. Watch setup output in the details pane. **s** retries setup; **x** cancels it.
5. **Enter** starts a shell in the worktree; exit that shell to return. **o** opens
   the worktree using its configured open command (e.g. Herdr); **p** opens its PR
   in your browser.

Existing worktrees are discovered directly from Git, including the primary
checkout. The selected repository refreshes every 60 seconds. Use **r** to refresh
immediately and **f** to fetch origin before refreshing. Sync counts are relative
to each branch's upstream and the last fetched refs.

At 120+ columns the repository list, worktrees, and details/logs are side by side.
Smaller terminals use **i** to toggle between worktrees and the inspector.

### Import Forestree

```sh
uv run tuiree import-forestree
# Or choose a particular file:
uv run tuiree import-forestree /path/to/.forestree
```

Imports repository paths/names, global setup defaults with per-section overrides,
`actions.open` (global and per-repository), and `worktreesPath` into Tuiree's own
config. Repeated imports skip registered
paths. Worktrees are discovered from Git; Forestree's config is not modified.

You can also register repositories from the CLI:

```sh
uv run tuiree add ~/code/my-repo --name my-repo --base origin/main --setup 'npm ci'
```

## Keys

| Key | Action |
| --- | --- |
| `j` / `k`, arrows | Move selection / scroll focused details |
| `h` / `l` | Focus repositories / worktrees |
| `gg` / `G` | First / last item |
| `Tab` / `Shift+Tab` | Cycle focus |
| `/` | Filter by branch, path, or PR title |
| `Esc` | Clear filter / close dialog |
| `a` | Register a repository |
| `e` | Edit the selected repository and setup script |
| `c` | Create a worktree with a new branch |
| `Enter` | Shell in worktree / focus worktrees from repo list |
| `o` | Open worktree via configured script (e.g. Herdr) |
| `p` | Open PR in browser |
| `i` | Focus details / toggle inspector on narrow terminals |
| `s` / `x` | Run or retry / cancel setup |
| `d` | Remove worktree, with confirmation |
| `f` | Fetch origin and refresh |
| `r` | Refresh local and GitHub status |
| `?` | Help |
| `q` / `Ctrl+Q` | Show quit confirmation (`Enter` / `y` confirms; `Esc` / `n` cancels) |

While typing, inputs use their normal editing keys. Repository setup scripts use
a multiline text area; **Ctrl+Enter** saves, or Tab to the Save button.

Removal uses `git worktree remove` without force: Git refuses dirty and locked
worktrees, and Tuiree protects the primary and registered checkouts. The branch
is retained.

## GitHub and stacks

The table shows PR number/state, CI rollup, and stack information. The inspector
shows the title, base branch, review decision, URL, and dependency tree. Open,
draft, closed, and merged PRs are supported.

- **GitHub-native stacks:** when the server exposes `stack` / `stackEntry`, show
  the stack number, layer position/size, and known PR layers.
- **Branch-based stacks:** infer parent/child relationships when one PR's base
  is another open PR's head branch. Display a root-first dependency tree with
  each PR's state and CI, including sibling branches.

No `gh` extension is needed. Native stack fields are optional; inference works
on older GitHub servers. The app fetches up to 200 open PRs per repository and
looks up closed/merged PRs for local branches separately. A notice appears if
that limit is reached. Fork PRs are excluded from branch matching to prevent
unrelated branches with the same name being linked. Native layers outside the
fetched PR set are represented by the total stack size. Native membership queries
are scoped to local worktree PRs.

GitHub failures appear in the inspector; press **r** to retry. Calls run in the
background so repository navigation and local worktree operations stay usable.
PR discovery fetches lightweight metadata; CI checks are fetched separately for
local worktree branches to avoid oversized GraphQL requests. Dependency PRs whose
checks have not been fetched show CI as `unknown`. Gateway errors (502/503/504)
and command timeouts are retried once. If discovery or an individual CI lookup
fails, other successfully loaded PR data remains visible.

## Configuration

Default: `~/.config/tuiree/config.json` (honors `XDG_CONFIG_HOME`).

```sh
tuiree config-path
tuiree --config /path/to/config.json
```

Example:

```json
{
  "worktrees_path": "~/worktrees",
  "editor": "nvim",
  "open_command": "~/code/config/forestree-open-herdr ${path}",
  "refresh_seconds": 60,
  "repositories": [
    {
      "name": "my-repo",
      "path": "~/code/my-repo",
      "base": "origin/main",
      "setup": "npm ci && ./scripts/bootstrap.sh",
      "worktrees_path": "",
      "github": "",
      "open_command": ""
    }
  ]
}
```

- `base`: empty chooses `origin/HEAD`, then local `main` / `master`, then `HEAD`.
  Set a feature branch in the creation dialog to start the next layer of a stack.
- `worktrees_path`: repository override or global root. Paths expand `~` and
  environment variables. Repository display names must be unique folder names.
- `github`: optional `OWNER/REPO` or `HOST/OWNER/REPO` override; otherwise `gh`
  identifies the repository from its remotes.
- `open_command`: shell command for **o**, with an optional per-repository
  override. `${path}` is replaced with the shell-quoted absolute worktree path;
  leave it unquoted in the template, just like Forestree's `actions.open`.
  Runs asynchronously through `$SHELL -lc` in the selected worktree. Herdr's
  existing `forestree-open-herdr` script can focus an existing workspace or
  create its editor/agent/shell layout. Failures appear as notifications.
- `editor`: executable and arguments, e.g. `code --wait`, `cursor`, or `nvim`.
  Used when no `open_command` is configured. Defaults to `$VISUAL`, then `$EDITOR`,
  then `vi`. The worktree directory is
  appended as `.`. TUI resumes when the editor command exits.
- `refresh_seconds`: at least 10. Config changes outside the TUI are loaded on
  the next launch.

### Setup scripts

Setup runs automatically after successful creation, unless unchecked. It runs
with the worktree as its working directory, via `$SHELL -lc` (fallback `/bin/sh`),
and receives:

```text
TUIREE_REPO_PATH       registered repository's absolute path
TUIREE_WORKTREE_PATH   new worktree's absolute path
TUIREE_BRANCH          new branch name
```

For longer scripts, store them in the repo and configure `./scripts/setup.sh`.
Shell functions such as `nvm` need to be initialized explicitly in this
noninteractive login shell. For example:

```sh
export NVM_DIR="${NVM_DIR:-$HOME/.nvm}" COREPACK_ENABLE_DOWNLOAD_PROMPT=0
. "$NVM_DIR/nvm.sh" && nvm use && pnpm install
```

Scripts should be noninteractive: stdin is closed and combined stdout/stderr is
streamed into the inspector. Failed setup keeps the worktree and branch intact
for inspection/retry. Output and setup status are retained for the current app
session (bounded to the latest 2,000 output chunks). Confirming quit cancels
running setup process groups; cancelling the quit popup keeps them running.
**x** cancels only the selected worktree's setup.

## Development

```sh
uv sync --python 3.13
uv run pytest -q
uv run ruff check .
uv run ruff format --check .
```

Tests exercise real temporary Git repositories, hook execution/cancellation,
GitHub response handling and stack inference, and headless TUI keyboard/dialog
flows. GitHub is mocked in tests; no login or network access is required.
