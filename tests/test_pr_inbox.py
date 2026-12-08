import asyncio
import json

import pytest

from tuiree.config import Config, Repository
from tuiree.pr_inbox import InboxPR, fetch_inbox, review_status
from tuiree.process import CommandError


def inbox_pr(repo=None, **kwargs):
    return InboxPR(
        repo or Repository("example", "/tmp/repo"),
        42,
        "A useful change",
        "https://github.com/o/r/pull/42",
        "colleague",
        "feature",
        "main",
        "new-head",
        **kwargs,
    )


def review(commit="new-head", state="APPROVED", user="me", date="2026-12-01T10:00:00Z"):
    return {"user": {"login": user}, "submitted_at": date, "state": state, "commit_id": commit}


@pytest.mark.parametrize(
    ("reviews", "requested", "expected"),
    [
        ([], [], "Needs review"),
        ([review()], [], "Reviewed"),
        ([review(state="COMMENTED")], [], "Reviewed"),
        ([review(state="CHANGES_REQUESTED")], [], "Reviewed"),
        ([review(commit="old-head")], [], "Review again"),
        ([review(state="DISMISSED")], [], "Review again"),
        ([review(state="PENDING")], [], "Needs review"),
        ([review(user="another-person")], [], "Needs review"),
        ([review()], ["ME"], "Requested"),
        ([review(commit=None)], [], "Unknown"),
        ([review(), review(commit="old-head", date="2026-11-01T10:00:00Z")], [], "Reviewed"),
    ],
)
def test_review_rules(reviews, requested, expected):
    pr = inbox_pr()
    review_status(pr, "me", reviews, requested)
    assert pr.review == expected
    assert pr.needs_review == (expected in {"Needs review", "Review again", "Requested"})


@pytest.mark.parametrize(
    ("kwargs", "expected"), [({"own": True}, "Your PR"), ({"draft": True}, "Draft")]
)
def test_own_and_draft_prs_never_need_review(kwargs, expected):
    pr = inbox_pr(**kwargs)
    review_status(pr, "me", [], ["me"])
    assert pr.review == expected
    assert not pr.needs_review


def api_pr(number, author="colleague", **kwargs):
    return {
        "number": number,
        "title": f"Change {number}",
        "html_url": f"https://github.com/o/r/pull/{number}",
        "user": {"login": author},
        "head": {"ref": "same-name", "sha": "new-head"},
        "base": {"ref": "main"},
        **kwargs,
    }


async def test_paginated_discovery_filters_authors_keeps_forks_and_isolates_review_failures(
    repo, monkeypatch
):
    calls = []

    async def gh(*args, **kwargs):
        calls.append(args)
        if args[:2] == ("repo", "view"):
            return json.dumps({"nameWithOwner": "o/r", "url": "https://git.example.com/o/r"})
        assert args[2] == "git.example.com"
        endpoint = args[3]
        if endpoint == "user":
            return '{"login":"me"}'
        assert "--paginate" in args and "--slurp" in args
        if endpoint == "search/issues":
            assert "q=repo:o/r is:pr is:open author:COLLEAGUE" in args
            assert "--method" in args and "GET" in args
            return json.dumps(
                [
                    {"items": [search_pr(3), search_pr(4)]},
                    {"items": [search_pr(5), search_pr(6)]},
                ]
            )
        if endpoint.startswith("repos/o/r/pulls?"):
            return json.dumps(
                [
                    [api_pr(1, "ME"), api_pr(2, "untracked")],
                    [
                        api_pr(3),
                        api_pr(4),
                        api_pr(5, draft=True),
                        api_pr(6, requested_reviewers=[{"login": "me"}]),
                    ],
                ]
            )
        if "/3/reviews" in endpoint:
            return json.dumps(
                [[review(commit="old-head", date="2026-11-01T10:00:00Z")], [review()]]
            )
        if "/4/reviews" in endpoint:
            raise CommandError("review lookup failed")
        pytest.fail(f"Unexpected lookup: {args}")

    monkeypatch.setattr("tuiree.pr_inbox.gh_request", gh)
    snapshot = await fetch_inbox(repo, "author:COLLEAGUE")
    assert snapshot.viewer == "me"
    assert {pr.number: pr.review for pr in snapshot.prs} == {
        1: "Your PR",
        3: "Reviewed",
        4: "Unknown",
        5: "Draft",
        6: "Requested",
    }
    assert snapshot.errors == ["#4 reviews: review lookup failed"]
    assert len([call for call in calls if "/reviews?" in " ".join(call)]) == 2


async def test_inbox_auth_failure_is_visible(repo, monkeypatch):
    async def gh(*args, **kwargs):
        raise CommandError("Run gh auth login")

    monkeypatch.setattr("tuiree.pr_inbox.gh_request", gh)
    snapshot = await fetch_inbox(repo, "")
    assert snapshot.prs == []
    assert snapshot.errors == ["Run gh auth login"]


