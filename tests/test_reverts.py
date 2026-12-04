"""The Revert counter: a poll step of `depot watch` over FakeForge's merged PRs.

Tests assert what a poll leaves behind (which PRs carry the Revert mark, how many
comments were written) and the per-Tier counts `depot status` and the Pause tripwire read.
"""

from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

from depot.config import load_host_config
from depot.forge.base import Tier
from depot.reverts import WINDOW, RevertScanStep
from depot.watch import Daemon
from watch_world import REPO, WatchWorld, make_watch_world

REVERT = "https://fake.example/jeffrichley/proving/commit/abc"


@pytest.fixture
def world(cli: CliRunner, clock: Callable[[], datetime], tmp_path: Path) -> WatchWorld:
    return make_watch_world(cli, clock, tmp_path)


def scan(world: WatchWorld, repos: str = f'["{REPO}"]') -> RevertScanStep:
    """One poll of a daemon whose only step is the Revert scan."""
    world.write_config(f"repos = {repos}\n")
    step = RevertScanStep()
    daemon = Daemon(
        load_host=lambda: load_host_config(world.config),
        forge=world.forge,
        runner=world.runner,
        host_name=world.host_name,
        host_state=world.host_state,
        clock=world.clock,
        steps=[step],
    )
    daemon.poll()
    return step


def test_a_watch_poll_marks_a_reverted_depot_pr(world: WatchWorld) -> None:
    """`depot watch` runs the scan: a Depot PR with a revert is marked once."""
    pr = world.forge.add_merged_pr(REPO, 11)
    world.forge.revert(pr, REVERT)

    code, _ = world.watch()

    assert code == 0
    assert world.forge.is_marked_reverted(pr)


def test_repeat_polls_do_not_comment_again(world: WatchWorld) -> None:
    """The mark is the cursor: three polls leave one comment."""
    pr = world.forge.add_merged_pr(REPO, 11)
    world.forge.revert(pr, REVERT)

    world.watch(polls=3)

    assert world.forge.revert_comments(pr) == 1


def test_a_revert_of_a_pr_depot_did_not_open_is_not_marked(world: WatchWorld) -> None:
    """Non-Depot PRs are ignored."""
    pr = world.forge.add_merged_pr(REPO, 12, depot=False)
    world.forge.revert(pr, REVERT)

    world.watch()

    assert not world.forge.is_marked_reverted(pr)


def test_a_revert_older_than_the_window_is_not_found(world: WatchWorld) -> None:
    """Only the last 30 days are scanned."""
    old = world.clock() - WINDOW - timedelta(days=1)
    pr = world.forge.add_merged_pr(REPO, 13, merged_at=old)
    world.forge.revert(pr, REVERT, at=old)

    world.watch()

    assert not world.forge.is_marked_reverted(pr)


def test_one_repo_that_cannot_be_scanned_does_not_hide_the_others(
    world: WatchWorld,
) -> None:
    """A Forge error on one repo is logged and the next repo is still scanned."""
    pr = world.forge.add_merged_pr(REPO, 11)
    world.forge.revert(pr, REVERT)

    step = scan(world, f'["jeffrichley/no-app", "{REPO}"]')

    assert world.forge.is_marked_reverted(pr)
    assert set(step.last) == {REPO}


def test_the_scan_exposes_counts_per_tier(world: WatchWorld) -> None:
    """Merged, reverts, incidents, over-escalation and the resolved/clean split, per Tier."""
    forge = world.forge
    forge.add_merged_pr(REPO, 1, tier=Tier.T0)
    reverted = forge.add_merged_pr(REPO, 2, tier=Tier.T1, resolved=True)
    forge.revert(reverted, REVERT)
    harmed = forge.add_merged_pr(REPO, 3, tier=Tier.T1)
    forge.mark_incident(harmed)
    forge.add_merged_pr(REPO, 4, tier=Tier.T2)  # Jeff merged it untouched
    forge.add_merged_pr(REPO, 5, tier=Tier.T2, commits_after_escalation=True)
    forge.add_merged_pr(REPO, 6, depot=False)

    counts = scan(world).last[REPO].counts

    assert counts.by_tier[Tier.T0].merged == 1
    t1 = counts.by_tier[Tier.T1]
    assert (t1.merged, t1.reverts, t1.incidents) == (2, 1, 1)
    assert (t1.resolved_merged, t1.resolved_struck) == (1, 1)
    assert (t1.clean_merged, t1.clean_struck) == (1, 1)
    t2 = counts.by_tier[Tier.T2]
    assert (t2.merged, t2.over_escalation) == (2, 1)
    assert counts.auto_merged_strikes == 2


def test_a_hand_marked_revert_is_counted_without_a_scan_finding_it(
    world: WatchWorld,
) -> None:
    """A Revert mark Jeff put on by hand counts, and the scan leaves it alone."""
    pr = world.forge.add_merged_pr(REPO, 7, tier=Tier.T0)
    world.forge.mark_reverted_by_hand(pr)

    scanned = scan(world).last[REPO]

    assert scanned.newly_marked == ()
    assert scanned.counts.by_tier[Tier.T0].reverts == 1
    assert world.forge.revert_comments(pr) == 0
