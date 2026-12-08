from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

from tuiree.config import Repository
from tuiree.process import CommandError, run

LIST_FIELDS = (
    "number,title,url,state,isDraft,headRefName,baseRefName,reviewDecision,isCrossRepository"
)
FIELDS = LIST_FIELDS + ",statusCheckRollup"


async def gh_request(*args: str, cwd: Path) -> str:
    """Retry a transient server failure once; auth and validation errors fail immediately."""
    for attempt in range(2):
        try:
            return await run("gh", *args, cwd=cwd)
        except CommandError as error:
            transient = re.search(r"\bHTTP (?:502|503|504)\b", str(error)) or str(error).startswith(
                "gh timed out after "
            )
            if attempt or not transient:
                raise
            await asyncio.sleep(1)
    raise AssertionError("unreachable")


@dataclass
class PullRequest:
    number: int
    title: str
    url: str
    state: str
    branch: str
    base: str
    draft: bool = False
    review: str = ""
    checks: str = "none"
    cross_repo: bool = False
    stack_position: int = 0
    stack_size: int = 0
    stack_number: int = 0

    @property
    def status(self) -> str:
        return "DRAFT" if self.draft and self.state == "OPEN" else self.state


@dataclass
class GitHubSnapshot:
    prs: dict[str, PullRequest] = field(default_factory=dict)
    error: str = ""
    truncated: bool = False


def checks_status(checks: list[dict] | None) -> str:
    if not checks:
        return "none"
    states = [
        str(check.get("conclusion") or check.get("state") or check.get("status", ""))
        for check in checks
    ]
    if any(
        state
        in {
            "FAILURE",
            "ERROR",
            "TIMED_OUT",
            "CANCELLED",
            "ACTION_REQUIRED",
            "STARTUP_FAILURE",
            "STALE",
        }
        for state in states
    ):
        return "failing"
    if any(state not in {"SUCCESS", "NEUTRAL", "SKIPPED"} for state in states):
        return "pending"
    return "passing"


def parse_pr(data: dict) -> PullRequest:
    return PullRequest(
        number=data["number"],
        title=data["title"],
        url=data["url"],
        state=data["state"],
        branch=data["headRefName"],
        base=data["baseRefName"],
        draft=data.get("isDraft", False),
        review=data.get("reviewDecision", ""),
        checks=(
            checks_status(data["statusCheckRollup"]) if "statusCheckRollup" in data else "unknown"
        ),
        cross_repo=data.get("isCrossRepository", False),
    )


def stack_for(pr: PullRequest, prs: dict[str, PullRequest]) -> list[tuple[int, PullRequest]]:
    """Connected base/head dependencies, root-first; handle forks, cycles and siblings."""
    eligible = {branch: item for branch, item in prs.items() if not item.cross_repo}
    if pr.branch not in eligible:
        return []
    root = pr
    visited = {root.branch}
    while root.base in eligible and eligible[root.base].state == "OPEN":
        parent = eligible[root.base]
        if parent.branch in visited:
            break
        visited.add(parent.branch)
        root = parent
    result: list[tuple[int, PullRequest]] = []
    visited.clear()

    def walk(item: PullRequest, depth: int) -> None:
        if item.branch in visited:
            return
        visited.add(item.branch)
        result.append((depth, item))
        for child in sorted(eligible.values(), key=lambda value: value.number):
            if child.base == item.branch and child.state == "OPEN":
                walk(child, depth + 1)

    walk(root, 0)
    return result if len(result) > 1 else []


