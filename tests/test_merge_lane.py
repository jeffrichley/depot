"""The Merge lane: T0/T1 PRs merge one at a time, only at the SHA the Bar classified.

Driven through `depot watch` with FakeForge and FakeRunner. Tests read back the facts
the Forge holds (merged PRs, the head, Tiers, Ticket states, what the Assessor was
asked), never label strings.
"""

import json
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from depot.cli import app
from depot.config import HostConfig
from depot.forge.base import (
    Classification,
    FileChange,
    PullRequestDiff,
    PullRequestRef,
    TicketState,
    Tier,
)
from depot.lane import MergeLane, Stamp, escalate_conflict, stamp_needed
from watch_world import REPO, WatchWorld, make_watch_world

DOCS = FileChange(path="docs/a.md", additions=1, patch="@@\n+a")
SOURCE = FileChange(path="src/a.py", additions=2, patch="@@\n+x\n+y")
PROTECTED = FileChange(path="justfile", additions=1, patch="@@\n+x")
CHANGED = FileChange(path="src/a.py", additions=3, patch="@@\n+x\n+y\n+z")


@pytest.fixture
def world(cli: CliRunner, clock: Callable[[], datetime], tmp_path: Path) -> WatchWorld:
    return make_watch_world(cli, clock, tmp_path)


def open_prs(world: WatchWorld, *diffs: FileChange) -> list[PullRequestRef]:
    """One ready Ticket per diff, each run to a Bar-stamped PR (the lane is not polled)."""
    refs: list[PullRequestRef] = []
    for number, diff in enumerate(diffs, start=1):
        world.add_ticket(number)
        world.forge.script_diff(diff)
        if diff is SOURCE:
            world.runner.script_verdict()
        world.watch()
        refs.append(
            PullRequestRef(repo=REPO, number=world.forge.pull_requests()[-1].number)
        )
    return refs


def lane(world: WatchWorld, *actions: Callable[[], None], polls: int) -> None:
    world.wake.actions = list(actions)
    world.watch(polls)


def test_t0_and_t1_prs_merge_one_after_the_other_oldest_first(
    world: WatchWorld,
) -> None:
    """A T0 then a T1, both green: each merges at its own poll, the older first."""
    first, second = open_prs(world, DOCS, SOURCE)
    world.forge.run_ci(first, True)
    world.forge.run_ci(second, True)

    world.watch(polls=1)
    assert world.forge.merged_prs(REPO) == [first.number]

    world.watch(polls=1)
    assert world.forge.merged_prs(REPO) == [first.number, second.number]


def test_a_pr_merges_only_at_the_sha_it_was_classified_at(world: WatchWorld) -> None:
    """Merged at the head the Bar judged; a head pushed after it never merges unseen."""
    [pr] = open_prs(world, DOCS)
    classified = world.forge.head_sha(pr)

    world.watch(polls=2)  # promoted, check unfinished: nothing merged yet
    assert world.forge.merged_prs(REPO) == []
    world.forge.run_ci(pr, True)
    world.forge.push(pr, "sneaked-in")  # head moves after the check, before the lane
    world.forge.run_ci(pr, True)
    world.watch(polls=1)

    assert classified != world.forge.head_sha(pr)
    assert (
        world.forge.merged_prs(REPO) == []
    )  # a pushed head is classified first, never merged unseen


def test_a_paused_repo_never_merges_its_green_head(world: WatchWorld) -> None:
    """Pause stops the lane itself: a green classified head stays unmerged."""
    [pr] = open_prs(world, DOCS)
    world.watch(polls=2)  # promoted, check unfinished
    world.forge.run_ci(pr, True)
    world.forge.record_strike(REPO, world.forge.add_merged_pr(REPO, 90), "strike")

    world.watch(polls=3)

    assert world.forge.merged_prs(REPO) == []


