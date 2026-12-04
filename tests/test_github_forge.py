"""GitHubForge's token and Gate rules, against a scripted GitHub (httpx.MockTransport).

The live behaviour is the contract suite's (`just contract`); these pin the rules the
adapter itself owns: what a minted token is cut to, when one is reused, and what makes
a Gate config unsound.
"""

import json
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from depot.config import Credentials
from depot.forge.base import (
    AppNotInstalledError,
    BranchConflictError,
    ForgeError,
    GateStatus,
    HeadMovedError,
    PullRequestRef,
    Scope,
)
from depot.forge.github import NODE_LIMIT, TICKETS_QUERY, GitHubForge
from depot.forge.github_http import PAGE

REPO = "jeffrichley/proving"


@pytest.fixture(scope="module")
def credentials() -> Credentials:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    return Credentials(app_id="123", private_key=pem)


NEW_FILE_DIFF = """diff --git a/a.txt b/a.txt
new file mode 100644
--- /dev/null
+++ b/a.txt
@@ -0,0 +1 @@
+x
"""


class FakeGitHub:
    """A scripted GitHub: installations, token minting, rules and contents."""

    def __init__(self, clock: Callable[[], datetime]) -> None:
        self.clock = clock
        self.installed = {REPO}
        self.mint_bodies: list[dict[str, Any]] = []
        self.rules: list[dict[str, Any]] = []
        self.ruleset: dict[str, Any] = {
            "name": "main",
            "enforcement": "active",
            "bypass_actors": [],
        }
        self.depot_toml: str | None = "auto_merge = true\n"
        self.pull: dict[str, Any] = {
            "number": 5,
            "node_id": "PR_node",
            "merged": False,
            "head": {"sha": "h1"},
            "base": {"ref": "main"},
            "mergeable_state": "blocked",
        }
        self.check_runs: list[dict[str, Any]] = []
        self.update_response = httpx.Response(202, json={})
        self.update_heads: list[str] = []  # heads the PR shows after each update poll
        self.graphql_errors: list[dict[str, Any]] = []
        self.graphql_bodies: list[dict[str, Any]] = []
        self.merge_response = httpx.Response(200, json={"merged": True})
        self.merge_bodies: list[dict[str, Any]] = []
        self.update_bodies: list[dict[str, Any]] = []

        self.graphql_data: dict[str, Any] = {}
        self.diff_text = NEW_FILE_DIFF
        self.head_script: list[str] = []  # the head each next pull read shows
        self.review_issues: list[int] = []  # open issues labelled in-review
        self.open_pulls: list[dict[str, Any]] = []
        self.closed_pulls: list[dict[str, Any]] = []
        self.unlabelled: list[int] = []
        self.commented: list[int] = []
        self.stale_in_review: list[int] = []  # listed in-review, but no longer labelled

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/graphql" and b"enablePullRequestAutoMerge" in request.content:
            self.graphql_bodies.append(json.loads(request.content))
            return httpx.Response(200, json={"errors": self.graphql_errors})
        if path == f"/repos/{REPO}/pulls/5":
            if "diff" in request.headers.get("accept", ""):
                return httpx.Response(200, text=self.diff_text)
            if self.head_script:
                self.pull["head"] = {"sha": self.head_script.pop(0)}
            if self.update_heads and self.update_bodies:
                self.pull["head"] = {"sha": self.update_heads.pop(0)}
            return httpx.Response(200, json=self.pull)
        if path == f"/repos/{REPO}/pulls/5/update-branch":
            self.update_bodies.append(json.loads(request.content))
            return self.update_response
        if path == f"/repos/{REPO}/pulls/5/merge":
            self.merge_bodies.append(json.loads(request.content))
            return self.merge_response
        if path.startswith(f"/repos/{REPO}/commits/") and path.endswith("/check-runs"):
            return httpx.Response(200, json={"check_runs": self.check_runs})
        if path == f"/repos/{REPO}/issues" and request.url.params.get("page") == "1":
            return httpx.Response(
                200, json=[{"number": n, "labels": []} for n in self.review_issues]
            )
        if path == f"/repos/{REPO}/pulls":
            state = request.url.params.get("state")
            return httpx.Response(
                200, json=self.open_pulls if state == "open" else self.closed_pulls
            )
        if path.startswith(f"/repos/{REPO}/issues/") and path.count("/") == 5:  # noqa: PLR2004 - /repos/o/r/issues/n
            number = int(path.rsplit("/", 1)[1])
            held = number in self.review_issues and number not in self.stale_in_review
            return httpx.Response(
                200,
                json={
                    "number": number,
                    "labels": [{"name": "depot:in-review"}] if held else [],
                },
            )
        if path.startswith(f"/repos/{REPO}/issues/") and "/labels/" in path:
            self.unlabelled.append(int(path.split("/")[5]))
            return httpx.Response(200, json=[])
        if path.startswith(f"/repos/{REPO}/issues/") and path.endswith("/comments"):
            self.commented.append(int(path.split("/")[5]))
            return httpx.Response(201, json={})
        if path.endswith("/installation"):
            repo = path.removeprefix("/repos/").removesuffix("/installation")
            if repo in self.installed:
                return httpx.Response(200, json={"id": 7})
            return httpx.Response(404, json={"message": "Not Found"})
        if path == "/app/installations/7/access_tokens":
            body = json.loads(request.content)
            self.mint_bodies.append(body)
            return httpx.Response(
                201,
                json={
                    "token": f"ghs_{len(self.mint_bodies)}",
                    "expires_at": (self.clock() + timedelta(hours=1)).isoformat(),
                    "permissions": body.get("permissions", {"contents": "write"}),
                    "repositories": [{"name": n} for n in body["repositories"]],
                },
            )
        if path == "/graphql":
            return httpx.Response(200, json={"data": self.graphql_data})
        if path.endswith("/contents/depot.toml"):
            if self.depot_toml is None:
                return httpx.Response(404, json={"message": "Not Found"})
            return httpx.Response(200, text=self.depot_toml)
        if path.startswith(f"/repos/{REPO}/rules/branches/"):
            return httpx.Response(200, json=self.rules)
        if path.startswith(f"/repos/{REPO}/rulesets/"):
            return httpx.Response(200, json=self.ruleset)
        if path == f"/repos/{REPO}":
            return httpx.Response(200, json={"default_branch": "main"})
        return httpx.Response(500, json={"message": f"unscripted {path}"})