async def fetch_github(repo: Repository, branches: list[str]) -> GitHubSnapshot:
    repo_args = ["--repo", repo.github] if repo.github else []
    snapshot = GitHubSnapshot()
    errors: list[str] = []

    def record_error(error: Exception) -> None:
        message = str(error)
        if message not in errors:
            errors.append(message)
        snapshot.error = "\n".join(errors)

    try:
        # CI rollups fan out into dozens of checks per PR. Requesting them for
        # 200 PRs can make GitHub's GraphQL endpoint return a 504.
        output = await gh_request(
            "pr",
            "list",
            *repo_args,
            "--state",
            "open",
            "--limit",
            "200",
            "--json",
            LIST_FIELDS,
            cwd=repo.directory,
        )
        rows = json.loads(output)
        snapshot.truncated = len(rows) == 200
        for row in rows:
            pr = parse_pr(row)
            if not pr.cross_repo:
                snapshot.prs[pr.branch] = pr
    except (CommandError, ValueError, KeyError, TypeError) as error:
        # A failed discovery request must not prevent direct worktree PR lookups.
        record_error(error)

    semaphore = asyncio.Semaphore(4)
    # PR-page checkouts use a collision-safe local branch, including for forks.
    # Their saved URL identifies the PR independently of its actual head name.
    pr_targets: dict[str, str] = {}
    if any(re.fullmatch(r"pr/\d+", branch) for branch in branches):
        try:
            links = await run(
                "git",
                "config",
                "--get-regexp",
                r"^branch\.pr/[0-9]+\.tuiree-pr$",
                cwd=repo.directory,
            )
            for line in links.splitlines():
                key, _, url = line.partition(" ")
                if url:
                    pr_targets[key.removeprefix("branch.").removesuffix(".tuiree-pr")] = url
        except CommandError:
            pass

    async def lookup(branch: str) -> PullRequest | None:
        async with semaphore:
            known = snapshot.prs.get(branch)
            target = pr_targets.get(branch) or (str(known.number) if known else branch)
            try:
                output = await gh_request(
                    "pr", "view", target, *repo_args, "--json", FIELDS, cwd=repo.directory
                )
                pr = parse_pr(json.loads(output))
                return pr if not pr.cross_repo or branch in pr_targets else None
            except (CommandError, ValueError, KeyError, TypeError) as error:
                if "no pull requests found" not in str(error).lower():
                    record_error(error)
                return None

    # Load CI for local branches only, including closed/merged PRs and PRs outside
    # the discovery limit. The remaining metadata still supports stack inference.
    local_branches = sorted(set(branches) - {""})
    results = await asyncio.gather(*(lookup(branch) for branch in local_branches))
    for branch, pr in zip(local_branches, results, strict=True):
        if pr:
            snapshot.prs[branch] = pr
    await enrich_native_stacks(repo, snapshot, local_branches)
    return snapshot


async def enrich_native_stacks(
    repo: Repository, snapshot: GitHubSnapshot, branches: list[str] | None = None
) -> None:
    """GitHub's native stack fields are optional (older servers lack them)."""
    prs = [pr for branch, pr in snapshot.prs.items() if branches is None or branch in branches]
    if not prs:
        return
    try:
        identity = json.loads(
            await gh_request(
                "repo",
                "view",
                *([repo.github] if repo.github else []),
                "--json",
                "nameWithOwner,url",
                cwd=repo.directory,
            )
        )
        owner, name = identity["nameWithOwner"].split("/", 1)
        hostname = urlparse(identity.get("url", "https://github.com")).hostname or "github.com"
        for start in range(0, len(prs), 20):
            chunk = prs[start : start + 20]
            fields = " ".join(
                f"p{pr.number}: pullRequest(number: {pr.number}) "
                "{ stackEntry { position } stack { size number } }"
                for pr in chunk
            )
            query = (
                "query($owner: String!, $name: String!) { repository(owner: $owner, name: $name) { "
                + fields
                + " } }"
            )
            data = json.loads(
                await gh_request(
                    "api",
                    "--hostname",
                    hostname,
                    "graphql",
                    "-f",
                    f"query={query}",
                    "-f",
                    f"owner={owner}",
                    "-f",
                    f"name={name}",
                    cwd=repo.directory,
                )
            )
            nodes = data.get("data", {}).get("repository", {}) or {}
            for pr in chunk:
                node = nodes.get(f"p{pr.number}") or {}
                stack = node.get("stack") or {}
                entry = node.get("stackEntry") or {}
                size, position = stack.get("size", 0), entry.get("position", 0)
                if (
                    isinstance(size, int)
                    and isinstance(position, int)
                    and size >= 2
                    and 1 <= position <= size
                ):
                    pr.stack_size, pr.stack_position = size, position
                    pr.stack_number = stack.get("number", 0)
    except (CommandError, ValueError, KeyError, TypeError, AttributeError):
        # Native stack support is additive; branch dependency inference still works.
        return
