"""GitHub's side of the Revert counter (ticket #37): finding, marking and counting.

Kept beside `github.py` so the adapter's one class only delegates three verbs. All the
encoding is here: the `depot:reverted`, `depot:incident` and `depot:resolved` labels, the
revert comment's mark, and the two revert shapes GitHub produces.

- a git revert: a default-branch commit saying `This reverts commit <sha>`;
- the Revert button: a merged PR titled `Revert "<title>"` whose body says
  `Reverts owner/repo#N`.

Either maps to the Depot PR it undoes (head branch `depot/*`); the label on that PR is
the cursor, so a repeat scan finds it already marked.
"""

import re
from collections.abc import Callable, Iterator
from datetime import datetime
from typing import Any
from urllib.parse import quote

from depot.forge.base import (
    DetectedRevert,
    PullRequestRef,
    RepoCounts,
    Tier,
    TierCounts,
)
from depot.forge.github_http import Call, paged

LABEL_REVERTED = "depot:reverted"
LABEL_INCIDENT = "depot:incident"
LABEL_RESOLVED = "depot:resolved"
LABEL_NEEDS_JEFF = "depot:needs-jeff"
RESOLVE_MARK = (
    "<!-- depot:resolve"  # starts each resolver comment (see github_resolver)
)
REVERT_MARK = "<!-- depot:reverted -->"
COMMENT_MARK = "<!-- depot -->"  # every Depot comment starts with it (see github.py)
DEPOT_BRANCH_PREFIX = "depot/"
NOT_FOUND = 404
UNPROCESSABLE = 422

_REVERTS_COMMIT = re.compile(r"This reverts commit ([0-9a-f]{7,40})")
_REVERTS_PR = re.compile(r"Reverts (?:[\w.-]+/[\w.-]+)?#(\d+)")
_ISSUE_REF = re.compile(
    r"(?:([\w.-]+/[\w.-]+))?#(\d+)|github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)"
)


def labels_of(data: dict[str, Any]) -> set[str]:
    """The names of the labels on a PR or issue."""
    return {label["name"] for label in data.get("labels", [])}


def _is_merged_depot_pr(data: dict[str, Any]) -> bool:
    return bool(data.get("merged_at")) and data["head"]["ref"].startswith(
        DEPOT_BRANCH_PREFIX
    )


def tier_of(labels: set[str]) -> Tier:
    """The Tier label a PR carries; a PR with none fails closed as T2."""
    return next((t for t in Tier if f"depot:{t.value}" in labels), Tier.T2)


def marked_tier(labels: set[str]) -> Tier | None:
    """The Tier label a PR carries, or None when the Bar has not classified it."""
    return next((t for t in Tier if f"depot:{t.value}" in labels), None)