class Now:
    def __init__(self) -> None:
        self.value = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.value


@pytest.fixture
def now() -> Now:
    return Now()


@pytest.fixture
def github(now: Now) -> FakeGitHub:
    return FakeGitHub(now)


@pytest.fixture
def forge(github: FakeGitHub, now: Now, credentials: Credentials) -> GitHubForge:
    client = httpx.Client(
        base_url="https://api.github.com",
        transport=httpx.MockTransport(github.handle),
    )
    return GitHubForge(credentials, now, client, sleep=lambda _: None)


def sound_rule(**overrides: Any) -> dict[str, Any]:
    params = {
        "strict_required_status_checks_policy": True,
        "required_status_checks": [{"context": "ci", "integration_id": 15368}],
    }
    params.update(overrides)
    return {"type": "required_status_checks", "ruleset_id": 1, "parameters": params}


def test_sandbox_token_is_requested_for_one_repo_with_issues_and_contents_read(
    forge: GitHubForge, github: FakeGitHub
) -> None:
    """The mint request names the one repo and exactly issues:read, contents:read."""
    token = forge.sandbox_token(REPO)

    assert github.mint_bodies == [
        {
            "repositories": ["proving"],
            "permissions": {"issues": "read", "contents": "read"},
        }
    ]
    assert token.repositories == ("proving",)


def test_sandbox_tokens_are_never_reused(forge: GitHubForge) -> None:
    """Each run gets its own sandbox token."""
    assert forge.sandbox_token(REPO).value != forge.sandbox_token(REPO).value


def test_write_token_is_reused_while_more_than_ten_minutes_remain(
    forge: GitHubForge, now: Now
) -> None:
    """A cached write token with 11 minutes left is reused."""
    first = forge.write_token(REPO)
    now.value += timedelta(minutes=49)

    assert forge.write_token(REPO).value == first.value


