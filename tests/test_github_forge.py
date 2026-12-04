"""GitHubForge's token and Gate rules, against a scripted GitHub (httpx.MockTransport).

The live behaviour is the contract suite's (`just contract`); these pin the rules the
adapter itself owns: what a minted token is cut to, when one is reused, and what makes
a Gate config unsound.
"""

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from depot.config import Credentials
from depot.forge.base import AppNotInstalledError, Scope
from depot.forge.github import GitHubForge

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
        self.graphql_data: dict[str, Any] = {}

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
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
    return GitHubForge(credentials, now, client)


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
        ([sound_rule()], {"enforcement": "evaluate"}, "not active"),
        (
            [sound_rule()],
            {"bypass_actors": [{"actor_type": "RepositoryRole", "actor_id": 5}]},
            "bypass",
        ),
    ],
    ids=["no-rule", "not-strict", "unpinned", "no-checks", "inactive", "bypass"],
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


def test_count_running_reads_the_total(forge: GitHubForge, github: FakeGitHub) -> None:
    """The running count is the open issues Depot holds as running."""
    github.graphql_data = {"repository": {"issues": {"totalCount": 3}}}

    assert forge.count_running(REPO) == 3
