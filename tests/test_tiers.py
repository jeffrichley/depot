"""A new PR is unclassified until the Bar decides, and a Tier only ever rises.

Whole polls through `depot watch` with FakeForge and FakeRunner. Tests read back the facts
the Forge holds (Tier, escalation, merged PRs, status rows, export records), never label
strings.
"""

import json
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

from depot.cli import app
from depot.forge.base import FileChange, PullRequestRef, Tier
from watch_world import REPO, WatchWorld, make_watch_world

DOCS = FileChange(path="docs/a.md", additions=1, patch="@@\n+a")
SOURCE = FileChange(path="src/a.py", additions=2, patch="@@\n+x\n+y")
PROTECTED = FileChange(path="justfile", additions=1, patch="@@\n+x")


@pytest.fixture
def world(cli: CliRunner, clock: Callable[[], datetime], tmp_path: Path) -> WatchWorld:
    return make_watch_world(cli, clock, tmp_path)


def opened_without_the_bar(
    world: WatchWorld, diff: FileChange = DOCS
) -> PullRequestRef:
    """Run Ticket 1 to an open PR on a poll where the Bar cannot read the diff."""
    world.add_ticket(1)
    world.forge.script_diff(diff)
    world.forge.fail_diff_reads()
    world.watch()
    [pr] = world.forge.pull_requests()
    world.forge.heal_diff_reads()
    return PullRequestRef(repo=REPO, number=pr.number)


def test_a_new_pr_has_no_tier_and_notifies_nobody_before_the_bar_runs(
    world: WatchWorld,
) -> None:
    """Unclassified: no Tier, no needs-jeff, no mention, not in the Merge lane."""
    ref = opened_without_the_bar(world)

    [pr] = world.forge.pull_requests()
    assert world.forge.tier_of(pr) is None
    assert not world.forge.pr_escalated(pr)
    assert not world.forge.waits_for_merge_lane(pr)
    assert world.forge.owner_notes(REPO, 1) == []
    assert ref.number == pr.number


def test_a_crash_between_open_and_the_bar_leaves_the_pr_unmerged(
    world: WatchWorld,
) -> None:
    """Even with every check green, a PR the Bar never classified is never merged."""
    ref = opened_without_the_bar(world)
    world.forge.fail_diff_reads()
    world.forge.run_ci(ref, True)

    world.watch(polls=3)

    assert world.forge.merged_prs(REPO) == []


def test_the_next_poll_classifies_an_unclassified_pr_after_a_restart(
    world: WatchWorld,
) -> None:
    """A new daemon finds the PR with no Tier and runs the Bar on it."""
    opened_without_the_bar(world)

    world.watch()

    [pr] = world.forge.pull_requests()
    assert world.forge.tier_of(pr) is Tier.T0
    assert world.forge.waits_for_merge_lane(pr)


def test_the_poll_that_finds_an_unclassified_pr_gives_it_the_bars_t2(
    world: WatchWorld,
) -> None:
    """A protected path found on the later poll escalates the PR then, not before."""
    opened_without_the_bar(world, PROTECTED)

    world.watch()

    [pr] = world.forge.pull_requests()
    assert world.forge.tier_of(pr) is Tier.T2
    assert world.forge.pr_escalated(pr)


def test_a_pr_the_bar_cannot_classify_stays_unclassified_and_unmerged(
    world: WatchWorld,
) -> None:
    """A diff that never reads leaves the PR waiting for the Bar; the poll goes on."""
    opened_without_the_bar(world)
    world.forge.fail_diff_reads()

    code, _ = world.watch(polls=2)

    [pr] = world.forge.pull_requests()
    assert code == 0
    assert world.forge.tier_of(pr) is None


def test_a_tier_is_never_lowered_by_a_reassessment_that_gives_a_lower_one(
    world: WatchWorld,
) -> None:
    """T1 whose new head the Bar would call T0 stays T1."""
    world.add_ticket(1)
    world.forge.script_diff(SOURCE)
    world.runner.script_verdict()
    world.watch()
    [pr] = world.forge.pull_requests()
    ref = PullRequestRef(repo=REPO, number=pr.number)
    world.forge.advance_base(REPO)
    world.forge.script_update_changes_diff(ref, DOCS)

    world.watch(polls=1)
    world.forge.run_ci(ref, True)
    world.watch(polls=3)

    assert world.forge.tier_of(pr) is Tier.T1


def test_a_tier_is_raised_by_a_reassessment_that_gives_a_higher_one(
    world: WatchWorld,
) -> None:
    """T0 whose new head touches a Protected path becomes T2."""
    world.add_ticket(1)
    world.forge.script_diff(DOCS)
    world.watch()
    [pr] = world.forge.pull_requests()
    ref = PullRequestRef(repo=REPO, number=pr.number)
    world.forge.advance_base(REPO)
    world.forge.script_update_changes_diff(ref, PROTECTED)

    world.watch(polls=1)
    world.forge.run_ci(ref, True)
    world.watch(polls=3)

    assert world.forge.tier_of(pr) is Tier.T2


def test_status_lists_an_unclassified_pr_as_awaiting_the_bar(world: WatchWorld) -> None:
    """`depot status --json` names the PR's Ticket in the awaiting-the-bar phase."""
    opened_without_the_bar(world)

    result = world.cli.invoke(
        app,
        ["status", "--json", "--config", str(world.config)],
        obj=world.services(),
    )

    phases = [row["phase"] for row in json.loads(result.output)["running"]]
    assert phases == ["awaiting the Bar"]


def test_export_reports_tier_null_for_an_unclassified_pr(world: WatchWorld) -> None:
    """The PR record carries no Tier, and says it was never marked."""
    opened_without_the_bar(world)

    result = world.cli.invoke(
        app,
        ["export", "--config", str(world.config), "--since", "2000-01-01"],
        obj=world.services(),
    )

    records = [json.loads(line) for line in result.output.splitlines()]
    [found] = [r for r in records if r["kind"] == "pull_request"]
    assert (found["tier"], found["tier_marked"]) == (None, False)