def test_write_token_is_reminted_with_ten_minutes_or_less_left(
    forge: GitHubForge, now: Now
) -> None:
    """A cached write token with exactly 10 minutes left is replaced."""
    first = forge.write_token(REPO)
    now.value += timedelta(minutes=50)

    assert forge.write_token(REPO).value != first.value


def test_an_uninstalled_repo_raises_app_not_installed(
    forge: GitHubForge, github: FakeGitHub
) -> None:
    """A 404 on the installation lookup means the App is not on that repo."""
    github.installed.clear()

    with pytest.raises(AppNotInstalledError):
        forge.sandbox_token(REPO)


def test_depot_toml_text_and_its_absence(
    forge: GitHubForge, github: FakeGitHub
) -> None:
    """The file's text comes back; a 404 is None."""
    assert forge.read_depot_toml(REPO) == "auto_merge = true\n"

    github.depot_toml = None
    assert forge.read_depot_toml(REPO) is None


def test_remote_url_carries_the_token_of_its_scope(forge: GitHubForge) -> None:
    """A read URL carries a sandbox token, a write URL the host token."""
    read = forge.remote_url(REPO, Scope.READ)
    write = forge.remote_url(REPO, Scope.WRITE)

    assert read == f"https://x-access-token:ghs_1@github.com/{REPO}.git"
    assert write == f"https://x-access-token:ghs_2@github.com/{REPO}.git"


def test_a_sound_gate_has_no_problems(forge: GitHubForge, github: FakeGitHub) -> None:
    """Strict, pinned, active, no bypass: sound."""
    github.rules = [sound_rule()]

    assert forge.verify_gate_config(REPO).ok


@pytest.mark.parametrize(
    ("rules", "ruleset", "fragment"),
    [
        ([], {}, "no active required"),
        ([sound_rule(strict_required_status_checks_policy=False)], {}, "not strict"),
        (
            [sound_rule(required_status_checks=[{"context": "ci"}])],
            {},
            "pin its source",
        ),
        ([sound_rule(required_status_checks=[])], {}, "lists no checks"),
        (
            [
                sound_rule(
                    required_status_checks=[
                        {"context": "a", "integration_id": 15368},
                        {"context": "b", "integration_id": 15368},
                    ]
                )
            ],
            {},
            "one always-running",
        ),
        ([sound_rule()], {"enforcement": "evaluate"}, "not active"),
        (
            [sound_rule()],
            {"bypass_actors": [{"actor_type": "RepositoryRole", "actor_id": 5}]},
            "bypass",
        ),
    ],
    ids=[
        "no-rule",
        "not-strict",
        "unpinned",
        "no-checks",
        "two-checks",
        "inactive",
        "bypass",
    ],
)
def test_each_unsound_gate_config_is_named(
    forge: GitHubForge,
    github: FakeGitHub,
    rules: list[dict[str, Any]],
    ruleset: dict[str, Any],
    fragment: str,
) -> None:
    """Every way a Gate can be unsound is reported."""
    github.rules = rules
    github.ruleset.update(ruleset)

    report = forge.verify_gate_config(REPO)

    assert any(fragment in problem for problem in report.problems)


PR = PullRequestRef(repo=REPO, number=5)


def run(
    name: str = "ci",
    conclusion: str | None = "success",
    app: int = 15368,
) -> dict[str, Any]:
    status = "completed" if conclusion else "in_progress"
    return {
        "name": name,
        "status": status,
        "conclusion": conclusion,
        "app": {"id": app},
    }


@pytest.mark.parametrize(
    ("runs", "expected"),
    [
        ([run()], GateStatus.PASSING),
        ([run(conclusion="failure")], GateStatus.FAILING),
        ([run(conclusion="skipped")], GateStatus.FAILING),
        ([run(conclusion="neutral")], GateStatus.FAILING),
        ([run(conclusion=None)], GateStatus.PENDING),
        ([], GateStatus.PENDING),
        ([run(name="other")], GateStatus.PENDING),
        ([run(app=999)], GateStatus.PENDING),
    ],
    ids=[
        "green",
        "red",
        "skipped",
        "neutral",
        "running",
        "no-run",
        "wrong-name",
        "spoofed-app",
    ],
)
def test_gate_status_reads_the_required_check_on_the_exact_head(
    forge: GitHubForge,
    github: FakeGitHub,
    runs: list[dict[str, Any]],
    expected: GateStatus,
) -> None:
    """Only a completed success of the pinned app's check passes; skipped does not."""
    github.rules = [sound_rule()]
    github.check_runs = runs

    assert forge.gate_status(PR, "h1") == expected