def test_nothing_else_merges_while_the_head_is_in_flight(world: WatchWorld) -> None:
    """Only the head is promoted; a green sibling waits behind a pending head."""
    first, second = open_prs(world, DOCS, DOCS)
    world.forge.run_ci(second, True)  # the younger is green, the head still pending

    world.watch(polls=3)

    assert world.forge.merged_prs(REPO) == []
    [head] = [p for p in world.forge.pull_requests() if world.forge.is_lane_head(p)]
    assert head.number == first.number


def test_a_restart_mid_merge_resumes_the_same_head(world: WatchWorld) -> None:
    """The head is rebuilt from GitHub: a fresh daemon keeps it, a green sibling waits."""
    first, second = open_prs(world, DOCS, DOCS)  # the second poll promoted the first
    world.forge.run_ci(second, True)

    world.watch(polls=1)  # a new daemon: nothing in memory
    assert world.forge.merged_prs(REPO) == []
    world.forge.run_ci(first, True)
    world.watch(polls=1)

    assert world.forge.merged_prs(REPO) == [first.number]


def test_a_head_behind_its_base_is_updated_and_restamped_when_its_diff_is_unchanged(
    world: WatchWorld,
) -> None:
    """Update-branch, green again, same own diff: the Tier carries over, no new Assessor run."""
    [pr] = open_prs(world, SOURCE)
    world.forge.advance_base(REPO)
    old_head = world.forge.head_sha(pr)

    world.watch(polls=1)  # promoted and updated
    world.forge.run_ci(pr, True)
    world.watch(polls=3)  # restamped, then merged

    assert world.forge.head_sha(pr) != old_head
    assert world.forge.merged_prs(REPO) == [pr.number]
    assert len(world.runner.assess_requests) == 1


def test_a_head_whose_own_diff_changed_after_update_is_assessed_again(
    world: WatchWorld,
) -> None:
    """Update-branch changes the PR's own diff: the Assessor runs on the new head."""
    [pr] = open_prs(world, SOURCE)
    world.forge.advance_base(REPO)
    world.forge.script_update_changes_diff(pr, CHANGED)
    world.runner.script_verdict()

    world.watch(polls=1)
    world.forge.run_ci(pr, True)
    world.watch(polls=3)

    assert len(world.runner.assess_requests) == 2
    assert world.runner.assess_requests[1].head_sha == world.forge.head_sha(pr)
    assert world.forge.merged_prs(REPO) == [pr.number]


def test_a_reassessment_that_says_t2_takes_the_pr_out_of_the_lane(
    world: WatchWorld,
) -> None:
    """The new head fails the Assessor: Tier T2, escalated, never merged."""
    [pr] = open_prs(world, SOURCE)
    world.forge.advance_base(REPO)
    world.forge.script_update_changes_diff(pr, CHANGED)
    world.runner.script_verdict({"scope_creep": "major"})

    world.watch(polls=1)
    world.forge.run_ci(pr, True)
    world.watch(polls=3)

    [opened] = world.forge.pull_requests()
    assert world.forge.tier_of(opened) is Tier.T2
    assert world.forge.pr_escalated(opened)
    assert world.forge.merged_prs(REPO) == []


def test_a_conflict_goes_to_the_lanes_conflict_handler(world: WatchWorld) -> None:
    """The seam: with the escalating handler, a conflicting head goes to Jeff as T2."""
    [pr] = open_prs(world, DOCS)
    world.forge.advance_base(REPO)
    world.forge.script_conflict(pr)
    [queued] = world.forge.lane_queue(REPO)

    MergeLane(
        world.forge,
        world.runner,
        HostConfig(repos=(REPO,)),
        on_conflict=escalate_conflict,
    ).advance(queued)

    [opened] = world.forge.pull_requests()
    assert world.forge.tier_of(opened) is Tier.T2
    assert world.forge.pr_escalated(opened)
    assert not world.forge.waits_for_merge_lane(opened)
    assert world.runner.resolve_requests == []
    assert world.forge.mentions(REPO) == [f"pr#{opened.number}"]


