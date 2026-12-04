"""GitHub's side of the Resolver (ticket #36): counting runs, marking, naming siblings.

Kept beside `github.py`, as `github_reverts.py` is, so the adapter's one class only
delegates. The encoding is here: one resolver comment per run (found by its mark, so
`resolve_count` survives a restart) and the `depot:resolved` label the Revert counter
reads to split resolved PRs from clean ones.
"""

from datetime import datetime
from typing import Any
from urllib.parse import quote

from depot.forge.base import PullRequestRef, Sibling
from depot.forge.github_reverts import (
    COMMENT_MARK,
    LABEL_RESOLVED,
    PAGE,
    Call,
)

RESOLVE_MARK = "<!-- depot:resolve"
SIBLING_LIMIT = 10


def _when(stamp: str) -> datetime:
    return datetime.fromisoformat(stamp.replace("Z", "+00:00"))


class GitHubResolver:
    """The Resolver's reads and writes on one PR."""

    def __init__(self, call: Call) -> None:
        """Use `call` for every request."""
        self._call = call

    def _paged(self, repo: str, path: str, action: str) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        page = 1
        sep = "&" if "?" in path else "?"
        while True:
            batch: list[dict[str, Any]] = self._call(
                "GET", repo, f"{path}{sep}per_page={PAGE}&page={page}", action
            ).json()
            found.extend(batch)
            if len(batch) < PAGE:
                return found
            page += 1

    def resolve_count(self, pr: PullRequestRef) -> int:
        """Comments on `pr` carrying the resolver mark."""
        comments = self._paged(
            pr.repo,
            f"/issues/{pr.number}/comments",
            f"read the comments on {pr.repo}#{pr.number}",
        )
        return sum(1 for c in comments if RESOLVE_MARK in c["body"])

    def record_resolve(self, pr: PullRequestRef, run_id: str) -> None:
        """Write one resolver comment naming the run."""
        self._call(
            "POST",
            pr.repo,
            f"/issues/{pr.number}/comments",
            f"comment on {pr.repo}#{pr.number}",
            json={
                "body": f"{COMMENT_MARK}\n{RESOLVE_MARK} run={run_id} -->\n"
                f"Updating this PR from its base hit a merge conflict, so a Resolver "
                f"run (`{run_id}`) is replaying its commits onto the base."
            },
        )

    def mark_resolved(self, pr: PullRequestRef) -> None:
        """Label `pr` `depot:resolved`."""
        self._call(
            "POST",
            pr.repo,
            f"/issues/{pr.number}/labels",
            f"label {pr.repo}#{pr.number}",
            json={"labels": [LABEL_RESOLVED]},
        )

    def conflicting_siblings(self, pr: PullRequestRef) -> list[Sibling]:
        """PRs merged into `pr`'s base since `pr` was opened, newest first."""
        pull = self._call(
            "GET", pr.repo, f"/pulls/{pr.number}", f"read {pr.repo}#{pr.number}"
        ).json()
        opened = _when(pull["created_at"])
        base = quote(pull["base"]["ref"], safe="")
        closed = self._paged(
            pr.repo,
            f"/pulls?state=closed&base={base}&sort=updated&direction=desc",
            f"list the closed PRs of {pr.repo}",
        )
        merged = [
            c
            for c in closed
            if c.get("merged_at")
            and _when(c["merged_at"]) >= opened
            and c["number"] != pr.number
        ]
        merged.sort(key=lambda c: _when(c["merged_at"]), reverse=True)
        return [Sibling(number=c["number"], title=c["title"]) for c in merged][
            :SIBLING_LIMIT
        ]