def test_gate_status_is_behind_when_the_base_moved_even_with_green_checks(
    forge: GitHubForge, github: FakeGitHub
) -> None:
    """A strict-blocked stale PR is BEHIND, never PASSING."""
    github.rules = [sound_rule()]
    github.check_runs = [run()]
    github.pull["mergeable_state"] = "behind"

    assert forge.gate_status(PR, "h1") == GateStatus.BEHIND


def test_gate_status_is_behind_when_the_pr_conflicts_with_its_base(
    forge: GitHubForge, github: FakeGitHub
) -> None:
    """GitHub calls a conflicting PR `dirty`; it must reach update-branch, not pass."""
    github.rules = [sound_rule()]
    github.check_runs = [run()]
    github.pull["mergeable_state"] = "dirty"

    assert forge.gate_status(PR, "h1") == GateStatus.BEHIND


def test_gate_status_is_pending_while_github_works_out_mergeability(
    forge: GitHubForge, github: FakeGitHub
) -> None:
    """After a base change GitHub reports `unknown` for seconds; green checks must not pass."""
    github.rules = [sound_rule()]
    github.check_runs = [run()]
    github.pull["mergeable_state"] = "unknown"

    assert forge.gate_status(PR, "h1") == GateStatus.PENDING


def test_read_diff_names_the_head_the_diff_was_read_at(
    forge: GitHubForge, github: FakeGitHub
) -> None:
    """When the head moves between the two reads, the diff is read again."""
    github.head_script = ["h1", "h2", "h2", "h2"]  # moved after the first diff

    diff = forge.read_diff(PR)

    assert diff.head_sha == "h2"
    assert [f.path for f in diff.files] == ["a.txt"]


def test_read_diff_fails_closed_when_the_head_keeps_moving(
    forge: GitHubForge, github: FakeGitHub
) -> None:
    """A head that never settles is a HeadMovedError, never a mismatched pair."""
    github.head_script = [f"h{n}" for n in range(1, 20)]

    with pytest.raises(HeadMovedError):
        forge.read_diff(PR)


def pull_of(ticket: int, *, merged: bool) -> dict[str, Any]:
    return {
        "number": 100 + ticket,
        "html_url": f"https://github.com/{REPO}/pull/{100 + ticket}",
        "head": {"ref": f"depot/{ticket}-abcd1234"},
        "merged_at": "2026-12-03T12:00:00Z" if merged else None,
    }


def test_closed_unmerged_reviews_are_released_and_the_rest_left(
    forge: GitHubForge, github: FakeGitHub
) -> None:
    """Only a Ticket whose newest Depot PR closed unmerged and has no open PR is freed."""
    github.review_issues = [1, 2, 3]
    github.open_pulls = [pull_of(3, merged=False)]
    github.closed_pulls = [pull_of(1, merged=False), pull_of(2, merged=True)]

    released = forge.release_closed_reviews(REPO)

    assert released == [1]
    assert github.unlabelled == [1]
    assert github.commented == [1]


def test_a_ticket_the_issue_list_still_shows_in_review_is_not_released_twice(
    forge: GitHubForge, github: FakeGitHub
) -> None:
    """GitHub's lists trail a label change; the issue itself says whether it is in review."""
    github.review_issues = [1]
    github.stale_in_review = [1]
    github.closed_pulls = [pull_of(1, merged=False)]

    assert forge.release_closed_reviews(REPO) == []
    assert github.unlabelled == []
    assert github.commented == []


def test_gate_status_is_head_moved_for_another_sha_and_merged_once_merged(
    forge: GitHubForge, github: FakeGitHub
) -> None:
    """The status is about one commit: another SHA is HEAD_MOVED."""
    github.rules = [sound_rule()]
    github.check_runs = [run()]

    assert forge.gate_status(PR, "old") == GateStatus.HEAD_MOVED

    github.pull["merged"] = True
    assert forge.gate_status(PR, "h1") == GateStatus.MERGED


