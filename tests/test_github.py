import json

import pytest

from tuiree.github import (
    GitHubSnapshot,
    PullRequest,
    checks_status,
    enrich_native_stacks,
    fetch_github,
    gh_request,
    parse_pr,
    stack_for,
)
from tuiree.process import CommandError


def pr(number, branch, base="main", **kwargs):
    return PullRequest(
        number, branch, f"https://github.com/o/r/pull/{number}", "OPEN", branch, base, **kwargs
    )


def test_stack_inference_preserves_siblings_and_ignores_forks():
    root = pr(1, "foundation")
    middle = pr(2, "api", "foundation")
    top = pr(3, "ui", "api")
    sibling = pr(4, "docs", "foundation")
    fork = pr(5, "external", "foundation", cross_repo=True)
    prs = {item.branch: item for item in [root, middle, top, sibling, fork]}
    assert [(depth, item.number) for depth, item in stack_for(top, prs)] == [
        (0, 1),
        (1, 2),
        (2, 3),
        (1, 4),
    ]
    assert stack_for(fork, prs) == []


def test_cycles_terminate():
    one, two = pr(1, "one", "two"), pr(2, "two", "one")
    assert len(stack_for(one, {"one": one, "two": two})) == 2


@pytest.mark.parametrize(
    ("checks", "expected"),
    [
        ([], "none"),
        ([{"conclusion": "SUCCESS"}, {"state": "SUCCESS"}], "passing"),
        ([{"status": "IN_PROGRESS"}], "pending"),
        ([{"conclusion": "FAILURE"}, {"status": "QUEUED"}], "failing"),
        ([{"conclusion": "SKIPPED"}, {"conclusion": "NEUTRAL"}], "passing"),
        ([{"state": "ERROR"}], "failing"),
    ],
)
def test_check_rollup(checks, expected):
    assert checks_status(checks) == expected


async def test_native_stack_membership_and_unsupported_server(monkeypatch, repo):
    calls = []

    async def fake_run(*args, **kwargs):
        calls.append(args)
        if args[1:3] == ("repo", "view"):
            return json.dumps({"nameWithOwner": "o/r", "url": "https://git.example.com/o/r"})
        return json.dumps(
            {
                "data": {
                    "repository": {
                        "p1": {"stackEntry": {"position": 2}, "stack": {"size": 3, "number": 8}}
                    }
                }
            }
        )

    monkeypatch.setattr("tuiree.github.run", fake_run)
    item = pr(1, "feature")
    snapshot = GitHubSnapshot({"feature": item})
    await enrich_native_stacks(repo, snapshot)
    assert (item.stack_position, item.stack_size, item.stack_number) == (2, 3, 8)
    assert calls[1][:5] == ("gh", "api", "--hostname", "git.example.com", "graphql")

    async def unsupported(*args, **kwargs):
        raise CommandError("Cannot query field stack")

    monkeypatch.setattr("tuiree.github.run", unsupported)
    await enrich_native_stacks(repo, snapshot)
    assert snapshot.error == ""


def pr_row(number, branch, base="main", **extra):
    return {
        "number": number,
        "title": branch,
        "url": f"https://github.com/o/r/pull/{number}",
        "state": "OPEN",
        "headRefName": branch,
        "baseRefName": base,
        **extra,
    }


async def test_discovery_is_lightweight_and_ci_is_only_loaded_for_local_branches(monkeypatch, repo):
    calls = []
    repo.github = "o/r"
    rows = [pr_row(1, "foundation"), pr_row(2, "feature", "foundation"), pr_row(3, "unrelated")]

    async def fake_run(*args, **kwargs):
        calls.append(args)
        if args[1:3] == ("pr", "list"):
            assert "statusCheckRollup" not in args[args.index("--json") + 1]
            assert args[args.index("--repo") + 1] == "o/r"
            return json.dumps(rows)
        if args[1:3] == ("pr", "view"):
            assert args[3] == "2"
            assert "statusCheckRollup" in args[args.index("--json") + 1]
            return json.dumps({**rows[1], "statusCheckRollup": [{"conclusion": "SUCCESS"}]})
        if args[1:3] == ("repo", "view"):
            return json.dumps({"nameWithOwner": "o/r"})
        query = args[args.index("-f") + 1]
        assert "p2: pullRequest" in query
        assert "p1: pullRequest" not in query
        assert "p3: pullRequest" not in query
        return json.dumps({"data": {"repository": {}}})

    monkeypatch.setattr("tuiree.github.run", fake_run)
    snapshot = await fetch_github(repo, ["feature", "feature", ""])
    assert snapshot.error == ""
    assert snapshot.prs["feature"].checks == "passing"
    assert snapshot.prs["foundation"].checks == "unknown"
    assert snapshot.prs["unrelated"].checks == "unknown"
    assert [item.number for _, item in stack_for(snapshot.prs["feature"], snapshot.prs)] == [1, 2]
    assert len([call for call in calls if call[1:3] == ("pr", "view")]) == 1


async def test_failed_discovery_still_loads_local_pr(monkeypatch, repo):
    list_calls = 0

    async def fake_run(*args, **kwargs):
        nonlocal list_calls
        if args[1:3] == ("pr", "list"):
            list_calls += 1
            raise CommandError("HTTP 504: 504 Gateway Timeout")
        if args[1:3] == ("pr", "view"):
            return json.dumps(pr_row(10, "feature", statusCheckRollup=[{"state": "SUCCESS"}]))
        raise CommandError("native stacks unavailable")

    async def no_delay(_):
        pass

    monkeypatch.setattr("tuiree.github.run", fake_run)
    monkeypatch.setattr("tuiree.github.asyncio.sleep", no_delay)
    snapshot = await fetch_github(repo, ["feature"])
    assert list_calls == 2
    assert "504" in snapshot.error
    assert snapshot.prs["feature"].checks == "passing"


