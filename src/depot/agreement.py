"""Observe first: how often the Assessor's verdict matched what Jeff did.

A repo starts with `auto_merge = false` (observe mode), so every PR goes to Jeff with
the Assessor's verdict recorded; the PR keeps its real Tier label, and observe mode
only holds the merge. Once about `ENOUGH` verdicts match Jeff's calls, he turns auto-merge on.

Among a repo's recent Depot PRs, only those Jeff acted on count: he merged one himself,
or closed it unmerged. A PR still open, one Depot merged, and one with no verdict (the
repo was Paused, a rule made it T2 with `auto_merge = true`, or the Assessor failed closed)
are left out. A PR script rules made T2 anyway still counts under observe mode, compared
by the Assessor's own verdict tier (`assessed_tier`), not by the label.

- T1 verdict: agreed if Jeff merged it unchanged (no commit by anyone but Depot after
  the verdict); disagreed if he changed it or closed it.
- T2 verdict: agreed if Jeff changed it or closed it; disagreed if he merged it unchanged.
"""

from datetime import UTC, datetime

from pydantic import BaseModel, ConfigDict

from depot.forge.base import Forge, PullHistory, Tier

WINDOW_PRS = 30  # how many of a repo's newest Depot PRs are looked at
ENOUGH = 10  # agreements after which Jeff may turn `auto_merge` on
_FOREVER = datetime.min.replace(tzinfo=UTC)


class Agreement(BaseModel):
    """One repo's agreement over its last `window` Depot PRs."""

    model_config = ConfigDict(frozen=True)

    repo: str
    window: int
    agreed: int
    judged: int  # the PRs Jeff acted on that had a verdict


def _agreed(history: PullHistory) -> bool | None:
    """Whether the verdict matched Jeff's action; None when it cannot be compared."""
    verdict = history.decision.verdict_tier if history.decision else None
    if verdict not in (Tier.T1, Tier.T2):
        return None
    if history.closed_unmerged:
        changed = True
    elif history.merged_at and history.merged_by is not None:
        if history.merged_by.endswith("[bot]"):
            return None  # Depot merged it; Jeff did not act
        if history.human_commits_after_verdict is None:
            return None
        changed = history.human_commits_after_verdict > 0
    else:
        return None
    return changed == (verdict is Tier.T2)


def agreement(forge: Forge, repo: str) -> Agreement:
    """Read the repo's last `WINDOW_PRS` Depot PRs and count agreements."""
    verdicts = [
        agreed
        for history in forge.pull_history(repo, _FOREVER, WINDOW_PRS)
        if (agreed := _agreed(history)) is not None
    ]
    return Agreement(
        repo=repo, window=WINDOW_PRS, agreed=sum(verdicts), judged=len(verdicts)
    )