def test_gate_status_refuses_to_judge_a_repo_with_no_required_checks(
    forge: GitHubForge, github: FakeGitHub
) -> None:
    """With nothing required there is no Gate to be green against."""
    github.rules = []

    with pytest.raises(ForgeError):
        forge.gate_status(PR, "h1")


def test_arm_merge_sends_the_expected_head_oid(
    forge: GitHubForge, github: FakeGitHub
) -> None:
    """The mutation carries the classified SHA as `expectedHeadOid`."""
    forge.arm_merge(PR, "h1")

    (body,) = github.graphql_bodies
    assert "expectedHeadOid: $sha" in body["query"]
    assert body["variables"] == {"id": "PR_node", "sha": "h1"}
    assert github.merge_bodies == []


def test_arm_merge_refuses_a_head_that_is_not_the_one_given(
    forge: GitHubForge, github: FakeGitHub
) -> None:
    """A moved head fails the verb before anything is armed."""
    with pytest.raises(HeadMovedError):
        forge.arm_merge(PR, "old")

    assert github.graphql_bodies == []


def test_arm_merge_merges_that_sha_directly_when_nothing_blocks_the_pr(
    forge: GitHubForge, github: FakeGitHub
) -> None:
    """A PR in clean status cannot be armed; it is merged pinned to the SHA."""
    github.graphql_errors = [{"message": "Pull request is in clean status"}]

    forge.arm_merge(PR, "h1")

    assert github.merge_bodies == [{"sha": "h1", "merge_method": "squash"}]


def test_a_direct_merge_that_finds_the_head_moved_fails(
    forge: GitHubForge, github: FakeGitHub
) -> None:
    """GitHub's 409 on the pinned merge is a moved head."""
    github.graphql_errors = [{"message": "Pull request is in clean status"}]
    github.merge_response = httpx.Response(409, json={"message": "Head changed"})

    with pytest.raises(HeadMovedError):
        forge.arm_merge(PR, "h1")


def test_arm_merge_fails_on_any_other_refusal(
    forge: GitHubForge, github: FakeGitHub
) -> None:
    """An unexplained GraphQL error never reads as armed."""
    github.graphql_errors = [{"message": "Auto merge is not allowed"}]

    with pytest.raises(ForgeError):
        forge.arm_merge(PR, "h1")


def test_update_branch_waits_for_the_new_head_and_returns_it(
    forge: GitHubForge, github: FakeGitHub
) -> None:
    """The update is asynchronous: the verb polls until the head changes."""
    github.update_heads = ["h1", "h1", "h2"]

    assert forge.update_branch(PR) == "h2"
    assert github.update_bodies == [{"expected_head_sha": "h1"}]


def test_update_branch_reports_a_conflict_apart_from_a_moved_head(
    forge: GitHubForge, github: FakeGitHub
) -> None:
    """A 422 about merge conflicts is BranchConflictError; any other is a moved head."""
    github.update_response = httpx.Response(
        422, json={"message": "merge conflict between base and head"}
    )
    with pytest.raises(BranchConflictError):
        forge.update_branch(PR)

    github.update_response = httpx.Response(
        422, json={"message": "expected head sha didn't match"}
    )
    with pytest.raises(HeadMovedError):
        forge.update_branch(PR)


def label_nodes(*names: str) -> dict[str, Any]:
    return {"nodes": [{"name": n} for n in names]}


def issue(number: int, **overrides: Any) -> dict[str, Any]:
    node: dict[str, Any] = {
        "number": number,
        "title": f"Ticket {number}",
        "body": "Build it.",
        "createdAt": "2026-12-01T00:00:00Z",
        "labels": label_nodes("ready-for-agent"),
        "subIssues": {"totalCount": 0},
        "blockedBy": {"nodes": []},
        "blocking": {"nodes": []},
        "parent": None,
    }
    node.update(overrides)
    return node


def test_list_tickets_hides_depot_labels_behind_the_claimed_fact(
    forge: GitHubForge, github: FakeGitHub
) -> None:
    """A `depot:` label means claimed and never appears among the Ticket's labels."""
    github.graphql_data = {
        "repository": {
            "issues": {
                "nodes": [
                    issue(1, labels=label_nodes("ready-for-agent", "bug", "docs")),
                    issue(2, labels=label_nodes("ready-for-agent", "depot:running")),
                ]
            }
        }
    }

    tickets = {t.number: t for t in forge.list_tickets(REPO)}

    assert tickets[1].is_bug
    assert tickets[1].labels == ("ready-for-agent", "bug", "docs")
    assert not tickets[1].claimed
    assert tickets[2].claimed
    assert tickets[2].labels == ("ready-for-agent",)


