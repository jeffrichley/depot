"""The Resolver: a conflict at update-branch is replayed onto main and judged again.

Driven through `depot watch` with FakeForge and FakeRunner. A scripted resolve's
force-push `lands` on the FakeForge as GitHub would see it. Tests read back the facts the
Forge holds (head, Tier, merged PRs, resolve count, what the runner was asked), never
label strings.
"""

from collections.abc import Callable
from datetime import datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner
from waystation import AgentExited, TimedOut

from depot.forge.base import FileChange, PullRequestRef, Sibling, Tier
from depot.resolver import MAX_RESOLVES
from watch_world import REPO, WatchWorld, make_watch_world

DOCS = FileChange(path="docs/a.md", additions=1, patch="@@\n+a")
SOURCE = FileChange(path="src/a.py", additions=2, patch="@@\n+x\n+y")
RESOLVED_SOURCE = FileChange(path="src/a.py", additions=2, patch="@@\n+x\n+z")
OTHER = FileChange(path="src/other.py", additions=1, patch="@@\n+o")


@pytest.fixture
def world(cli: CliRunner, clock: Callable[[], datetime], tmp_path: Path) -> WatchWorld:
    return make_watch_world(cli, clock, tmp_path)


def open_pr(world: WatchWorld, diff: FileChange) -> PullRequestRef:
    """A ready Ticket run to a Bar-stamped PR, the lane not yet polled."""
    world.add_ticket(1)
    world.forge.script_diff(diff)
    if diff is SOURCE:
        world.runner.script_verdict()
    world.watch()
    return PullRequestRef(repo=REPO, number=world.forge.pull_requests()[-1].number)


def conflict(world: WatchWorld, pr: PullRequestRef) -> None:
    world.forge.advance_base(REPO)
    world.forge.script_conflict(pr)


def lands(
    world: WatchWorld, pr: PullRequestRef, *files: FileChange
) -> Callable[[], None]:
    return lambda: world.forge.land_resolution(pr, "resolved-head", *files)


def test_a_conflicting_head_is_resolved_and_merges_through_the_lane(
    world: WatchWorld,
) -> None:
    """A forced conflict gets a Resolver run; the resolved head goes on to merge."""
    pr = open_pr(world, DOCS)
    conflict(world, pr)
    world.runner.script_resolve(lands=lands(world, pr))

    world.watch(polls=1)  # the conflict, the resolve, the force-push
    world.forge.run_ci(pr, True)
    world.watch(polls=2)  # the Bar judged the new head, so it merges

    assert world.forge.merged_prs(REPO) == [pr.number]
    assert world.forge.is_marked_resolved(pr)
    assert world.forge.resolve_count(pr) == 1


def test_a_resolve_changes_nothing_about_the_pr_itself(world: WatchWorld) -> None:
    """The PR number, its body (`Closes #n`) and the Ticket's open PR are the same."""
    pr = open_pr(world, DOCS)
    [opened] = world.forge.pull_requests()
    body = world.forge.pr_body(opened)
    conflict(world, pr)
    world.runner.script_resolve(lands=lands(world, pr))

    world.watch(polls=1)

    assert world.forge.pull_requests() == [opened]
    assert world.forge.find_open_pr(REPO, 1) == opened
    assert world.forge.pr_body(opened) == body
    assert not world.forge.pr_escalated(opened)
    [push] = world.runner.force_pushes
    assert push.branch == opened.branch  # the same branch, forced
    assert push.expect_sha == "head-" + str(pr.number)  # leased to the old head


def test_the_resolver_is_told_the_ticket_the_brief_and_the_merged_siblings(
    world: WatchWorld,
) -> None:
    """Its prompt carries the Ticket, the newest Agent Brief and the likely culprits."""
    pr = open_pr(world, DOCS)
    world.forge.set_ticket_context(REPO, 1, brief="## Agent Brief\nDo the thing.")
    world.forge.script_siblings(pr, Sibling(number=77, title="Rename the widget"))
    conflict(world, pr)
    world.runner.script_resolve(lands=lands(world, pr))

    world.watch(polls=1)

    [request] = world.runner.resolve_requests
    assert request.head_sha == "head-" + str(pr.number)
    for fact in ("Ticket 1", "Do the thing.", "#77: Rename the widget"):
        assert fact in request.prompt
    assert request.setup == "uv sync"


