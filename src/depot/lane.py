"""The Merge lane: T0/T1 pull requests merge one at a time per repo, only at their SHA.

The lane is rebuilt from the Forge on every poll (`Forge.lane_queue`), so a restart
resumes the same head. `MergeLane.advance` moves the head one step per poll. Each
step first re-reads `depot.toml` from the default branch: a missing or invalid one, or
`auto_merge = false` set after the Bar stamped the PR, sends it to Jeff (observe mode
stops queued PRs too): a missing or invalid file as T2, observe mode as a hold that
keeps the PR's T0/T1 label and adds `depot:needs-jeff`, which takes it out of the
queue. Merging is the only thing `auto_merge = false` stops; a Tier label alone
never merges in such a repo. Turning `auto_merge` on later leaves PRs already held
with Jeff: removing `depot:needs-jeff` releases one into the lane on the next poll.
Then:

1. behind its base: update the branch (a conflict goes to `on_conflict`, the seam the
   Resolver fills, `depot.resolver`; `escalate_conflict` is the handler that just
   escalates);
2. the required check red: T2. Only the head runs CI (story 55), so a red check on
   it cannot be waited out or retried by the lane; it leaves the lane for Jeff instead
   of blocking the PRs behind it. Unfinished: wait;
3. green on a head the Bar did not classify: **re-stamp** the Tier to this head if the
   PR's own diff is byte-identical to the classified one, otherwise **re-assess** it
   through the Bar; either way the merge waits for the next poll;
4. green on the classified head: `merge` at exactly that SHA, now. Depot merges
   itself; GitHub's auto-merge is never used. A forge that says "not mergeable yet"
   is waited out, and a Paused repo is never merged.

Only the head is ever updated or merged; a T2 PR never enters the lane.
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum

from depot.assessor import RunnerAssessor
from depot.bar import load_repo_config, run_bar
from depot.config import ConfigError, HostConfig, RepoConfig
from depot.forge.base import (
    BranchConflictError,
    Classification,
    Forge,
    ForgeError,
    GateStatus,
    HeadMovedError,
    LanePR,
    NotMergeableError,
    PullRequestDiff,
    Tier,
)
from depot.runner.base import Runner

log = logging.getLogger("depot.lane")


class Stamp(StrEnum):
    """What a head needs before it may merge."""

    CURRENT = "current"  # the Tier was classified at exactly this head
    RESTAMP = "restamp"  # a new head, the PR's own diff unchanged: carry the Tier over
    REASSESS = (
        "reassess"  # a new head, a different diff (or none on record): run the Bar
    )


def stamp_needed(known: Classification | None, diff: PullRequestDiff) -> Stamp:
    """Decide re-stamp vs re-assess for `diff`'s head by diff identity."""
    if known is None:
        return Stamp.REASSESS
    if known.head_sha == diff.head_sha:
        return Stamp.CURRENT
    if known.diff_digest == diff.digest:
        return Stamp.RESTAMP
    return Stamp.REASSESS


ConflictHandler = Callable[[Forge, Runner, HostConfig, LanePR], None]


def escalate_conflict(
    forge: Forge,
    runner: Runner,  # noqa: ARG001 - the handler seam passes what a Resolver needs
    host: HostConfig,  # noqa: ARG001 - likewise
    head: LanePR,
) -> None:
    """The handler that does not resolve: a conflicting lane head goes to Jeff."""
    forge.set_tier(
        head.ref,
        Tier.T2,
        "Updating this PR from its base hit a merge conflict, and nothing resolves "
        "conflicts here. Resolve it by hand.",
        escalation=True,
    )


@dataclass(frozen=True)
class MergeLane:
    """One poll's worth of lane work for a repo's head."""

    forge: Forge
    runner: Runner
    host: HostConfig
    on_conflict: ConflictHandler = escalate_conflict

    def advance(self, head: LanePR) -> None:
        """Take `head` one step toward merged, or out of the lane."""
        ref = head.ref
        try:
            config = load_repo_config(self.forge, ref.repo)
        except ConfigError as error:
            self.forge.set_tier(
                ref,
                Tier.T2,
                f"Auto-merge cannot be confirmed from depot.toml: {error}",
                escalation=True,
            )
            return
        if not config.auto_merge:
            # Observe mode holds the merge, not the Tier: keep the label, hold the PR.
            self.forge.set_tier(
                ref,
                # A queued PR always has a T0/T1 label; T1 is only the unreachable fallback.
                self.forge.read_tier(ref) or Tier.T1,
                "`auto_merge = false` in depot.toml (observe mode), so it would have "
                "auto-merged but is held for Jeff.",
                held=True,
            )
            return
        diff = self.forge.read_diff(ref)
        sha = diff.head_sha
        status = self.forge.gate_status(ref, sha)
        if status is GateStatus.BEHIND:
            self._update(head)
        elif status is GateStatus.FAILING:
            self.forge.set_tier(
                ref,
                Tier.T2,
                f"A required check failed on `{sha[:12]}`, so it cannot merge. Only the "
                "lane head runs CI, so it leaves the lane for Jeff.",
                escalation=True,
            )
        elif status is GateStatus.PASSING:
            self._merge(head, diff, config)
        # PENDING waits; MERGED and HEAD_MOVED leave nothing to do this poll.

    def _update(self, head: LanePR) -> None:
        try:
            self.forge.update_branch(head.ref)
        except BranchConflictError:
            self.on_conflict(self.forge, self.runner, self.host, head)
        except HeadMovedError:
            log.info("%s#%s moved during update-branch", head.ref.repo, head.ref.number)

    def _merge(self, head: LanePR, diff: PullRequestDiff, config: RepoConfig) -> None:
        ref = head.ref
        match stamp_needed(self.forge.read_classification(ref), diff):
            case Stamp.CURRENT:
                if self.forge.pause_issue(ref.repo) is not None:
                    return  # Paused between the lane step's check and now
                try:
                    self.forge.merge(ref, diff.head_sha)
                except HeadMovedError:
                    log.info("%s#%s moved before merging", ref.repo, ref.number)
                except NotMergeableError:
                    log.info("%s#%s not mergeable yet", ref.repo, ref.number)
            case Stamp.RESTAMP:
                self.forge.record_classification(ref, diff.head_sha, diff.digest)
            case Stamp.REASSESS:
                self._reassess(head, config)

    def _reassess(self, head: LanePR, config: RepoConfig) -> None:
        ref = head.ref
        assessor = RunnerAssessor(self.forge, self.runner, self.host, head.ticket)
        try:
            decision = run_bar(self.forge, ref, head.ticket, config, assessor)
        except ForgeError as error:
            log.error("cannot reassess %s#%s: %s", ref.repo, ref.number, error)
            return
        log.info("reassessed %s#%s: %s", ref.repo, ref.number, decision.tier.value)