def test_query_config_migrates_colleagues_and_roundtrips_custom_query(tmp_path):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"github_colleagues": ["@Alice", "alice", "bob-123"]}))
    config = Config.load(path)
    assert config.github_pr_query == "author:Alice author:bob-123"
    config.github_pr_query = 'review-requested:me label:"ready to review" -is:draft'
    config.save(path)
    assert Config.load(path).github_pr_query == config.github_pr_query
    assert "github_colleagues" not in json.loads(path.read_text())
    for invalid in [[], 1, None]:
        path.write_text(json.dumps({"github_pr_query": invalid}))
        with pytest.raises(ValueError, match="github_pr_query"):
            Config.load(path)
    for invalid in ["alice", ["alice/repo"], [1], [""]]:
        path.write_text(json.dumps({"github_colleagues": invalid}))
        with pytest.raises(ValueError, match="GitHub|github_colleagues"):
            Config.load(path)


def search_pr(number, repo="o/r", **kwargs):
    return {
        "number": number,
        "repository_url": f"https://api.github.com/repos/{repo}",
        "pull_request": {},
        **kwargs,
    }


@pytest.mark.parametrize(
    "query",
    ["", "author:julie-fau", "author:alice author:bob", 'label:"ready for review" -is:draft'],
)
async def test_custom_query_scope_own_prs_and_search_warnings(repo, monkeypatch, query):
    async def gh(*args, **kwargs):
        if args[:2] == ("repo", "view"):
            return json.dumps({"nameWithOwner": "o/r", "url": "https://github.com/o/r"})
        endpoint = args[3]
        if endpoint == "user":
            return '{"login":"me"}'
        if endpoint.startswith("repos/o/r/pulls?"):
            return json.dumps([[api_pr(1, "me"), api_pr(2), api_pr(3), api_pr(4)]])
        if endpoint == "search/issues":
            # The REST search endpoint treats added parentheses as search text,
            # making otherwise-valid author queries silently return no matches.
            assert f"q=repo:o/r is:pr is:open {query}" in args
            return json.dumps(
                [
                    {
                        "items": [search_pr(2), search_pr(3, "other/repo"), search_pr(99)],
                        "total_count": 1001,
                        "incomplete_results": True,
                    }
                ]
            )
        if "/2/reviews" in endpoint:
            return "[[]]"
        pytest.fail(f"Unexpected lookup: {args}")

    monkeypatch.setattr("tuiree.pr_inbox.gh_request", gh)
    snapshot = await fetch_inbox(repo, query)
    assert [pr.number for pr in snapshot.prs] == ([1, 2] if query else [1])
    assert snapshot.prs[0].own
    if query:
        assert "incomplete" in snapshot.errors[0]
        assert "1,000" in snapshot.errors[1]


async def test_query_failure_preserves_own_prs(repo, monkeypatch):
    async def gh(*args, **kwargs):
        if args[:2] == ("repo", "view"):
            return json.dumps({"nameWithOwner": "o/r", "url": "https://github.com/o/r"})
        if args[3] == "user":
            return '{"login":"me"}'
        if args[3] == "search/issues":
            raise CommandError("Invalid query (HTTP 422)")
        return json.dumps([[api_pr(1, "me"), api_pr(2)]])

    monkeypatch.setattr("tuiree.pr_inbox.gh_request", gh)
    snapshot = await fetch_inbox(repo, "invalid:query")
    assert [pr.number for pr in snapshot.prs] == [1]
    assert snapshot.errors == ["Query: Invalid query (HTTP 422)"]


async def test_pr_metadata_is_published_before_search_and_reviews_finish(repo, monkeypatch):
    searching, reviewing = asyncio.Event(), asyncio.Event()
    release_search, release_reviews = asyncio.Event(), asyncio.Event()
    updates = []

    async def gh(*args, **kwargs):
        if args[:2] == ("repo", "view"):
            return json.dumps({"nameWithOwner": "o/r", "url": "https://github.com/o/r"})
        endpoint = args[3]
        if endpoint == "user":
            return '{"login":"me"}'
        if endpoint.startswith("repos/o/r/pulls?"):
            return json.dumps([[api_pr(1, "me"), api_pr(2)]])
        if endpoint == "search/issues":
            searching.set()
            await release_search.wait()
            return json.dumps([{"items": [search_pr(2)]}])
        reviewing.set()
        await release_reviews.wait()
        return json.dumps([[review()]])

    def update(snapshot):
        updates.append({pr.number: pr.review for pr in snapshot.prs})

    monkeypatch.setattr("tuiree.pr_inbox.gh_request", gh)
    task = asyncio.create_task(fetch_inbox(repo, "author:colleague", on_update=update))
    try:
        await asyncio.wait_for(searching.wait(), timeout=2)
        assert updates[-1] == {1: "Your PR"}
        assert not task.done()
        release_search.set()
        await asyncio.wait_for(reviewing.wait(), timeout=2)
        assert updates[-1] == {1: "Your PR", 2: "Loading"}
        assert not task.done()
        release_reviews.set()
        await task
        assert updates[-1] == {1: "Your PR", 2: "Reviewed"}
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
