"""GitHub's side of `depot export` (ticket #48): the decision marker and per-PR history.

Kept beside `github.py`, as `github_reverts.py` is, so the adapter's one class only
delegates. The encoding is here:

- the decision marker, `<!-- depot:decision {json} -->`, trailing the why-comment. One
  line of JSON holding a `DecisionRecord`; `>` is escaped (as a JSON unicode escape), so the text can
  never close the comment early. A marker that does not parse reads as no marker.
- the history of a PR, read from its labels, comments, events and commits.
"""

import re
from collections.abc import Iterator
from datetime import datetime
from itertools import islice
from typing import Any

from pydantic import ValidationError

from depot.forge.base import (
    DecisionRecord,
    PullHistory,
    Strike,
    Tier,
)
from depot.forge.github_http import Call, paged
from depot.forge.github_reverts import (
    DEPOT_BRANCH_PREFIX,
    LABEL_INCIDENT,
    LABEL_NEEDS_JEFF,
    LABEL_RESOLVED,
    LABEL_REVERTED,
    RESOLVE_MARK,
    REVERT_MARK,
    GitHubReverts,
    labels_of,
    marked_tier,
)
from depot.runner.hostgit import IDENTITY

WHY_MARK = "<!-- depot:why -->"
# The head and diff hash a Tier holds for (Merge lane); older than the decision marker.
CLASSIFIED = re.compile(r"<!-- depot:classified sha=(\S+) diff=(\S+) -->")
DECISION = re.compile(r"<!-- depot:decision (\{[^\n]*\}) -->")
_BRANCH = re.compile(rf"{DEPOT_BRANCH_PREFIX}(\d+)-(.+)")
DEPOT_EMAIL = IDENTITY["user.email"]
_REVERT_URL = re.compile(r"was reverted: (\S+)")


def encode_decision(record: DecisionRecord) -> str:
    """The marker line for `record`."""
    text = record.model_dump_json().replace(">", "\\u003e")
    return f"<!-- depot:decision {text} -->"


def decode_decision(body: str) -> DecisionRecord | None:
    """The record in a why-comment's marker, or None if it has none or it is not valid."""
    found = DECISION.search(body)
    if found is None:
        return None
    try:
        return DecisionRecord.model_validate_json(found.group(1))
    except ValidationError:
        return None


def _when(text: str) -> datetime:
    return datetime.fromisoformat(text)


def _labeled_at(events: list[dict[str, Any]], label: str) -> datetime | None:
    """When `label` was last put on, from the issue events."""
    stamps = [
        _when(e["created_at"])
        for e in events
        if e.get("event") == "labeled" and e.get("label", {}).get("name") == label
    ]
    return max(stamps) if stamps else None


