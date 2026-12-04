"""GitHubForge's decision marker and PR history, against a scripted GitHub.

The live behaviour is the contract suite's (`just contract`); these pin the rules the
adapter owns: the marker's encoding in the why-comment, that a re-stamp keeps it, and
how a PR's history is read from its labels, comments, events and commits.
"""

# ruff: noqa: F811 - the shared `forge` fixture is imported, then requested by name

import json
from typing import Any

import httpx
import pytest

from depot.forge.base import (
    DecidingPath,
    DecisionRecord,
    PullRequestRef,
    Tier,
    VerdictRecord,
)
from depot.forge.github import GitHubForge
from test_github_pause import PauseGitHub, pause_issue
from test_github_reverts import (  # noqa: F401 - `forge` is the shared fixture
    NOW,
    RECENT,
    REPO,
    SINCE,
    ScriptedGitHub,
    forge,
    pull,
)

PR = PullRequestRef(repo=REPO, number=5)
SHA = "a" * 40
VERDICT = VerdictRecord(
    ticket_match="full",
    scope_creep="none",
    test_integrity="clean",
    test_adequacy="adequate",
    risk_flags=("security",),
    complexity="low",
    blocker_findings=0,
    major_findings=1,
    minor_findings=2,
    escalate=False,
)
RECORD = DecisionRecord(
    tier=Tier.T1,
    path=DecidingPath.ASSESSOR,
    classified_sha=SHA,
    playbook_sha="0123456789ab",
    model="claude-x",
    image_tag="tag",
    verdict=VERDICT,
    attempts=1,
)


def why(body: str, comment_id: int = 1) -> dict[str, Any]:
    return {"id": comment_id, "body": f"<!-- depot -->\n<!-- depot:why -->\n{body}"}


class ExportGitHub(PauseGitHub):
    """Scripted GitHub that also edits comments and answers label calls."""

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "PATCH" and "/issues/comments/" in path:
            body = json.loads(request.content)["body"]
            for comments in self.comments.values():
                for comment in comments:
                    if str(comment["id"]) == path.rsplit("/", 1)[1]:
                        comment["body"] = body
            return httpx.Response(200, json={})
        if request.method == "DELETE":
            return httpx.Response(200, json={})
        return super().handle(request)


@pytest.fixture
def github() -> ExportGitHub:
    return ExportGitHub()


def test_a_recorded_decision_reads_back_and_a_second_replaces_it(
    forge: GitHubForge, github: ExportGitHub
) -> None:
    """The marker round-trips through the why-comment; recording again replaces it."""
    github.comments[5] = [why("**Tier: T1**")]

    forge.record_decision(PR, RECORD)
    forge.record_decision(PR, RECORD.model_copy(update={"attempts": 2}))

    found = forge.read_decision(PR)
    assert found is not None
    assert found.verdict == VERDICT
    assert found.attempts == 2
    assert github.comments[5][0]["body"].count("depot:decision") == 1


def test_the_marker_cannot_close_its_comment_early(
    forge: GitHubForge, github: ExportGitHub
) -> None:
    """A model name holding `-->` is escaped, so it stays inside the marker."""
    github.comments[5] = [why("text")]
    record = RECORD.model_copy(update={"model": "evil --> <b>x"})

    forge.record_decision(PR, record)

    body = github.comments[5][0]["body"]
    assert body.count("-->") == body.count("<!--")
    assert forge.read_decision(PR) == record


def test_a_pr_with_no_marker_or_a_broken_one_has_no_decision(
    forge: GitHubForge, github: ExportGitHub
) -> None:
    """Hand-edited or older comments read as no decision, never an error."""
    github.comments[5] = [why("**Tier: T1**")]
    assert forge.read_decision(PR) is None

    github.comments[5] = [why("x\n<!-- depot:decision {not json} -->")]
    assert forge.read_decision(PR) is None


def test_a_later_re_stamp_keeps_the_decision_marker(
    forge: GitHubForge, github: ExportGitHub
) -> None:
    """The lane and the Resolver call set_tier; the Bar's decision survives it."""
    github.comments[5] = [why("**Tier: T1**")]
    forge.record_decision(PR, RECORD)

    forge.set_tier(PR, Tier.T2, "A required check failed.")

    assert forge.read_decision(PR) == RECORD


def test_history_reads_identity_tier_decision_and_outcome(
    forge: GitHubForge, github: ExportGitHub
) -> None:
    """One merged T1 PR: ids from the branch, merger, decision, classified head."""
    github.pulls[5] = {
        **pull(5, branch="depot/7-abcd1234", labels=("depot:t1",)),
        "state": "closed",
        "merged_by": {"login": "jeffrichley-depot[bot]"},
    }
    github.comments[5] = [why("x")]
    forge.record_decision(PR, RECORD)

    [found] = forge.pull_history(REPO, SINCE)

    assert (found.number, found.ticket, found.run_id) == (5, 7, "abcd1234")
    assert found.merged_by == "jeffrichley-depot[bot]"
    assert (found.tier, found.tier_marked) == (Tier.T1, True)
    assert found.decision == RECORD
    assert found.classified_sha == SHA
    assert found.commits_after_escalation is None
    assert not found.closed_unmerged


