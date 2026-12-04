"""GitHubForge's revert finding, marking and counting, against a scripted GitHub.

The live behaviour is the contract suite's (`just contract`); these pin the rules the
adapter owns: both revert shapes, which PRs count as Depot's, that the label is the
cursor and the comment is written once, and how the counts are read from labels, linked
issues and commits.
"""

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from depot.config import Credentials
from depot.forge.base import PullRequestRef, Tier
from depot.forge.github import GitHubForge

REPO = "jeffrichley/proving"
NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
SINCE = NOW - timedelta(days=30)
RECENT = (NOW - timedelta(days=2)).isoformat()
OLD = (NOW - timedelta(days=60)).isoformat()


def pull(
    number: int,
    *,
    branch: str = "depot/1-abcd1234",
    labels: tuple[str, ...] = (),
    merged_at: str | None = RECENT,
    title: str = "feat: a thing",
    body: str = "",
    updated_at: str = RECENT,
) -> dict[str, Any]:
    return {
        "number": number,
        "title": title,
        "body": body,
        "head": {"ref": branch},
        "labels": [{"name": n} for n in labels],
        "merged_at": merged_at,
        "created_at": OLD,
        "updated_at": updated_at,
        "html_url": f"https://github.com/{REPO}/pull/{number}",
    }


class ScriptedGitHub:
    """GitHub as the revert code sees it: commits, PRs, issues, comments, events."""

    def __init__(self) -> None:
        self.commits: list[dict[str, Any]] = []
        self.pulls: dict[int, dict[str, Any]] = {}
        self.pulls_of_commit: dict[str, list[dict[str, Any]]] = {}
        self.issues: list[dict[str, Any]] = []
        self.comments: dict[int, list[dict[str, Any]]] = {}
        self.events: dict[int, list[dict[str, Any]]] = {}
        self.pr_commits: dict[int, list[dict[str, Any]]] = {}
        self.posts: list[tuple[str, dict[str, Any]]] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        path, method = request.url.path, request.method
        page = int(request.url.params.get("page", "1"))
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
        if method == "POST":
            self.posts.append((path, json.loads(request.content)))
            return httpx.Response(201, json={"html_url": f"https://x{path}/new"})
        return httpx.Response(200, json=self._get(path, request.url.params, page))

    def _get(self, path: str, params: Any, page: int) -> Any:  # noqa: ANN401, C901, PLR0911 - a router
        if page > 1:
            return []
        prefix = f"/repos/{REPO}"
        if path == prefix:
            return {"default_branch": "main"}
        if path == f"{prefix}/commits":
            return self.commits
        if path.startswith(f"{prefix}/commits/") and path.endswith("/pulls"):
            return self.pulls_of_commit.get(path.split("/")[-2], [])
        if path == f"{prefix}/pulls":
            return sorted(
                self.pulls.values(), key=lambda p: p["updated_at"], reverse=True
            )
        if path == f"{prefix}/issues":
            return self.issues
        if path.endswith("/comments"):
            return self.comments.get(int(path.split("/")[-2]), [])
        if path.endswith("/events"):
            return self.events.get(int(path.split("/")[-2]), [])
        if path.endswith("/commits"):
            return self.pr_commits.get(int(path.split("/")[-2]), [])
        return self.pulls[int(path.rsplit("/", 1)[1])]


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


def revert_commit(sha: str, message: str) -> dict[str, Any]:
    return {"commit": {"message": message}, "html_url": f"https://x/commit/{sha}"}


def test_a_git_revert_commit_finds_the_depot_pr_it_undoes(
    forge: GitHubForge, github: ScriptedGitHub
) -> None:
    """`This reverts commit <sha>` maps the sha to its Depot PR."""
    github.commits = [
        revert_commit("rev1", "Revert x\n\nThis reverts commit abc1234def.")
    ]
    github.pulls_of_commit["abc1234def"] = [pull(5)]

    [found] = forge.find_reverts(REPO, SINCE)

    assert found.original == PullRequestRef(repo=REPO, number=5)
    assert found.revert_url == "https://x/commit/rev1"
    assert not found.marked


def test_a_revert_button_pr_finds_the_depot_pr_it_undoes(
    forge: GitHubForge, github: ScriptedGitHub
) -> None:
    """A merged `Revert "<title>"` PR saying `Reverts owner/repo#N` names its original."""
    github.pulls[5] = pull(5)
    github.pulls[9] = pull(
        9, branch="revert-5", title='Revert "feat: a thing"', body=f"Reverts {REPO}#5"
    )

    [found] = forge.find_reverts(REPO, SINCE)

    assert found.original.number == 5
    assert found.revert_url.endswith("/pull/9")


def test_a_pr_depot_did_not_open_is_not_a_revert_of_depot(
    forge: GitHubForge, github: ScriptedGitHub
) -> None:
    """Head branches outside `depot/*` are ignored, by either revert shape."""
    github.commits = [revert_commit("rev1", "This reverts commit abc1234def.")]
    github.pulls_of_commit["abc1234def"] = [pull(5, branch="feature/x")]
    github.pulls[6] = pull(6, branch="feature/y")
    github.pulls[9] = pull(9, title='Revert "y"', body=f"Reverts {REPO}#6")

    assert forge.find_reverts(REPO, SINCE) == []


