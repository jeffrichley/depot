"""The Revert counter: a poll step that marks reverted Depot PRs, and the counts it exposes.

Each poll, per Watch list repo, `scan_repo` asks the Forge which Depot PRs merged in the
last 30 days were reverted and marks the ones not yet marked. The mark is the cursor, so
a repeat poll finds nothing to do and never comments twice. Jeff's hand marks need no
scan: the Forge counts them.

The counts are `Forge.revert_counts`, read straight from GitHub, so `depot status` (its
own process) and the Pause tripwire read them the same way the daemon does. The step
keeps the last scan of each repo in `RevertScanStep.last` for anything in the same
process, such as a later step that opens a Pause.
"""

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

from depot.forge.base import DetectedRevert, Forge, ForgeError, RepoCounts
from depot.watch import PollContext

log = logging.getLogger("depot.reverts")

# How far back reverts are looked for and counted.
WINDOW = timedelta(days=30)


@dataclass(frozen=True)
class RepoScan:
    """One repo's scan: the reverts marked this poll, and the counts afterwards."""

    repo: str
    newly_marked: tuple[DetectedRevert, ...]
    counts: RepoCounts


def scan_repo(forge: Forge, repo: str, now: datetime) -> RepoScan:
    """Mark every unmarked Revert of a Depot PR in `repo`, then count.

    Raises:
        ForgeError: Reverts could not be found or marked; the repo is retried next poll.
    """
    since = now - WINDOW
    fresh = [r for r in forge.find_reverts(repo, since) if not r.marked]
    for revert in fresh:
        forge.mark_reverted(revert.original, revert.revert_url)
        log.warning(
            "%s#%s was reverted: %s",
            repo,
            revert.original.number,
            revert.revert_url,
        )
    return RepoScan(repo, tuple(fresh), forge.revert_counts(repo, since))


class RevertScanStep:
    """The poll step: scan every Watch list repo, one failing repo never hiding another."""

    def __init__(self) -> None:
        """Start with no scans."""
        self.last: dict[str, RepoScan] = {}

    def __call__(self, ctx: PollContext) -> None:
        """Scan each repo in the host config; log and move on from one that fails."""
        for repo in ctx.host.repos:
            try:
                self.last[repo] = scan_repo(ctx.forge, repo, ctx.clock())
            except ForgeError as error:
                log.error("cannot scan %s for reverts: %s", repo, error)