def test_a_resolve_that_touches_files_outside_the_original_diff_is_t2(
    world: WatchWorld,
) -> None:
    """The Resolver may not sneak in new changes: an extra file sends the PR to Jeff."""
    pr = open_pr(world, DOCS)
    conflict(world, pr)
    world.runner.script_resolve(lands=lands(world, pr, DOCS, OTHER))

    world.watch(polls=1)

    [opened] = world.forge.pull_requests()
    assert world.forge.tier_of(opened) is Tier.T2
    assert world.forge.pr_escalated(opened)
    assert not world.forge.waits_for_merge_lane(opened)
    assert "src/other.py" in world.forge.why_of(opened)
    assert world.forge.mentions(REPO) == [f"pr#{opened.number}"]  # the Resolver gave up


def test_a_resolve_inside_the_original_diff_is_judged_by_the_bar_again(
    world: WatchWorld,
) -> None:
    """A changed own diff is a new head the Bar has not seen: the Assessor runs again."""
    pr = open_pr(world, SOURCE)
    assert len(world.runner.assess_requests) == 1
    conflict(world, pr)
    world.runner.script_verdict()
    world.runner.script_resolve(lands=lands(world, pr, RESOLVED_SOURCE))

    world.watch(polls=1)  # the resolve, then the Bar on the head it pushed

    assert len(world.runner.assess_requests) == 2
    assert world.forge.merged_prs(REPO) == []


def test_a_resolved_head_with_an_identical_own_diff_is_still_judged_by_the_bar(
    world: WatchWorld,
) -> None:
    """A resolve is never re-stamped: the Assessor runs on the head the Resolver made."""
    pr = open_pr(world, SOURCE)
    assert len(world.runner.assess_requests) == 1
    conflict(world, pr)
    world.runner.script_verdict()
    world.runner.script_resolve(lands=lands(world, pr))

    world.watch(polls=1)

    assert len(world.runner.assess_requests) == 2


def test_a_third_conflict_escalates_without_a_run(world: WatchWorld) -> None:
    """At most two resolves per PR, counted from the resolver comments."""
    pr = open_pr(world, DOCS)
    for run in range(MAX_RESOLVES):
        world.forge.record_resolve(pr, f"earlier{run}")
    conflict(world, pr)

    world.watch(polls=1)

    [opened] = world.forge.pull_requests()
    assert world.forge.tier_of(opened) is Tier.T2
    assert world.forge.pr_escalated(opened)
    assert world.runner.resolve_requests == []


def test_each_resolve_is_counted_when_it_starts(world: WatchWorld) -> None:
    """The comment is written as the run begins, so even a failed run uses a resolve."""
    pr = open_pr(world, DOCS)
    conflict(world, pr)
    world.runner.script_resolve_failure()

    world.watch(polls=1)

    assert len(world.forge.resolve_run_ids(pr)) == 1
    assert not world.forge.is_marked_resolved(pr)


@pytest.mark.parametrize(
    "script",
    [
        lambda runner: runner.script_resolve_failure(),
        lambda runner: runner.script_resolve_failure(
            "agent", TimedOut(bound="agent_wall", limit=1.0, elapsed=2.0)
        ),
        lambda runner: runner.script_resolve_failure(
            "agent", AgentExited(exit_code=1, stdout_tail="", stderr_tail="")
        ),
        lambda runner: runner.script_resolve(commits=0),
        lambda runner: runner.script_resolve_unavailable("no sandbox image"),
    ],
    ids=["failed", "timed-out", "agent-exit", "no-series", "cannot-start"],
)
def test_a_resolver_that_fails_or_replays_nothing_escalates(
    world: WatchWorld, script: Callable[[object], None]
) -> None:
    """Failure or no series: the PR goes to Jeff and nothing is pushed."""
    pr = open_pr(world, DOCS)
    conflict(world, pr)
    script(world.runner)

    world.watch(polls=1)

    [opened] = world.forge.pull_requests()
    assert world.forge.tier_of(opened) is Tier.T2
    assert world.forge.pr_escalated(opened)
    assert world.runner.force_pushes == []