def test_a_revert_pr_older_than_the_window_is_not_found(
    forge: GitHubForge, github: ScriptedGitHub
) -> None:
    """Only reverts merged since the window start count."""
    github.pulls[5] = pull(5)
    github.pulls[9] = pull(
        9,
        title='Revert "x"',
        body=f"Reverts {REPO}#5",
        merged_at=OLD,
        updated_at=RECENT,
    )

    assert forge.find_reverts(REPO, SINCE) == []


def test_both_shapes_of_one_revert_are_one_detection(
    forge: GitHubForge, github: ScriptedGitHub
) -> None:
    """A Revert-button PR also leaves a revert commit: the original is found once."""
    github.commits = [revert_commit("rev1", "This reverts commit abc1234def.")]
    github.pulls_of_commit["abc1234def"] = [pull(5)]
    github.pulls[5] = pull(5)
    github.pulls[9] = pull(9, title='Revert "x"', body=f"Reverts {REPO}#5")

    assert len(forge.find_reverts(REPO, SINCE)) == 1


def test_a_pr_with_the_revert_label_is_reported_marked(
    forge: GitHubForge, github: ScriptedGitHub
) -> None:
    """The label is the cursor: a labelled original reads as marked."""
    github.commits = [revert_commit("rev1", "This reverts commit abc1234def.")]
    github.pulls_of_commit["abc1234def"] = [pull(5, labels=("depot:reverted",))]

    assert forge.find_reverts(REPO, SINCE)[0].marked


def test_marking_comments_and_labels_the_original(
    forge: GitHubForge, github: ScriptedGitHub
) -> None:
    """One comment linking the revert and mentioning the owner, then the label."""
    forge.mark_reverted(PullRequestRef(repo=REPO, number=5), "https://x/commit/rev1")

    [(comment_path, comment), (label_path, label)] = github.posts
    assert comment_path.endswith("/issues/5/comments")
    assert "https://x/commit/rev1" in comment["body"]
    assert "@jeffrichley" in comment["body"]
    assert label_path.endswith("/issues/5/labels")
    assert label["labels"] == ["depot:reverted"]


def test_marking_again_does_not_comment_again(
    forge: GitHubForge, github: ScriptedGitHub
) -> None:
    """A revert comment already on the PR is never repeated."""
    github.comments[5] = [{"body": "<!-- depot -->\n<!-- depot:reverted -->\nreverted"}]

    forge.mark_reverted(PullRequestRef(repo=REPO, number=5), "https://x/commit/rev1")

    assert [path for path, _ in github.posts] == [f"/repos/{REPO}/issues/5/labels"]


def test_counts_read_tiers_marks_resolved_and_incident_links(
    forge: GitHubForge, github: ScriptedGitHub
) -> None:
    """Merged PRs in the window count per Tier; hand labels and linked issues count."""
    github.pulls = {
        1: pull(1, labels=("depot:t0",)),
        2: pull(2, labels=("depot:t1", "depot:reverted", "depot:resolved")),
        3: pull(3, labels=("depot:t1",)),  # incident via a linking issue
        4: pull(4, labels=("depot:t1", "depot:incident")),
        5: pull(5, branch="feature/x", labels=("depot:t1",)),  # not Depot's
        6: pull(6, labels=("depot:t1",), merged_at=OLD, updated_at=RECENT),
        7: pull(7, labels=("depot:t1",), merged_at=None),  # closed unmerged
    }
    github.comments = {
        2: [{"body": "<!-- depot -->\n<!-- depot:resolve run=a -->\nx"}] * 2
    }
    github.issues = [
        {"title": "Outage", "body": f"Caused by #3 and other/repo#4 and {REPO}#6"},
        {"title": "A PR", "body": "#1", "pull_request": {}},
    ]

    counts = forge.revert_counts(REPO, SINCE)

    t1 = counts.by_tier[Tier.T1]
    assert (t1.merged, t1.reverts, t1.incidents) == (3, 1, 2)
    assert (t1.resolved_merged, t1.resolved_struck) == (1, 1)
    assert (
        t1.conflicts == 2
    )  # two Resolver runs on PR 2, none counted on the clean ones
    assert (t1.clean_merged, t1.clean_struck) == (2, 2)
    assert counts.by_tier[Tier.T0].merged == 1
    assert counts.window_days == 30


def escalated(at: datetime) -> list[dict[str, Any]]:
    return [
        {
            "event": "labeled",
            "label": {"name": "depot:needs-jeff"},
            "created_at": at.isoformat(),
        }
    ]


def commit_at(at: datetime) -> dict[str, Any]:
    return {"commit": {"committer": {"date": at.isoformat()}}}


def test_a_t2_pr_merged_with_no_commits_after_its_escalation_is_over_escalation(
    forge: GitHubForge, github: ScriptedGitHub
) -> None:
    """Jeff merged it untouched: over-escalation. A fix pushed after escalation is not."""
    escalated_at = NOW - timedelta(days=5)
    github.pulls = {
        1: pull(1, labels=("depot:t2",)),
        2: pull(2, labels=("depot:t2",)),
        3: pull(
            3
        ),  # no Tier label fails closed as T2; escalation unknown: since opened
    }
    github.events = {1: escalated(escalated_at), 2: escalated(escalated_at)}
    github.pr_commits = {
        1: [commit_at(escalated_at - timedelta(hours=1))],
        2: [commit_at(escalated_at + timedelta(hours=1))],
        3: [commit_at(NOW - timedelta(days=1))],
    }

    t2 = forge.revert_counts(REPO, SINCE).by_tier[Tier.T2]

    assert (t2.merged, t2.over_escalation) == (3, 1)