async def test_ci_lookup_failure_preserves_metadata_and_other_prs(monkeypatch, repo):
    rows = [pr_row(1, "one"), pr_row(2, "two")]
    failures = 0

    async def fake_run(*args, **kwargs):
        nonlocal failures
        if args[1:3] == ("pr", "list"):
            return json.dumps(rows)
        if args[1:3] == ("pr", "view") and args[3] == "1":
            failures += 1
            raise CommandError("HTTP 504: 504 Gateway Timeout")
        if args[1:3] == ("pr", "view"):
            return json.dumps({**rows[1], "statusCheckRollup": [{"conclusion": "FAILURE"}]})
        raise CommandError("native stacks unavailable")

    async def no_delay(_):
        pass

    monkeypatch.setattr("tuiree.github.run", fake_run)
    monkeypatch.setattr("tuiree.github.asyncio.sleep", no_delay)
    snapshot = await fetch_github(repo, ["one", "two"])
    assert failures == 2
    assert snapshot.prs["one"].number == 1
    assert snapshot.prs["one"].checks == "unknown"
    assert snapshot.prs["two"].checks == "failing"
    assert "504" in snapshot.error


@pytest.mark.parametrize(
    "error",
    [
        "HTTP 502: Bad Gateway",
        "HTTP 503: unavailable",
        "HTTP 504: Gateway Timeout",
        "gh timed out after 45s",
    ],
)
async def test_transient_requests_retry_once_then_succeed(monkeypatch, repo, error):
    calls, delays = [], []

    async def fake_run(*args, **kwargs):
        calls.append(args)
        if len(calls) == 1:
            raise CommandError(error)
        return "[]"

    async def fake_sleep(delay):
        delays.append(delay)

    monkeypatch.setattr("tuiree.github.run", fake_run)
    monkeypatch.setattr("tuiree.github.asyncio.sleep", fake_sleep)
    assert await gh_request("pr", "list", cwd=repo.directory) == "[]"
    assert len(calls) == 2
    assert calls[0] == calls[1]
    assert delays == [1]


@pytest.mark.parametrize(
    "error",
    [
        "HTTP 401: Unauthorized",
        "HTTP 403: Forbidden",
        "Run gh auth login",
        "no pull requests found for branch main",
    ],
)
async def test_permanent_requests_are_not_retried(monkeypatch, repo, error):
    calls = []

    async def fake_run(*args, **kwargs):
        calls.append(args)
        raise CommandError(error)

    monkeypatch.setattr("tuiree.github.run", fake_run)
    with pytest.raises(CommandError, match=error):
        await gh_request("pr", "list", cwd=repo.directory)
    assert len(calls) == 1


def test_unfetched_checks_are_distinct_from_an_empty_rollup():
    assert parse_pr(pr_row(1, "feature")).checks == "unknown"
    assert parse_pr(pr_row(1, "feature", statusCheckRollup=[])).checks == "none"


async def test_github_auth_failure_is_visible(monkeypatch, repo):
    async def fake_run(*args, **kwargs):
        raise CommandError("Run gh auth login")

    monkeypatch.setattr("tuiree.github.run", fake_run)
    snapshot = await fetch_github(repo, ["main"])
    assert snapshot.error == "Run gh auth login"


async def test_closed_pr_lookup_and_no_pr_are_distinct_from_api_failure(monkeypatch, repo):
    async def fake_run(*args, **kwargs):
        if args[1:3] == ("pr", "list"):
            return "[]"
        if args[1:3] == ("pr", "view") and args[3] == "merged":
            return json.dumps(
                {
                    "number": 10,
                    "title": "Done",
                    "url": "url",
                    "state": "MERGED",
                    "headRefName": "merged",
                    "baseRefName": "main",
                }
            )
        if args[1:3] == ("pr", "view"):
            raise CommandError("no pull requests found for branch main")
        raise CommandError("native stacks unavailable")

    monkeypatch.setattr("tuiree.github.run", fake_run)
    snapshot = await fetch_github(repo, ["main", "merged"])
    assert snapshot.prs["merged"].state == "MERGED"
    assert snapshot.error == ""


async def test_pr_page_branch_uses_saved_pr_url_and_includes_intentional_fork(monkeypatch, repo):
    async def fake_run(*args, **kwargs):
        if args[:2] == ("git", "config"):
            return "branch.pr/42.tuiree-pr https://github.com/o/r/pull/42\n"
        if args[1:3] == ("pr", "list"):
            return json.dumps([pr_row(9, "feature")])
        if args[1:3] == ("pr", "view"):
            assert args[3] == "https://github.com/o/r/pull/42"
            return json.dumps(
                pr_row(
                    42,
                    "feature",
                    isCrossRepository=True,
                    statusCheckRollup=[{"conclusion": "SUCCESS"}],
                )
            )
        raise CommandError("native stacks unavailable")

    monkeypatch.setattr("tuiree.github.run", fake_run)
    snapshot = await fetch_github(repo, ["pr/42"])
    assert snapshot.error == ""
    assert snapshot.prs["pr/42"].number == 42
    assert snapshot.prs["pr/42"].checks == "passing"
    assert snapshot.prs["feature"].number == 9