def test_list_tickets_reads_blockers_by_completion(
    forge: GitHubForge, github: FakeGitHub
) -> None:
    """Only a blocker closed as completed counts as done; other closes do not."""
    blockers = {
        "nodes": [
            {"number": 5, "state": "CLOSED", "stateReason": "COMPLETED"},
            {"number": 6, "state": "CLOSED", "stateReason": "NOT_PLANNED"},
            {"number": 7, "state": "OPEN", "stateReason": None},
        ]
    }
    github.graphql_data = {
        "repository": {"issues": {"nodes": [issue(1, blockedBy=blockers)]}}
    }

    (ticket,) = forge.list_tickets(REPO)

    assert ticket.blockers_completed == (True, False, False)


def test_list_tickets_marks_unreadable_blockers_as_none(
    forge: GitHubForge, github: FakeGitHub
) -> None:
    """A Ticket whose blockers came back null is None, never an empty list."""
    github.graphql_data = {
        "repository": {"issues": {"nodes": [issue(1, blockedBy=None)]}}
    }

    (ticket,) = forge.list_tickets(REPO)

    assert ticket.blockers_completed is None


def test_list_tickets_reads_spec_markers_unblocks_and_parent_work(
    forge: GitHubForge, github: FakeGitHub
) -> None:
    """Sub-issues, the Problem Statement heading, open dependants and parent work."""
    parent = {
        "number": 9,
        "subIssues": {
            "nodes": [
                {
                    "number": 1,
                    "state": "OPEN",
                    "stateReason": None,
                    "labels": label_nodes("ready-for-agent"),
                },
                {
                    "number": 2,
                    "state": "CLOSED",
                    "stateReason": "COMPLETED",
                    "labels": label_nodes(),
                },
            ]
        },
    }
    dependants = {
        "nodes": [
            {"number": 3, "state": "OPEN", "labels": label_nodes("ready-for-agent")},
            {"number": 4, "state": "OPEN", "labels": label_nodes("needs-info")},
            {"number": 8, "state": "CLOSED", "labels": label_nodes("ready-for-agent")},
        ]
    }
    github.graphql_data = {
        "repository": {
            "issues": {
                "nodes": [
                    issue(1, parent=parent, blocking=dependants),
                    issue(2, subIssues={"totalCount": 2}),
                    issue(3, body="## Problem Statement\nwhy"),
                ]
            }
        }
    }

    tickets = {t.number: t for t in forge.list_tickets(REPO)}

    assert tickets[1].parent_has_work
    assert tickets[1].unblocks == 1
    assert tickets[2].has_sub_issues
    assert tickets[3].has_problem_statement
    assert not tickets[3].parent_has_work


def requested_nodes(query: str, page: int) -> int:
    """GitHub's node count for a query: each connection's `first` multiplies down the tree."""
    total, multipliers, pending = 0, [1], 1
    for token in re.findall(r"\w+(?:\(first: [^)]*\))?|[{}]", query):
        if token == "{":
            multipliers.append(multipliers[-1] * pending)
            pending = 1
        elif token == "}":
            multipliers.pop()
        elif matched := re.search(r"first: (\$?\w+)", token):
            pending = page if matched.group(1) == "$page" else int(matched.group(1))
            total += multipliers[-1] * pending
    return total


def test_the_tickets_query_stays_well_under_githubs_node_limit() -> None:
    """A repo of many ready Tickets must not trip MAX_NODE_LIMIT_EXCEEDED (500,000)."""
    assert requested_nodes(TICKETS_QUERY, PAGE) < NODE_LIMIT // 2


def test_count_running_reads_the_total(forge: GitHubForge, github: FakeGitHub) -> None:
    """The running count is the open issues Depot holds as running."""
    github.graphql_data = {"repository": {"issues": {"totalCount": 3}}}

    assert forge.count_running(REPO) == 3