def test_a_head_whose_required_check_fails_is_escalated(world: WatchWorld) -> None:
    """A red check on the head cannot merge, so it does not block the lane forever."""
    first, second = open_prs(world, DOCS, DOCS)
    world.forge.run_ci(first, False)
    world.forge.run_ci(second, True)

    world.watch(polls=2)

    escalated = [p for p in world.forge.pull_requests() if world.forge.pr_escalated(p)]
    assert [p.number for p in escalated] == [first.number]
    assert world.forge.merged_prs(REPO) == [second.number]


def test_a_t2_pr_is_never_updated_or_merged(world: WatchWorld) -> None:
    """T2 never enters the lane, however green or behind it is."""
    [pr] = open_prs(world, PROTECTED)
    world.forge.advance_base(REPO)
    world.forge.run_ci(pr, True)

    world.watch(polls=3)

    assert world.forge.times_updated(pr) == 0
    assert world.forge.merged_prs(REPO) == []
    assert world.forge.merged_prs(REPO) == []


def test_the_lane_head_takes_the_free_slot_ahead_of_a_new_ticket(
    world: WatchWorld,
) -> None:
    """With one slot, the waiting PR becomes head and the new Ticket waits its turn."""
    world.write_config(f'repos = ["{REPO}"]\nmax_concurrency = 1\n')
    [pr] = open_prs(world, DOCS)
    world.add_ticket(9)

    world.watch(polls=2)  # the head is promoted, its check unfinished
    assert world.state(9) is TicketState.UNCLAIMED

    world.forge.run_ci(pr, True)
    world.watch(polls=2)  # it merges and frees the slot

    assert world.forge.merged_prs(REPO) == [pr.number]
    assert world.state(9) is TicketState.IN_REVIEW


def plan_json(world: WatchWorld) -> dict[str, Any]:
    result = world.cli.invoke(
        app,
        ["plan", "--config", str(world.config), "--json"],
        obj=world.services(),
    )
    assert result.exit_code == 0, result.output
    data: dict[str, Any] = json.loads(result.output)
    return data


def test_the_plan_counts_the_lane_head_as_a_taken_slot(world: WatchWorld) -> None:
    """`depot plan` shows what the poll would do: the lane head holds its slot."""
    world.write_config(f'repos = ["{REPO}"]\nmax_concurrency = 1\n')
    [pr] = open_prs(world, DOCS)
    world.forge.mark_merging(pr)
    world.add_ticket(9)

    data = plan_json(world)

    assert data["claims"] == []
    assert data["free_slots"] == 0


def test_the_plan_skips_a_repo_whose_gate_is_unsound(world: WatchWorld) -> None:
    """`depot plan` applies the Gate check the daemon applies before it claims."""
    world.forge.add_repo(REPO, depot_toml="", gate_problems=("strict checks are off",))
    world.add_ticket(9)

    data = plan_json(world)

    assert data["claims"] == []
    assert [s["repo"] for s in data["repos_skipped"]] == [REPO]
    assert "strict checks are off" in data["repos_skipped"][0]["detail"]


def test_a_repo_with_an_unsound_gate_is_never_merged(world: WatchWorld) -> None:
    """The lane works only repos whose Gate verified clean."""
    [pr] = open_prs(world, DOCS)
    world.forge.run_ci(pr, True)
    world.forge.add_repo(REPO, depot_toml="", gate_problems=("strict checks are off",))

    world.watch(polls=2)

    assert world.forge.merged_prs(REPO) == []


@pytest.mark.parametrize(
    "toml",
    ["auto_merge = false\n", None, "auto_merge = ["],
    ids=["observe mode on", "depot.toml missing", "depot.toml invalid"],
)
def test_a_queued_pr_leaves_the_lane_when_depot_toml_stops_allowing_auto_merge(
    world: WatchWorld, toml: str | None
) -> None:
    """Observe mode (or a missing or broken depot.toml) set after the Bar stamped a PR
    still stops it: the lane reads the default branch again and sends it to Jeff."""
    [pr] = open_prs(world, DOCS)
    world.forge.run_ci(pr, True)
    world.forge.add_repo(REPO, depot_toml=toml)

    world.watch(polls=3)

    assert world.forge.merged_prs(REPO) == []
    assert world.forge.pr_escalated(pr)
    assert world.forge.merged_prs(REPO) == []


