"""GitHubForge's Pause issue and disarm, against a scripted GitHub.

The live behaviour is the contract suite's (`just contract`); these pin the rules the
adapter owns: which PRs are strikes, that a strike is recorded once whether the issue
is open or closed, one open Pause issue per repo, and what a disarm sends.
"""

# ruff: noqa: F811 - the shared `forge` fixture is imported, then requested by name

import json
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from depot.config import Credentials
from depot.forge.base import PullRequestRef
from depot.forge.github import GitHubForge
from test_github_reverts import (  # noqa: F401 - `forge` is the shared fixture
    NOW,
    REPO,
    SINCE,
    ScriptedGitHub,
    forge,
    pull,
)

PR = PullRequestRef(repo=REPO, number=5)


def pause_issue(number: int, *, state: str = "open", body: str = "") -> dict[str, Any]:
    return {
        "number": number,
        "state": state,
        "body": body,
        "title": "Depot paused: auto-merge off",
        "labels": [{"name": "depot:paused"}],
        "html_url": f"https://x/issues/{number}",
    }


class PauseGitHub(ScriptedGitHub):
    """Scripted GitHub that filters issues by the `state` and `labels` asked for."""

    def _get(self, path: str, params: Any, page: int) -> Any:  # noqa: ANN401 - a router
        if path == f"/repos/{REPO}/issues":
            wanted = params.get("labels")
            state = params.get("state", "open")
            return [
                i
                for i in self.issues
                if state in ("all", i.get("state", "open"))
                and wanted in [label["name"] for label in i.get("labels", [])]
            ]
        return super()._get(path, params, page)


class LaggingGitHub(PauseGitHub):
    """GitHub whose label list has not yet caught up with the Pause issue just opened."""

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == f"/repos/{REPO}/issues":
            self.posts.append((request.url.path, json.loads(request.content)))
            return httpx.Response(
                201, json={"number": 9, "html_url": "https://x/issues/9"}
            )
        return super().handle(request)

    def _get(self, path: str, params: Any, page: int) -> Any:  # noqa: ANN401 - a router
        if path == f"/repos/{REPO}/issues/9":
            return pause_issue(9)
        return super()._get(path, params, page)


def forge_on(github: ScriptedGitHub) -> GitHubForge:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    client = httpx.Client(
        base_url="https://api.github.com",
        transport=httpx.MockTransport(github.handle),
    )
    return GitHubForge(
        Credentials(app_id="1", private_key=pem),
        lambda: NOW,
        client,
        sleep=lambda _: None,
    )


def test_a_strike_right_after_the_pause_opens_joins_it_while_the_list_lags() -> None:
    """A second strike before GitHub lists the new issue comments on it, not a new one."""
    github = LaggingGitHub()
    lagging = forge_on(github)

    first = lagging.record_strike(REPO, PR, "reverted")
    second = lagging.record_strike(
        REPO, PullRequestRef(repo=REPO, number=6), "reverted"
    )

    assert first == second == "https://x/issues/9"
    assert [path for path, _ in github.posts] == [
        f"/repos/{REPO}/issues",
        f"/repos/{REPO}/issues/9/comments",
    ]
    assert lagging.pause_issue(REPO) == "https://x/issues/9"


@pytest.fixture
def github() -> PauseGitHub:
    return PauseGitHub()


def test_a_reverted_t1_pr_is_a_strike_but_a_t2_pr_is_not(
    github: PauseGitHub, forge: GitHubForge
) -> None:
    """Only T0/T1 Depot PRs with a Revert mark or Incident are strikes."""
    github.pulls = {
        5: pull(5, labels=("depot:t1", "depot:reverted")),
        6: pull(6, labels=("depot:t2", "depot:reverted")),
        7: pull(7, labels=("depot:t0", "depot:incident")),
        8: pull(8, labels=("depot:t1",)),
    }

    found = forge.unrecorded_strikes(REPO, SINCE)

    assert sorted(pr.number for pr in found) == [5, 7]


def test_a_strike_named_on_a_closed_pause_issue_is_recorded(
    github: PauseGitHub, forge: GitHubForge
) -> None:
    """A strike the Pause issue names, open or closed, is not unrecorded again."""
    github.pulls = {5: pull(5, labels=("depot:t1", "depot:reverted"))}
    github.issues = [pause_issue(3, state="closed", body="<!-- depot:strike 5 -->")]

    assert forge.unrecorded_strikes(REPO, SINCE) == []


def test_a_strike_named_in_a_comment_is_recorded(
    github: PauseGitHub, forge: GitHubForge
) -> None:
    """Further strikes are named in comments on the issue."""
    github.pulls = {5: pull(5, labels=("depot:t1", "depot:reverted"))}
    github.issues = [pause_issue(3)]
    github.comments[3] = [{"body": "<!-- depot:strike 5 -->"}]

    assert forge.unrecorded_strikes(REPO, SINCE) == []


def test_the_first_strike_opens_one_issue_for_jeff(
    github: PauseGitHub, forge: GitHubForge
) -> None:
    """With no open Pause issue, a strike opens `Depot paused: auto-merge off`."""
    url = forge.record_strike(REPO, PR, "reverted")

    [(path, body)] = github.posts
    assert path == f"/repos/{REPO}/issues"
    assert body["title"] == "Depot paused: auto-merge off"
    assert set(body["labels"]) == {"depot:paused", "depot:needs-jeff"}
    assert "#5" in body["body"]
    assert url.startswith("https://x")


def test_a_strike_while_paused_comments_on_the_open_issue(
    github: PauseGitHub, forge: GitHubForge
) -> None:
    """The open issue gets a comment, and recording the same PR again adds none."""
    github.issues = [pause_issue(3)]

    url = forge.record_strike(REPO, PR, "reverted")
    github.comments[3] = [{"body": github.posts[0][1]["body"]}]
    forge.record_strike(REPO, PR, "reverted")

    assert url == "https://x/issues/3"
    assert [path for path, _ in github.posts] == [f"/repos/{REPO}/issues/3/comments"]


def test_the_open_pause_issue_is_the_repos_pause(
    github: PauseGitHub, forge: GitHubForge
) -> None:
    """Paused while an open Pause issue exists; a closed one is not a Pause."""
    github.issues = [pause_issue(3, state="closed")]
    assert forge.pause_issue(REPO) is None

    github.issues = [pause_issue(4)]
    assert forge.pause_issue(REPO) == "https://x/issues/4"


def test_disarm_disables_auto_merge_on_the_pr(
    github: PauseGitHub, forge: GitHubForge
) -> None:
    """The disarm is a disablePullRequestAutoMerge mutation on the PR's node."""
    github.pulls = {5: {**pull(5), "node_id": "PR_5"}}

    forge.disarm_merge(PR)

    [(path, body)] = [p for p in github.posts if p[0] == "/graphql"]
    assert "disablePullRequestAutoMerge" in body["query"]
    assert body["variables"] == {"id": "PR_5"}
    assert path == "/graphql"