def test_a_branch_that_does_not_show_the_pushed_head_escalates(
    world: WatchWorld,
) -> None:
    """If GitHub does not show the head that was pushed, nothing is trusted: T2."""
    pr = open_pr(world, DOCS)
    conflict(world, pr)
    world.runner.script_resolve(head="somewhere-else")

    world.watch(polls=1)

    [opened] = world.forge.pull_requests()
    assert world.forge.tier_of(opened) is Tier.T2


def test_a_resolver_whose_agent_exited_non_zero_escalates_without_pushing(
    world: WatchWorld,
) -> None:
    """A run waystation returned as a success but whose agent exited -1 is no resolve."""
    pr = open_pr(world, DOCS)
    conflict(world, pr)
    world.runner.script_resolve(agent_exit_code=-1, summary="Half done.")

    world.watch(polls=1)

    [opened] = world.forge.pull_requests()
    assert world.forge.tier_of(opened) is Tier.T2
    assert "exited -1" in world.forge.why_of(opened)
    assert "Half done." in world.forge.why_of(opened)
    assert world.runner.force_pushes == []
    assert not world.forge.is_marked_resolved(pr)


def test_a_resolve_that_edits_ci_and_cannot_be_reviewed_escalates_with_the_patch(
    world: WatchWorld,
) -> None:
    """No usable review: the PR goes to Jeff naming the workflow, patch attached."""
    pr = open_pr(world, DOCS)
    conflict(world, pr)
    world.runner.script_assess_unavailable("no image")
    world.runner.script_resolve(changed=("docs/a.md", ".github/workflows/ci.yml"))

    world.watch(polls=1)

    [opened] = world.forge.pull_requests()
    assert world.forge.tier_of(opened) is Tier.T2
    assert "`.github/workflows/ci.yml`" in world.forge.why_of(opened)
    assert "+++ b/.github/workflows/ci.yml" in world.forge.why_of(opened)
    assert world.runner.force_pushes == []
    assert not world.forge.is_marked_resolved(pr)


def test_a_resolve_patch_too_big_for_a_comment_is_attached_whole(
    world: WatchWorld,
) -> None:
    """The comment is cut; the full patch is a saved file whose path it names."""
    pr = open_pr(world, DOCS)
    conflict(world, pr)
    world.runner.script_push_refused_for_workflows()
    world.runner.script_resolve(
        changed=(".github/workflows/ci.yml",), patch_lines=20_000
    )

    world.watch(polls=1)

    [opened] = world.forge.pull_requests()
    why = world.forge.why_of(opened)
    assert len(why) < 70_000
    assert "/host/patches/" in why
    [saved] = world.runner.saved_patches.values()
    assert "+line 19999" in saved
    assert "+line 19999" not in why


def test_a_resolver_escalation_names_the_runs_transcript(world: WatchWorld) -> None:
    """A Resolver run that gave up leaves its transcript path in the T2 reason."""
    pr = open_pr(world, DOCS)
    conflict(world, pr)
    world.runner.script_resolve_failure()

    world.watch(polls=1)

    [opened] = world.forge.pull_requests()
    [request] = world.runner.resolve_requests
    run_id = f"res{world.runner._runs:05d}"  # noqa: SLF001 - the fake's own counter
    assert world.runner.transcript_path(REPO, run_id) in world.forge.why_of(opened)
    assert request.pr_number == pr.number
