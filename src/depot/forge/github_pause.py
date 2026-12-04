"""GitHub's side of the Pause tripwire (ticket #38): the Pause issue and its strikes.

A repo is Paused while it has an open issue labelled `depot:paused`. Every strike is
recorded as a hidden marker (`<!-- depot:strike N -->`) in that issue's body or in a
comment on it, so a strike is recorded once, and closing the issue clears the Pause
without the same strikes reopening it: a closed Pause issue still names them.
"""

import re
from datetime import datetime
from typing import Any

from depot.forge.base import PullRequestRef
from depot.forge.github_reverts import (
    COMMENT_MARK,
    LABEL_NEEDS_JEFF,
    PAGE,
    Call,
    GitHubReverts,
)

LABEL_PAUSED = "depot:paused"
PAUSE_TITLE = "Depot paused: auto-merge off"

_STRIKE = re.compile(r"<!-- depot:strike (\d+) -->")


def _marker(pr: PullRequestRef) -> str:
    return f"<!-- depot:strike {pr.number} -->"


class GitHubPause:
    """Opens, finds and adds to a repo's Pause issue."""

    def __init__(self, call: Call, reverts: GitHubReverts) -> None:
        """Use `call` for every request and `reverts` to find struck PRs."""
        self._call = call
        self._reverts = reverts

    def _issues(self, repo: str, state: str) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        page = 1
        while True:
            batch: list[dict[str, Any]] = self._call(
                "GET",
                repo,
                f"/issues?labels={LABEL_PAUSED.replace(':', '%3A')}&state={state}"
                f"&per_page={PAGE}&page={page}",
                f"list the Pause issues of {repo}",
            ).json()
            found += [i for i in batch if "pull_request" not in i]
            if len(batch) < PAGE:
                return found
            page += 1

    def _struck_numbers(self, repo: str, issue: dict[str, Any]) -> set[int]:
        numbers = {int(n) for n in _STRIKE.findall(issue.get("body") or "")}
        page = 1
        while True:
            batch: list[dict[str, Any]] = self._call(
                "GET",
                repo,
                f"/issues/{issue['number']}/comments?per_page={PAGE}&page={page}",
                f"read the comments on {repo}#{issue['number']}",
            ).json()
            for comment in batch:
                numbers |= {int(n) for n in _STRIKE.findall(comment["body"])}
            if len(batch) < PAGE:
                return numbers
            page += 1

    def pause_issue(self, repo: str) -> str | None:
        """The URL of the open Pause issue, or None."""
        issues = self._issues(repo, "open")
        return str(issues[0]["html_url"]) if issues else None

    def unrecorded_strikes(self, repo: str, since: datetime) -> list[PullRequestRef]:
        """Struck T0/T1 PRs that no Pause issue, open or closed, names yet."""
        struck = self._reverts.struck_prs(repo, since)
        if not struck:
            return []
        named: set[int] = set()
        for issue in self._issues(repo, "all"):
            named |= self._struck_numbers(repo, issue)
        return [pr for pr in struck if pr.number not in named]

    def record_strike(self, repo: str, pr: PullRequestRef, why: str) -> str:
        """Open the Pause issue, or comment on the open one; once per PR."""
        owner = repo.partition("/")[0]
        text = f"{_marker(pr)}\n{repo}#{pr.number}: {why}"
        open_issues = self._issues(repo, "open")
        if not open_issues:
            created = self._call(
                "POST",
                repo,
                "/issues",
                f"open a Pause issue on {repo}",
                json={
                    "title": PAUSE_TITLE,
                    "body": f"{COMMENT_MARK}\n@{owner} Depot has stopped auto-merging "
                    f"here: every new PR is T2 until you close this issue.\n\n{text}",
                    "labels": [LABEL_PAUSED, LABEL_NEEDS_JEFF],
                },
            ).json()
            return str(created["html_url"])
        issue = open_issues[0]
        if pr.number not in self._struck_numbers(repo, issue):
            self._call(
                "POST",
                repo,
                f"/issues/{issue['number']}/comments",
                f"comment on {repo}#{issue['number']}",
                json={"body": f"{COMMENT_MARK}\n{text}"},
            )
        return str(issue["html_url"])