def test_observe_mode_keeps_the_real_tier_and_merges_nothing(
    world: WatchWorld,
) -> None:
    """`auto_merge = false` holds the merge, not the tier: T0 and T1 stay labelled so."""
    world.forge.add_repo(REPO, depot_toml="auto_merge = false\n")
    first, second = open_prs(world, DOCS, SOURCE)
    world.forge.run_ci(first, True)
    world.forge.run_ci(second, True)

    world.watch(polls=4)

    tiers = [world.forge.tier_of(p) for p in world.forge.pull_requests()]
    assert tiers == [Tier.T0, Tier.T1]
    assert world.forge.merged_prs(REPO) == []


def test_observe_mode_set_after_the_stamp_holds_a_queued_pr_at_its_tier(
    world: WatchWorld,
) -> None:
    """Brake on after a T0 was stamped: it is held for Jeff, still T0, never merged."""
    [pr] = open_prs(world, DOCS)
    world.forge.run_ci(pr, True)
    world.forge.add_repo(REPO, depot_toml="auto_merge = false\n")

    world.watch(polls=3)

    assert world.forge.tier_of(world.forge.pull_requests()[0]) is Tier.T0
    assert world.forge.pr_escalated(pr)
    assert world.forge.merged_prs(REPO) == []


def test_turning_auto_merge_on_leaves_held_prs_with_jeff_until_released(
    world: WatchWorld,
) -> None:
    """A PR held by observe mode stays held after the flip; removing its needs-jeff
    label releases it into the lane."""
    world.forge.add_repo(REPO, depot_toml="auto_merge = false\n")
    [pr] = open_prs(world, DOCS)
    world.forge.run_ci(pr, True)
    world.watch(polls=2)
    world.forge.add_repo(REPO, depot_toml="auto_merge = true\n")

    world.watch(polls=3)
    assert world.forge.merged_prs(REPO) == []

    world.forge.release_hold(pr)
    world.watch(polls=3)
    assert world.forge.merged_prs(REPO) == [pr.number]


# --- re-stamp vs re-assess is decided by diff identity (a pure unit) -----------------


def known(sha: str, digest: str) -> Classification:
    return Classification(tier=Tier.T1, head_sha=sha, diff_digest=digest)


def diff_at(sha: str, *files: FileChange) -> PullRequestDiff:
    return PullRequestDiff(head_sha=sha, files=files)


def test_the_same_head_needs_no_new_stamp() -> None:
    """Classified at this very head: it can merge as it is."""
    diff = diff_at("a", SOURCE)

    assert stamp_needed(known("a", diff.digest), diff) is Stamp.CURRENT


def test_a_new_head_with_a_byte_identical_own_diff_is_restamped() -> None:
    """The unchanged line of the rule: same own diff, new head: no Assessor run."""
    before = diff_at("a", SOURCE)

    assert (
        stamp_needed(known("a", before.digest), diff_at("b", SOURCE)) is Stamp.RESTAMP
    )


def test_a_new_head_with_any_difference_in_the_own_diff_is_reassessed() -> None:
    """A single changed byte in a patch is a different diff."""
    before = diff_at("a", SOURCE)
    edited = SOURCE.model_copy(update={"patch": SOURCE.patch + " "})

    assert (
        stamp_needed(known("a", before.digest), diff_at("b", edited)) is Stamp.REASSESS
    )


def test_a_pr_with_no_classification_on_record_is_reassessed() -> None:
    """Nothing to carry over: the Bar runs."""
    assert stamp_needed(None, diff_at("a", SOURCE)) is Stamp.REASSESS