class GitHubExport:
    """Reads the history of a repo's Depot PRs."""

    def __init__(self, call: Call, reverts: GitHubReverts) -> None:
        """Use `call` for every request and `reverts` for the Incident links."""
        self._call = call
        self._reverts = reverts

    def pull_history(
        self, repo: str, since: datetime, limit: int | None = None
    ) -> list[PullHistory]:
        """Depot PRs updated since `since` (the newest `limit` of them), by number."""
        issues = self._reverts.incident_issues(repo)
        depot = (
            pull
            for pull in self._pulls(repo, since)
            if pull["head"]["ref"].startswith(DEPOT_BRANCH_PREFIX)
        )
        found = [
            self._history(repo, pull, issues.get(pull["number"]))
            for pull in islice(depot, limit)
        ]
        return sorted(found, key=lambda h: h.number)

    def _pulls(self, repo: str, since: datetime) -> Iterator[dict[str, Any]]:
        """Every PR, open or closed, most recently updated first, back to `since`."""
        for pull in paged(
            self._call,
            repo,
            "/pulls?state=all&sort=updated&direction=desc",
            f"list the pull requests of {repo}",
        ):
            if _when(pull["updated_at"]) < since:
                return
            yield pull

    def _history(
        self, repo: str, pull: dict[str, Any], incident_issue: dict[str, Any] | None
    ) -> PullHistory:
        number = pull["number"]
        about = f"{repo}#{number}"
        labels = labels_of(pull)
        comments = list(
            paged(
                self._call,
                repo,
                f"/issues/{number}/comments",
                f"read the comments on {about}",
            )
        )
        events = list(
            paged(
                self._call,
                repo,
                f"/issues/{number}/events",
                f"read the events of {about}",
            )
        )
        why = next((c["body"] for c in comments if WHY_MARK in c["body"]), "")
        decision = decode_decision(why)
        legacy = CLASSIFIED.search(why)
        tier = marked_tier(labels)
        escalated_at = _labeled_at(events, LABEL_NEEDS_JEFF)
        merged_at = pull.get("merged_at")
        commits_after = (
            self._commits_after(repo, pull, escalated_at)
            if tier is Tier.T2 or escalated_at is not None
            else None
        )
        stamped = next((c for c in comments if WHY_MARK in c["body"]), None)
        verdict_at = _when(stamped["created_at"]) if stamped else None
        human_commits = (
            self._human_commits_after(repo, pull, verdict_at)
            if merged_at and verdict_at and decision and decision.verdict_tier
            else None
        )
        branch = pull["head"]["ref"]
        named = _BRANCH.fullmatch(branch)
        return PullHistory(
            repo=repo,
            number=number,
            ticket=int(named.group(1)) if named else None,
            branch=branch,
            run_id=named.group(2) if named else None,
            created_at=_when(pull["created_at"]),
            updated_at=_when(pull["updated_at"]),
            merged_at=_when(merged_at) if merged_at else None,
            merged_by=self._merged_by(repo, number) if merged_at else None,
            closed_unmerged=pull["state"] == "closed" and not merged_at,
            tier=tier,
            tier_marked=tier is not None,
            decision=decision,
            classified_sha=(
                decision.classified_sha
                if decision
                else (legacy.group(1) if legacy else None)
            ),
            strikes=self._strikes(labels, comments, events, incident_issue),
            escalated_at=escalated_at,
            commits_after_escalation=commits_after,
            over_escalation=bool(merged_at and tier is Tier.T2 and commits_after == 0),
            resolver_runs=sum(1 for c in comments if RESOLVE_MARK in c["body"]),
            resolved=LABEL_RESOLVED in labels,
            human_commits_after_verdict=human_commits,
        )

    def _human_commits_after(
        self, repo: str, pull: dict[str, Any], after: datetime
    ) -> int:
        """Commits on the PR after `after` that Depot did not make.

        Depot's are the Resolver's (the host clone's identity) and any bot's.
        """
        number = pull["number"]
        commits = paged(
            self._call,
            repo,
            f"/pulls/{number}/commits",
            f"read the commits of {repo}#{number}",
        )
        return sum(
            1
            for c in commits
            if _when(c["commit"]["committer"]["date"]) > after
            and c["commit"].get("author", {}).get("email") != DEPOT_EMAIL
            and not str((c.get("author") or {}).get("login", "")).endswith("[bot]")
        )

    def _merged_by(self, repo: str, number: int) -> str | None:
        """The login that merged the PR; the list endpoint leaves it out."""
        full = self._call(
            "GET", repo, f"/pulls/{number}", f"read {repo}#{number}"
        ).json()
        merger = full.get("merged_by")
        return str(merger["login"]) if merger else None

    def _commits_after(
        self, repo: str, pull: dict[str, Any], escalated_at: datetime | None
    ) -> int:
        """Commits on the PR after its last Escalation, or after it opened if none."""
        number = pull["number"]
        since = escalated_at or _when(pull["created_at"])
        commits = paged(
            self._call,
            repo,
            f"/pulls/{number}/commits",
            f"read the commits of {repo}#{number}",
        )
        return sum(
            1 for c in commits if _when(c["commit"]["committer"]["date"]) > since
        )

    @staticmethod
    def _strikes(
        labels: set[str],
        comments: list[dict[str, Any]],
        events: list[dict[str, Any]],
        incident_issue: dict[str, Any] | None,
    ) -> tuple[Strike, ...]:
        strikes: list[Strike] = []
        if LABEL_REVERTED in labels:
            note = next((c["body"] for c in comments if REVERT_MARK in c["body"]), None)
            link = _REVERT_URL.search(note) if note else None
            strikes.append(
                Strike(
                    kind="revert",
                    source_url=link.group(1) if link else None,
                    struck_at=_labeled_at(events, LABEL_REVERTED),
                    detected=note is not None,
                )
            )
        if LABEL_INCIDENT in labels or incident_issue is not None:
            strikes.append(
                Strike(
                    kind="incident",
                    source_url=(
                        str(incident_issue["html_url"]) if incident_issue else None
                    ),
                    struck_at=(
                        _when(incident_issue["created_at"])
                        if incident_issue
                        else _labeled_at(events, LABEL_INCIDENT)
                    ),
                    detected=False,
                )
            )
        return tuple(strikes)