class GitHubReverts:
    """Finds, marks and counts Reverts and Incidents of Depot PRs."""

    def __init__(self, call: Call, clock: Callable[[], datetime]) -> None:
        """Use `call` for every request; `clock` is only for the window's length."""
        self._call = call
        self._clock = clock

    def _paged(self, repo: str, path: str, action: str) -> Iterator[dict[str, Any]]:
        return paged(self._call, repo, path, action)

    def _default_branch(self, repo: str) -> str:
        branch: str = self._call("GET", repo, "", f"read {repo}").json()[
            "default_branch"
        ]
        return branch

    def _closed_pulls(self, repo: str, since: datetime) -> Iterator[dict[str, Any]]:
        """Closed PRs into the default branch, newest activity first, back to `since`."""
        base = quote(self._default_branch(repo), safe="")
        path = f"/pulls?state=closed&base={base}&sort=updated&direction=desc"
        for pull in self._paged(repo, path, f"list the closed PRs of {repo}"):
            if datetime.fromisoformat(pull["updated_at"]) < since:
                return
            yield pull

    # --- find ---

    def find_reverts(self, repo: str, since: datetime) -> list[DetectedRevert]:
        """Depot PRs reverted by a commit or a Revert-button PR since `since`."""
        found: dict[int, DetectedRevert] = {}
        pairs = [
            *self._commit_reverts(repo, since),
            *self._button_reverts(repo, since),
        ]
        for original, url in pairs:
            if _is_merged_depot_pr(original) and original["number"] not in found:
                ref = PullRequestRef(repo=repo, number=original["number"])
                found[ref.number] = DetectedRevert(
                    original=ref,
                    revert_url=url,
                    marked=LABEL_REVERTED in labels_of(original),
                )
        return list(found.values())

    def _commit_reverts(
        self, repo: str, since: datetime
    ) -> Iterator[tuple[dict[str, Any], str]]:
        """(original PR, commit URL) for each `This reverts commit` on the default branch."""
        branch = quote(self._default_branch(repo), safe="")
        stamp = quote(since.isoformat(), safe="")
        commits = self._paged(
            repo,
            f"/commits?sha={branch}&since={stamp}",
            f"list the commits of {repo}",
        )
        for commit in commits:
            for sha in _REVERTS_COMMIT.findall(commit["commit"]["message"]):
                for pull in self._pulls_of_commit(repo, sha):
                    yield pull, commit["html_url"]

    def _button_reverts(
        self, repo: str, since: datetime
    ) -> Iterator[tuple[dict[str, Any], str]]:
        """(original PR, revert PR URL) for each merged Revert-button PR."""
        for revert in self._closed_pulls(repo, since):
            merged = revert.get("merged_at")
            if not merged or datetime.fromisoformat(merged) < since:
                continue
            match = _REVERTS_PR.search(revert.get("body") or "")
            if revert["title"].startswith('Revert "') and match is not None:
                original = self._pull(repo, int(match.group(1)))
                if original is not None:
                    yield original, revert["html_url"]

    def _pulls_of_commit(self, repo: str, sha: str) -> list[dict[str, Any]]:
        response = self._call(
            "GET",
            repo,
            f"/commits/{sha}/pulls",
            f"find the PR of {sha}",
            ok_statuses=(NOT_FOUND, UNPROCESSABLE),
        )
        return list(response.json()) if response.is_success else []

    def _pull(self, repo: str, number: int) -> dict[str, Any] | None:
        response = self._call(
            "GET",
            repo,
            f"/pulls/{number}",
            f"read {repo}#{number}",
            ok_statuses=(NOT_FOUND,),
        )
        return dict(response.json()) if response.is_success else None

    # --- mark ---

    def mark_reverted(self, pr: PullRequestRef, revert_url: str) -> None:
        """Comment once (found by its mark), then label: the label is the cursor."""
        comments = self._paged(
            pr.repo,
            f"/issues/{pr.number}/comments",
            f"read the comments on {pr.repo}#{pr.number}",
        )
        if not any(REVERT_MARK in comment["body"] for comment in comments):
            owner = pr.repo.partition("/")[0]
            self._call(
                "POST",
                pr.repo,
                f"/issues/{pr.number}/comments",
                f"comment on {pr.repo}#{pr.number}",
                json={
                    "body": f"{COMMENT_MARK}\n{REVERT_MARK}\n@{owner} this PR was "
                    f"reverted: {revert_url}"
                },
            )
        self._call(
            "POST",
            pr.repo,
            f"/issues/{pr.number}/labels",
            f"label {pr.repo}#{pr.number}",
            json={"labels": [LABEL_REVERTED]},
        )

    # --- count ---

    def revert_counts(self, repo: str, since: datetime) -> RepoCounts:
        """Count the Depot PRs merged since `since`, per Tier, from labels and events."""
        linked = self._incident_links(repo)
        tally: dict[Tier, dict[str, int]] = {t: {} for t in Tier}

        def add(tier: Tier, key: str, amount: int = 1) -> None:
            tally[tier][key] = tally[tier].get(key, 0) + amount

        for pull in self._closed_pulls(repo, since):
            if (
                not _is_merged_depot_pr(pull)
                or datetime.fromisoformat(pull["merged_at"]) < since
            ):
                continue
            labels = labels_of(pull)
            tier = tier_of(labels)
            reverted = LABEL_REVERTED in labels
            incident = LABEL_INCIDENT in labels or pull["number"] in linked
            side = "resolved" if LABEL_RESOLVED in labels else "clean"
            add(tier, "merged")
            add(tier, f"{side}_merged")
            add(tier, "reverts", reverted)
            add(tier, "incidents", incident)
            if side == "resolved" or tier is Tier.T2:  # a failed Resolver run escalates
                add(tier, "conflicts", self._conflicts(repo, pull["number"]))
            if reverted or incident:
                add(tier, f"{side}_struck")
            if tier is Tier.T2 and not self._worked_after_escalation(repo, pull):
                add(tier, "over_escalation")
        return RepoCounts(
            repo=repo,
            window_days=max((self._clock() - since).days, 0),
            by_tier={t: TierCounts(**tally[t]) for t in Tier},
        )

    def struck_prs(self, repo: str, since: datetime) -> list[PullRequestRef]:
        """Auto-merged (T0/T1) Depot PRs merged since `since` that were reverted or harmed."""
        linked = self._incident_links(repo)
        struck: list[PullRequestRef] = []
        for pull in self._closed_pulls(repo, since):
            if (
                not _is_merged_depot_pr(pull)
                or datetime.fromisoformat(pull["merged_at"]) < since
            ):
                continue
            labels = labels_of(pull)
            if tier_of(labels) is Tier.T2:
                continue
            if (
                LABEL_REVERTED in labels
                or LABEL_INCIDENT in labels
                or pull["number"] in linked
            ):
                struck.append(PullRequestRef(repo=repo, number=pull["number"]))
        return struck

    def _incident_links(self, repo: str) -> set[int]:
        """PR numbers named by an issue that carries `depot:incident`."""
        return set(self.incident_issues(repo))

    def incident_issues(self, repo: str) -> dict[int, dict[str, Any]]:
        """Each PR number named by an issue carrying `depot:incident`, with that issue."""
        named: dict[int, dict[str, Any]] = {}
        issues = self._paged(
            repo,
            f"/issues?labels={quote(LABEL_INCIDENT, safe='')}&state=all",
            f"list the incidents of {repo}",
        )
        for issue in issues:
            if "pull_request" in issue:
                continue  # an Incident on the PR itself is read from the PR's labels
            text = f"{issue.get('title') or ''}\n{issue.get('body') or ''}"
            for bare_repo, bare_n, url_repo, url_n in _ISSUE_REF.findall(text):
                if (bare_repo or url_repo or repo) == repo:
                    named.setdefault(int(bare_n or url_n), issue)
        return named

    def _conflicts(self, repo: str, number: int) -> int:
        """The Resolver runs started on the PR, one per update-branch conflict."""
        comments = self._paged(
            repo,
            f"/issues/{number}/comments",
            f"read the comments on {repo}#{number}",
        )
        return sum(1 for c in comments if RESOLVE_MARK in c["body"])

    def _worked_after_escalation(self, repo: str, pull: dict[str, Any]) -> bool:
        """True when a commit landed on `pull` after it was last escalated."""
        number = pull["number"]
        events = self._paged(
            repo, f"/issues/{number}/events", f"read the events of {repo}#{number}"
        )
        escalated = [
            datetime.fromisoformat(e["created_at"])
            for e in events
            if e.get("event") == "labeled"
            and e.get("label", {}).get("name") == LABEL_NEEDS_JEFF
        ]
        since = (
            max(escalated) if escalated else datetime.fromisoformat(pull["created_at"])
        )
        commits = self._paged(
            repo, f"/pulls/{number}/commits", f"read the commits of {repo}#{number}"
        )
        return any(
            datetime.fromisoformat(c["commit"]["committer"]["date"]) > since
            for c in commits
        )