def test_a_pr_with_only_the_older_classified_mark_still_gives_its_head(
    forge: GitHubForge, github: ExportGitHub
) -> None:
    """Before decisions were recorded the head was already in the why-comment."""
    github.pulls[5] = {**pull(5, labels=("depot:t1",)), "state": "closed"}
    github.pulls[5]["merged_by"] = None
    github.comments[5] = [why(f"x\n<!-- depot:classified sha={SHA} diff=d1 -->")]

    [found] = forge.pull_history(REPO, SINCE)

    assert found.decision is None
    assert found.classified_sha == SHA


def test_an_untiered_pr_counts_as_t2_but_says_it_was_never_marked(
    forge: GitHubForge, github: ExportGitHub
) -> None:
    """Depot fails closed on a PR with no Tier label; the export says that is what it did."""
    github.pulls[5] = {**pull(5, merged_at=None), "state": "open"}

    [found] = forge.pull_history(REPO, SINCE)

    assert (found.tier, found.tier_marked) == (Tier.T2, False)
    assert found.merged_at is None


def test_escalation_time_commits_after_it_and_over_escalation(
    forge: GitHubForge, github: ExportGitHub
) -> None:
    """A merged T2 PR with no commit after its last needs-jeff mark is over-escalated."""
    github.pulls[5] = {
        **pull(5, labels=("depot:t2", "depot:needs-jeff")),
        "state": "closed",
        "merged_by": {"login": "jeffrichley"},
    }
    github.events[5] = [
        {
            "event": "labeled",
            "label": {"name": "depot:needs-jeff"},
            "created_at": RECENT,
        }
    ]
    github.pr_commits[5] = [{"commit": {"committer": {"date": SINCE.isoformat()}}}]

    [found] = forge.pull_history(REPO, SINCE)

    assert found.escalated_at is not None
    assert found.commits_after_escalation == 0
    assert found.over_escalation


def test_strikes_read_the_revert_comment_the_label_time_and_a_linked_incident(
    forge: GitHubForge, github: ExportGitHub
) -> None:
    """A detected revert has its URL and mark time; an incident issue names its source."""
    github.pulls[5] = {
        **pull(5, labels=("depot:t1", "depot:reverted")),
        "state": "closed",
        "merged_by": None,
    }
    github.comments[5] = [
        {
            "id": 9,
            "body": "<!-- depot -->\n<!-- depot:reverted -->\n@o this PR was "
            "reverted: https://x/commit/rev1",
        }
    ]
    github.events[5] = [
        {
            "event": "labeled",
            "label": {"name": "depot:reverted"},
            "created_at": RECENT,
        }
    ]
    github.issues = [
        {
            "number": 90,
            "title": "Broke prod after #5",
            "body": "",
            "labels": [{"name": "depot:incident"}],
            "html_url": "https://x/issues/90",
            "created_at": RECENT,
        }
    ]

    [found] = forge.pull_history(REPO, SINCE)

    revert, incident = found.strikes
    assert (revert.kind, revert.source_url, revert.detected) == (
        "revert",
        "https://x/commit/rev1",
        True,
    )
    assert revert.struck_at is not None
    assert (incident.kind, incident.source_url) == ("incident", "https://x/issues/90")
    assert incident.detected is False


def test_a_pr_depot_did_not_open_or_not_touched_since_is_left_out(
    forge: GitHubForge, github: ExportGitHub
) -> None:
    """Only `depot/*` PRs updated at or after `since`."""
    github.pulls[5] = {**pull(5, branch="feature/x"), "state": "closed"}
    github.pulls[6] = {
        **pull(6, updated_at=(NOW.replace(year=2020)).isoformat()),
        "state": "closed",
    }

    assert forge.pull_history(REPO, SINCE) == []


def test_pause_events_carry_open_close_and_strikes(
    forge: GitHubForge, github: ExportGitHub
) -> None:
    """A closed Pause issue: when opened, when closed, and the PRs it names."""
    github.issues = [
        {
            **pause_issue(30, state="closed", body="<!-- depot:strike 5 -->"),
            "created_at": RECENT,
            "updated_at": RECENT,
            "closed_at": RECENT,
        }
    ]

    [event] = forge.pause_events(REPO, SINCE)

    assert event.strike_prs == (5,)
    assert event.closed_at is not None
    assert event.url == "https://x/issues/30"
