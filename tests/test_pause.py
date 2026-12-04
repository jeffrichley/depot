"""The Pause tripwire: one strike on an auto-merged PR stops auto-merge in the repo.

Driven through `depot watch` with FakeForge and FakeRunner. Tests read back the facts
the Forge holds (Pause issues, armed and merged PRs, Tiers), never label strings.
"""

from collections.abc import Callable
from datetime import datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

from depot.forge.base import FileChange, PullRequestRef, Tier
from watch_world import REPO, WatchWorld, make_watch_world

DOCS = FileChange(path="docs/a.md", additions=1, patch="@@\n+a")
REVERT = "https://fake.example/jeffrichley/proving/commit/abc"


@pytest.fixture
def world(cli: CliRunner, clock: Callable[[], datetime], tmp_path: Path) -> WatchWorld:
    return make_watch_world(cli, clock, tmp_path)


def strike(world: WatchWorld, number: int, tier: Tier = Tier.T1) -> PullRequestRef:
    """A merged Depot PR of `tier` that is then reverted."""
    pr = world.forge.add_merged_pr(REPO, number, tier=tier)
    world.forge.revert(pr, REVERT)
    return pr


def lane_pr(world: WatchWorld, number: int) -> PullRequestRef:
    """A docs-only Ticket run to a T0 PR waiting in the Merge lane."""
    world.add_ticket(number)
    world.forge.script_diff(DOCS)
    world.watch()
    return PullRequestRef(repo=REPO, number=world.forge.pull_requests()[-1].number)


def test_a_revert_of_a_t1_pr_pauses_the_repo_and_disarms_an_armed_pr(
    world: WatchWorld,
) -> None:
    """The strike opens one Pause issue and takes auto-merge off the armed PR."""
    pr = lane_pr(world, 1)
    world.watch()  # promoted to the lane head
    world.forge.arm_merge(pr, world.forge.head_sha(pr))
    assert world.forge.is_armed(pr)
    strike(world, 50)

    world.watch()

    assert world.forge.pause_issue(REPO) is not None
    assert not world.forge.is_armed(pr)


def test_an_incident_on_a_t0_pr_pauses_the_repo(world: WatchWorld) -> None:
    """Jeff's hand-marked Incident on a docs-only merge is a strike too."""
    pr = world.forge.add_merged_pr(REPO, 51, tier=Tier.T0)
    world.forge.mark_incident(pr)

    world.watch()

    assert world.forge.pause_issue(REPO) is not None


def test_a_second_strike_comments_on_the_same_issue(world: WatchWorld) -> None:
    """Another strike while Paused is named on the open issue, not a second issue."""
    first, second = strike(world, 50), strike(world, 51)

    world.watch(polls=2)

    assert world.forge.pause_issues_opened(REPO) == 1
    assert world.forge.pause_strikes(REPO) == [first, second]


def test_repeat_polls_record_a_strike_once(world: WatchWorld) -> None:
    """The issue is the cursor: three polls leave the strike named once."""
    pr = strike(world, 50)

    world.watch(polls=3)

    assert world.forge.pause_strikes(REPO) == [pr]


def test_a_revert_of_a_t2_pr_counts_but_does_not_pause(world: WatchWorld) -> None:
    """A T2 merge was Jeff's: the revert is marked and counted, the repo stays live."""
    pr = strike(world, 50, tier=Tier.T2)

    world.watch()

    assert world.forge.is_marked_reverted(pr)
    assert world.forge.pause_issue(REPO) is None


def test_closing_the_issue_resumes_auto_merge_next_poll(world: WatchWorld) -> None:
    """Closing clears the Pause; the strike it names does not pause the repo again."""
    pr = lane_pr(world, 1)
    strike(world, 50)
    world.watch()
    url = world.forge.pause_issue(REPO)
    assert url is not None
    world.forge.run_ci(pr, True)
    world.watch(polls=2)
    assert world.forge.merged_prs(REPO) == []  # the lane is stopped

    world.forge.close_issue(url)
    world.watch(polls=2)

    assert world.forge.pause_issue(REPO) is None
    assert world.forge.merged_prs(REPO) == [pr.number]
    assert world.forge.pause_issues_opened(REPO) == 1


def test_a_strike_after_the_clear_pauses_again(world: WatchWorld) -> None:
    """A new strike after Jeff cleared the Pause opens a fresh issue."""
    strike(world, 50)
    world.watch()
    url = world.forge.pause_issue(REPO)
    assert url is not None
    world.forge.close_issue(url)
    strike(world, 51)

    world.watch()

    assert world.forge.pause_issue(REPO) is not None
    assert world.forge.pause_issues_opened(REPO) == 2


def test_a_new_pr_is_t2_citing_the_pause(world: WatchWorld) -> None:
    """While Paused a docs-only PR that would be T0 is T2, with the Pause in its why."""
    strike(world, 50)
    world.watch()
    world.add_ticket(1)
    world.forge.script_diff(DOCS)

    world.watch()

    pr = world.forge.pull_requests()[-1]
    assert world.forge.tier_of(pr) is Tier.T2
    assert "Paused" in world.forge.why_of(pr)


def test_claims_and_runs_continue_while_paused(world: WatchWorld) -> None:
    """A Paused repo still claims Tickets and opens their PRs."""
    strike(world, 50)
    world.watch()
    world.add_ticket(1)

    world.watch()

    assert world.forge.pull_requests() != []


def test_a_repo_that_cannot_be_checked_does_not_hide_the_others(
    world: WatchWorld,
) -> None:
    """A Forge error on one repo is logged and the next repo is still checked."""

    def app_uninstalled_and_struck() -> None:
        strike(world, 50)
        world.write_config(f'repos = ["jeffrichley/no-app", "{REPO}"]\n')

    world.wake.actions.append(app_uninstalled_and_struck)

    world.watch(polls=2)

    assert world.forge.pause_issue(REPO) is not None
