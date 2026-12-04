"""The Pause tripwire: one strike on an auto-merged PR stops auto-merge in that repo.

A **strike** is a Revert or Incident on a T0 or T1 PR (a T2 PR was Jeff's merge, so it
counts in the figures but never pauses). Each poll, per Watch list repo, `PauseStep`:

1. records every unrecorded strike with the Forge, which opens the repo's one Pause
   issue or comments on the open one;
2. while the repo is Paused, disarms every armed Merge lane PR.

The rest of the Pause lives where the work is: the Bar sends every new PR to T2 citing
the Pause (`bar.decide`), the Merge lane does not advance (`Daemon.lane_step`), and
claims and runs go on. Jeff clears a Pause by closing the issue; strikes it already
names do not reopen it. `Forge.pause_issue` is the one read of the state, from GitHub,
so `depot status` (its own process) sees what the daemon sees; `PauseStep.paused`
holds the last poll's view for anything in the same process.
"""

import logging
from collections.abc import Mapping

from depot.forge.base import Forge, ForgeError, PullRequestRef
from depot.reverts import WINDOW, RepoScan
from depot.watch import PollContext

log = logging.getLogger("depot.pause")


def strike_reason(pr: PullRequestRef) -> str:
    """What the Pause issue says about one strike."""
    return (
        f"{pr.repo}#{pr.number} was auto-merged and then reverted or marked an Incident"
    )


class PauseStep:
    """The poll step: record strikes, then keep a Paused repo's merges disarmed."""

    def __init__(self, scans: Mapping[str, RepoScan] | None = None) -> None:
        """`scans` is the Revert scan's `last`: a repo it counted no strike in is skipped."""
        self._scans = scans if scans is not None else {}
        self.paused: dict[str, str] = {}

    def __call__(self, ctx: PollContext) -> None:
        """Run the tripwire on each repo; log and move on from one that fails."""
        for repo in ctx.host.repos:
            try:
                self._tripwire(ctx, repo)
            except ForgeError as error:
                log.error("cannot check the Pause of %s: %s", repo, error)

    def _tripwire(self, ctx: PollContext, repo: str) -> None:
        forge = ctx.forge
        scan = self._scans.get(repo)
        if scan is None or scan.counts.auto_merged_strikes > 0:
            for pr in forge.unrecorded_strikes(repo, ctx.clock() - WINDOW):
                issue = forge.record_strike(repo, pr, strike_reason(pr))
                log.warning("%s paused by %s#%s: %s", repo, repo, pr.number, issue)
        url = forge.pause_issue(repo)
        if url is None:
            self.paused.pop(repo, None)
            return
        self.paused[repo] = url
        disarm_lane(forge, repo)


def disarm_lane(forge: Forge, repo: str) -> None:
    """Take auto-merge off every PR in `repo`'s Merge lane."""
    for entry in forge.lane_queue(repo):
        forge.disarm_merge(entry.ref)
