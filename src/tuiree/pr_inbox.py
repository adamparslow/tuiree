from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from urllib.parse import urlparse

from tuiree.config import Repository
from tuiree.github import gh_request
from tuiree.process import CommandError


@dataclass
class InboxPR:
    repo: Repository
    number: int
    title: str
    url: str
    author: str
    branch: str
    base: str
    head: str
    draft: bool = False
    own: bool = False
    review: str = "Unknown"
    reason: str = "Review information unavailable."

    @property
    def key(self) -> str:
        return self.url

    @property
    def needs_review(self) -> bool:
        return self.review in {"Needs review", "Review again", "Requested"}


@dataclass
class InboxSnapshot:
    prs: list[InboxPR] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    viewer: str = ""


def review_status(pr: InboxPR, viewer: str, reviews: list[dict], requested: list[str]) -> None:
    """Compare the last submitted review's commit with the current PR head."""
    if pr.own:
        pr.review, pr.reason = "Your PR", "You authored this PR."
    elif pr.draft:
        pr.review, pr.reason = "Draft", "Draft PRs do not need review yet."
    elif viewer.casefold() in {login.casefold() for login in requested}:
        pr.review, pr.reason = "Requested", "Your review is explicitly requested."
    else:
        submitted = [
            review
            for review in reviews
            if (review.get("user") or {}).get("login", "").casefold() == viewer.casefold()
            and review.get("submitted_at")
            and review.get("state") != "PENDING"
        ]
        latest = max(
            submitted,
            key=lambda review: (review["submitted_at"], review.get("id", 0)),
            default=None,
        )
        if latest is None:
            pr.review, pr.reason = "Needs review", "You have not submitted a review."
        elif latest.get("state") == "DISMISSED":
            pr.review, pr.reason = "Review again", "Your last review was dismissed."
        elif not latest.get("commit_id"):
            pr.review, pr.reason = "Unknown", "GitHub did not return the reviewed commit."
        elif latest["commit_id"] != pr.head:
            pr.review, pr.reason = "Review again", "The PR head changed since your last review."
        else:
            state = latest.get("state", "reviewed").lower().replace("_", " ")
            pr.review, pr.reason = (
                "Reviewed",
                f"Your {state} review covers the current head commit.",
            )


async def fetch_inbox(
    repo: Repository,
    query: str,
    *,
    on_update: Callable[[InboxSnapshot], None] | None = None,
) -> InboxSnapshot:
    """Publish PR metadata first, then fill in reviews without holding up the list."""
    snapshot = InboxSnapshot()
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
        host = urlparse(identity["url"]).hostname or "github.com"

        async def api(endpoint: str, *, pages: bool = False):
            output = await gh_request(
                "api",
                "--hostname",
                host,
                endpoint,
                *(["--paginate", "--slurp"] if pages else []),
                cwd=repo.directory,
            )
            data = json.loads(output)
            return [row for page in data for row in page] if pages else data

        user = await api("user")
        snapshot.viewer = user["login"]
        endpoint = f"repos/{identity['nameWithOwner']}/pulls"
        rows = await api(f"{endpoint}?state=open&per_page=100", pages=True)
        matches: set[int] = set()
        requested_by_pr: dict[int, list[str]] = {}

        def publish_prs() -> None:
            for row in rows:
                author = (row.get("user") or {}).get("login", "")
                if row["number"] in requested_by_pr or (
                    author.casefold() != snapshot.viewer.casefold() and row["number"] not in matches
                ):
                    continue
                pr = InboxPR(
                    repo=repo,
                    number=row["number"],
                    title=row["title"],
                    url=row["html_url"],
                    author=author,
                    branch=row["head"]["ref"],
                    base=row["base"]["ref"],
                    head=row["head"]["sha"],
                    draft=row.get("draft", False),
                    own=author.casefold() == snapshot.viewer.casefold(),
                )
                requested = [user["login"] for user in row.get("requested_reviewers", [])]
                requested_by_pr[pr.number] = requested
                if (
                    pr.own
                    or pr.draft
                    or snapshot.viewer.casefold() in {login.casefold() for login in requested}
                ):
                    review_status(pr, snapshot.viewer, [], requested)
                else:
                    pr.review, pr.reason = "Loading", "Loading your review history…"
                snapshot.prs.append(pr)
            if on_update:
                on_update(snapshot)

        # Your PRs are usable even while a colleague search is still running.
        publish_prs()
        if query.strip():
            try:
                # Intersect with the open-PR listing below: even OR/repo/state
                # qualifiers cannot introduce closed PRs or other repositories.
                # REST issue search does not support wrapping qualifiers in
                # parentheses; e.g. (author:login) silently yields no matches.
                search = f"repo:{identity['nameWithOwner']} is:pr is:open {query.strip()}"
                pages = json.loads(
                    await gh_request(
                        "api",
                        "--hostname",
                        host,
                        "search/issues",
                        "--method",
                        "GET",
                        "-f",
                        f"q={search}",
                        "-f",
                        "per_page=100",
                        "--paginate",
                        "--slurp",
                        cwd=repo.directory,
                    )
                )
                for page in pages:
                    for item in page["items"]:
                        if (
                            item.get("repository_url", "")
                            .casefold()
                            .endswith(f"/repos/{identity['nameWithOwner']}".casefold())
                            and "pull_request" in item
                        ):
                            matches.add(item["number"])
                if any(page.get("incomplete_results") for page in pages):
                    snapshot.errors.append(
                        "GitHub search returned incomplete results; press r to retry."
                    )
                if any(page.get("total_count", 0) > 1000 for page in pages):
                    snapshot.errors.append(
                        "GitHub search returns at most 1,000 matches; narrow your query."
                    )
            except (CommandError, OSError, ValueError, KeyError, TypeError) as error:
                snapshot.errors.append(f"Query: {error}")
        publish_prs()

        semaphore = asyncio.Semaphore(4)

        async def enrich(pr: InboxPR) -> None:
            requested = requested_by_pr[pr.number]
            if pr.review != "Loading":
                return
            async with semaphore:
                try:
                    reviews = await api(f"{endpoint}/{pr.number}/reviews?per_page=100", pages=True)
                    review_status(pr, snapshot.viewer, reviews, requested)
                except (CommandError, OSError, ValueError, KeyError, TypeError) as error:
                    pr.review, pr.reason = "Unknown", "Review information unavailable."
                    snapshot.errors.append(f"#{pr.number} reviews: {error}")
                if on_update:
                    on_update(snapshot)

        await asyncio.gather(*(enrich(pr) for pr in snapshot.prs))
    except (CommandError, OSError, ValueError, KeyError, TypeError) as error:
        snapshot.errors.append(str(error))
    return snapshot
