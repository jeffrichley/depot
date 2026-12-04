"""GitHubForge's Resolver verbs against a scripted GitHub.

The live behaviour is the contract suite's (`just contract`); these pin what the adapter
owns: how resolver comments are counted, that each run writes one, the label the Revert
counter reads, and which merged PRs are named as the conflict's likely causes.
"""

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from depot.config import Credentials
from depot.forge.base import PullRequestRef, Sibling
from depot.forge.github import GitHubForge

REPO = "jeffrichley/proving"
NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
OPENED = NOW - timedelta(days=3)
PR = PullRequestRef(repo=REPO, number=5)


def closed(number: int, title: str, merged_at: datetime | None) -> dict[str, Any]:
    return {
        "number": number,
        "title": title,
        "merged_at": merged_at.isoformat() if merged_at else None,
        "updated_at": (merged_at or NOW).isoformat(),
    }


class ScriptedGitHub:
    """GitHub as the Resolver verbs see it: one PR, its comments, closed PRs."""

    def __init__(self) -> None:
        self.comments: list[dict[str, Any]] = []
        self.closed: list[dict[str, Any]] = []
        self.posts: list[tuple[str, dict[str, Any]]] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/installation"):
            return httpx.Response(200, json={"id": 7})
        if path == "/app/installations/7/access_tokens":
            return httpx.Response(
                201,
                json={
                    "token": "ghs_1",
                    "expires_at": (NOW + timedelta(hours=1)).isoformat(),
                    "permissions": {},
                    "repositories": [{"name": "proving"}],
                },
            )
        if request.method == "POST":
            self.posts.append((path, json.loads(request.content)))
            return httpx.Response(201, json={})
        if int(request.url.params.get("page", "1")) > 1:
            return httpx.Response(200, json=[])
        if path.endswith("/comments"):
            return httpx.Response(200, json=self.comments)
        if path == f"/repos/{REPO}/pulls":
            return httpx.Response(200, json=self.closed)
        return httpx.Response(
            200,
            json={
                "number": 5,
                "created_at": OPENED.isoformat(),
                "base": {"ref": "main"},
            },
        )


@pytest.fixture
def github() -> ScriptedGitHub:
    return ScriptedGitHub()


@pytest.fixture
def forge(github: ScriptedGitHub) -> GitHubForge:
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


def test_a_recorded_resolve_is_counted_from_its_comment(
    forge: GitHubForge, github: ScriptedGitHub
) -> None:
    """The count is read from resolver comments, never from Depot's memory."""
    forge.record_resolve(PR, "ab12cd34")
    [(path, body)] = github.posts
    github.comments = [
        {"body": body["body"]},
        {"body": "a person's comment"},
        {"body": "<!-- depot -->\n<!-- depot:why -->\nwhy"},
        {"body": "<!-- depot -->\n<!-- depot:resolve run=ef56ab78 -->\nagain"},
    ]

    assert path == f"/repos/{REPO}/issues/5/comments"
    assert "ab12cd34" in body["body"]
    assert forge.resolve_count(PR) == 2


def test_a_resolved_pr_carries_the_label_the_revert_counter_reads(
    forge: GitHubForge, github: ScriptedGitHub
) -> None:
    """`depot:resolved` is what splits resolved PRs from clean ones in the counts."""
    forge.mark_resolved(PR)

    assert github.posts == [
        (f"/repos/{REPO}/issues/5/labels", {"labels": ["depot:resolved"]})
    ]


def test_siblings_are_the_prs_merged_since_this_one_opened_newest_first(
    forge: GitHubForge, github: ScriptedGitHub
) -> None:
    """Merged after it opened counts; merged before, closed unmerged, or itself does not."""
    github.closed = [
        closed(8, "Newest", NOW - timedelta(hours=1)),
        closed(7, "Older", NOW - timedelta(days=1)),
        closed(6, "Before it opened", OPENED - timedelta(days=1)),
        closed(9, "Closed unmerged", None),
        closed(5, "Itself", NOW - timedelta(hours=2)),
    ]

    assert forge.conflicting_siblings(PR) == [
        Sibling(number=8, title="Newest"),
        Sibling(number=7, title="Older"),
    ]
