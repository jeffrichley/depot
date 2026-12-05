"""A change to CI workflows is reviewed by the Assessor before any workflow runs.

A Ticket run or a Resolver run whose series edits `.github/workflows/**` pushes it to a
branch with no PR, and the Assessor judges it there; only a cleared change gets its PR
(or its force-push). Driven through the CLI with FakeForge and FakeRunner. The runner
here also notes how many PRs existed whenever the Assessor ran, which is the ordering
the whole feature is for.
"""

from collections.abc import Callable
from datetime import datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

from depot.forge.base import FileChange, ForgeError, PullRequest, PullRequestRef, Tier
from depot.forge.fake import FakeForge
from depot.hoststate import MemoryHostState
from depot.runner.base import AssessReport, AssessRequest
from depot.runner.fake import FakeRunner
from dispatch_world import REPO, World
from watch_world import WatchWorld, make_watch_world

NIGHTLY = ".github/workflows/nightly.yml"
WORKFLOW = FileChange(path=NIGHTLY, additions=3, patch="@@\n+on: schedule")
CLEARED = {"ci_integrity": "preserved", "summary": "Adds a pinned nightly job."}
FLAGGED = {
    "ci_integrity": "weakened",
    "summary": "Removes the `check` job.",
    "findings": [{"severity": "blocker", "file": NIGHTLY, "text": "check job removed"}],
}


class SpyRunner(FakeRunner):
    """A FakeRunner that notes how many PRs existed each time the Assessor ran."""

    def __init__(self, forge: FakeForge) -> None:
        super().__init__()
        self.forge = forge
        self.prs_at_assess: list[int] = []

    def assess(self, request: AssessRequest) -> AssessReport:
        self.prs_at_assess.append(len(self.forge.pull_requests()))
        return super().assess(request)


@pytest.fixture
def world(cli: CliRunner, clock: Callable[[], datetime], tmp_path: Path) -> World:
    forge = FakeForge(clock)
    forge.add_repo(REPO, depot_toml="")
    forge.add_issue(REPO, 5, title="Add a nightly job", body="Run a nightly job.")
    config = tmp_path / "host.toml"
    config.write_text(f'repos = ["{REPO}"]\n')
    return World(cli, forge, SpyRunner(forge), config, MemoryHostState(), clock)


def spy(world: World | WatchWorld) -> SpyRunner:
    assert isinstance(world.runner, SpyRunner)
    return world.runner


def workflow_series(world: World) -> None:
    """The next Ticket run's series adds the nightly workflow."""
    world.forge.script_diff(WORKFLOW)
    world.runner.script_success(changed=(NIGHTLY,))


def test_a_cleared_workflow_change_gets_its_pr_and_is_t1_eligible(world: World) -> None:
    """The review runs on the pushed branch with no PR open; then the PR opens and is T1."""
    workflow_series(world)
    world.runner.script_verdict(CLEARED)  # the pre-PR review
    world.runner.script_verdict(CLEARED)  # the Bar, on the opened PR

    world.run()

    [opened] = world.forge.pull_requests()
    assert world.forge.tier_of(opened) is Tier.T1
    assert spy(world).prs_at_assess == [0, 1]
    review, bar = world.runner.assess_requests
    assert (review.branch, review.pr_number) == (opened.branch, None)
    assert (bar.branch, bar.pr_number) == (None, opened.number)
    assert [p.branch for p in world.runner.pushes] == [opened.branch]
    assert world.runner.deleted_branches == []
    assert world.runner.dropped_series == [
        "run00001"
    ]  # PR open: the host ref has no use


def test_a_series_that_only_changes_a_local_action_is_reviewed_before_its_pr(
    world: World,
) -> None:
    """A workflow runs its PR's version of a local action, so it is reviewed like one."""
    action = ".github/actions/setup/action.yml"
    world.forge.script_diff(FileChange(path=action, additions=3, patch="@@\n+runs"))
    world.runner.script_success(changed=(action,))
    world.runner.script_verdict(FLAGGED)

    world.run()

    reason = world.forge.escalation_reason(REPO, 5) or ""
    assert world.forge.pull_requests() == []
    assert len(world.runner.deleted_branches) == 1
    assert world.runner.assess_requests[0].branch is not None
    assert f"+++ b/{action}" in reason


def test_a_cleared_local_action_change_gets_its_pr(world: World) -> None:
    """Cleared, an actions-only series opens its PR like a workflow change."""
    action = ".github/actions/setup/action.yml"
    world.forge.script_diff(FileChange(path=action, additions=3, patch="@@\n+runs"))
    world.runner.script_success(changed=(action,))
    world.runner.script_verdict(CLEARED)
    world.runner.script_verdict(CLEARED)

    world.run()

    [opened] = world.forge.pull_requests()
    assert world.forge.tier_of(opened) is Tier.T1


def test_the_review_is_told_no_pr_or_ci_exists_yet_and_sees_the_workflow_diff(
    world: World,
) -> None:
    """Its prompt carries the workflow patch and says no workflow has run on the head."""
    workflow_series(world)
    world.runner.script_verdict(CLEARED)
    world.runner.script_verdict(CLEARED)

    world.run()

    review = world.runner.assess_requests[0]
    assert "no pull request is open" in review.prompt
    assert f"### {NIGHTLY}" in review.prompt
    assert "<ci-integrity>" in review.prompt  # the Playbook's CI integrity section


def test_a_pr_that_fails_to_open_after_a_cleared_review_keeps_the_series(
    cli: CliRunner, clock: Callable[[], datetime], tmp_path: Path
) -> None:
    """The series is dropped from the host clone only once its PR is open."""

    class NoPr(FakeForge):
        def open_pr(self, *args: object, **kwargs: object) -> PullRequest:
            raise ForgeError("GitHub is down")

    forge = NoPr(clock)
    forge.add_repo(REPO, depot_toml="")
    forge.add_issue(REPO, 5, title="Add a nightly job", body="Run a nightly job.")
    config = tmp_path / "host.toml"
    config.write_text(f'repos = ["{REPO}"]\n')
    world = World(cli, forge, SpyRunner(forge), config, MemoryHostState(), clock)
    workflow_series(world)
    world.runner.script_verdict(CLEARED)

    world.run()

    assert "GitHub is down" in (forge.escalation_reason(REPO, 5) or "")
    assert world.runner.dropped_series == []


def test_a_review_that_blows_up_is_not_a_clearance(world: World) -> None:
    """Whatever goes wrong inside the review, the branch comes down and Jeff gets it."""
    workflow_series(world)
    world.runner.script_assess_crash(ValueError("surprise"))

    world.run()

    assert world.forge.pull_requests() == []
    assert len(world.runner.deleted_branches) == 1
    assert "surprise" in (world.forge.escalation_reason(REPO, 5) or "")


def test_a_change_that_weakens_the_gate_gets_no_pr_and_its_branch_is_deleted(
    world: World,
) -> None:
    """Flagged: nothing is left on GitHub; Jeff gets the reasons and the patch."""
    workflow_series(world)
    world.runner.script_verdict(FLAGGED)

    code, _ = world.run()

    reason = world.forge.escalation_reason(REPO, 5) or ""
    [pushed] = world.runner.pushes
    assert code == 1
    assert world.forge.pull_requests() == []
    assert world.runner.deleted_branches == [pushed.branch]
    assert world.runner.dropped_series == []  # the series stays in the host clone
    assert "Removes the `check` job" in reason
    assert "ci_integrity is weakened" in reason
    assert f"+++ b/{NIGHTLY}" in reason
    assert "waystation/run00001" in reason


@pytest.mark.parametrize(
    "verdict",
    [
        {"ci_integrity": "not_touched"},  # it did not review the change it was given
        {**CLEARED, "escalate": True, "escalate_reason": "unsure"},
        {**CLEARED, "head_sha": "stale"},
    ],
)
def test_a_verdict_that_does_not_say_preserved_is_not_a_clearance(
    world: World, verdict: dict[str, object]
) -> None:
    """Only `preserved`, calm, and for the pushed head clears; anything else is flagged."""
    workflow_series(world)
    world.runner.script_verdict(verdict)
    world.runner.script_verdict(verdict)  # the retry a stale head gets

    world.run()

    assert world.forge.pull_requests() == []
    assert len(world.runner.deleted_branches) == 1


def test_an_assessor_that_cannot_judge_the_change_holds_it_back(world: World) -> None:
    """No usable verdict fails closed: no PR, branch deleted, escalated with the patch."""
    workflow_series(world)
    world.runner.script_assess_unavailable("no image")

    world.run()

    reason = world.forge.escalation_reason(REPO, 5) or ""
    assert world.forge.pull_requests() == []
    assert len(world.runner.deleted_branches) == 1
    assert "no image" in reason
    assert f"+++ b/{NIGHTLY}" in reason


def test_a_failed_branch_delete_is_named_so_jeff_can_remove_it(world: World) -> None:
    """A flagged branch that could not be deleted stays a loose end; the reason says so."""
    workflow_series(world)
    world.runner.script_verdict(FLAGGED)
    world.runner.script_delete_failure("boom")

    world.run()

    assert "deleting the pushed branch" in (
        world.forge.escalation_reason(REPO, 5) or ""
    )


def test_a_series_with_no_workflow_change_is_not_reviewed_before_its_pr(
    world: World,
) -> None:
    """The review is for workflow changes only: other series push and open as before."""
    world.forge.script_diff(FileChange(path="src/app.py", additions=1, patch="@@\n+x"))
    world.runner.script_success(changed=("src/app.py",))
    world.runner.script_verdict()

    world.run()

    [opened] = world.forge.pull_requests()
    assert spy(world).prs_at_assess == [1]  # the Bar's run alone
    assert world.runner.assess_requests[0].branch is None
    assert world.forge.tier_of(opened) is Tier.T1


def test_a_workflow_change_the_bar_sees_as_not_touched_is_t2(world: World) -> None:
    """Backstop: a cleared PR whose Bar verdict ignores the CI change is not T1."""
    workflow_series(world)
    world.runner.script_verdict(CLEARED)
    world.runner.script_verdict({"ci_integrity": "not_touched"})

    world.run()

    [opened] = world.forge.pull_requests()
    assert world.forge.tier_of(opened) is Tier.T2


def test_a_workflow_change_the_bar_finds_weakened_is_t2(world: World) -> None:
    """Backstop: a change that weakens the Gate and got past the review is T2."""
    workflow_series(world)
    world.runner.script_verdict(CLEARED)
    world.runner.script_verdict({"ci_integrity": "weakened"})

    world.run()

    [opened] = world.forge.pull_requests()
    assert world.forge.tier_of(opened) is Tier.T2


# --- the Resolver ----------------------------------------------------------------------


@pytest.fixture
def watch(cli: CliRunner, clock: Callable[[], datetime], tmp_path: Path) -> WatchWorld:
    world = make_watch_world(cli, clock, tmp_path)
    world.runner = SpyRunner(world.forge)
    return world


def conflicted_workflow_pr(watch: WatchWorld) -> PullRequestRef:
    """A PR that changes a workflow, cleared and stamped, now in conflict."""
    watch.add_ticket(1)
    watch.forge.script_diff(WORKFLOW)
    watch.runner.script_success(changed=(NIGHTLY,))
    watch.runner.script_verdict(CLEARED)
    watch.runner.script_verdict(CLEARED)
    watch.watch()
    pr = PullRequestRef(repo=REPO, number=watch.forge.pull_requests()[-1].number)
    watch.forge.advance_base(REPO)
    watch.forge.script_conflict(pr)
    return pr


def test_a_resolve_that_changes_a_workflow_is_reviewed_before_it_is_pushed(
    watch: WatchWorld,
) -> None:
    """The review runs on a throwaway branch, which is deleted; then the PR is force-pushed."""
    pr = conflicted_workflow_pr(watch)
    reviews_before = len(watch.runner.assess_requests)
    watch.runner.script_verdict(CLEARED)  # the review of the resolved series
    watch.runner.script_verdict(CLEARED)  # the Bar on the new head
    watch.runner.script_resolve(
        changed=(NIGHTLY,),
        lands=lambda: watch.forge.land_resolution(pr, "resolved-head", WORKFLOW),
    )

    watch.watch(polls=1)

    review = watch.runner.assess_requests[reviews_before]
    [force] = watch.runner.force_pushes
    review_push = watch.runner.pushes[-1]
    assert review.branch == review_push.branch
    assert review_push.branch.startswith("depot-review/")
    assert review_push.keep is True
    assert watch.runner.deleted_branches == [review_push.branch]
    assert force.branch != review_push.branch
    assert watch.forge.is_marked_resolved(pr)


def test_a_resolve_that_weakens_the_gate_is_not_pushed_to_the_pr(
    watch: WatchWorld,
) -> None:
    """Flagged: no force-push, the review branch is gone, the PR goes to Jeff with the patch."""
    pr = conflicted_workflow_pr(watch)
    watch.runner.script_verdict(FLAGGED)
    watch.runner.script_resolve(changed=(NIGHTLY,))

    watch.watch(polls=1)

    [opened] = watch.forge.pull_requests()
    why = watch.forge.why_of(opened)
    assert watch.forge.tier_of(opened) is Tier.T2
    assert watch.runner.force_pushes == []
    assert len(watch.runner.deleted_branches) == 1
    assert "the PR's branch was not updated" in why
    assert f"+++ b/{NIGHTLY}" in why
    assert not watch.forge.is_marked_resolved(pr)


def test_a_resolve_github_refuses_for_workflows_escalates_with_the_patch(
    watch: WatchWorld,
) -> None:
    """The App lacks `workflows`: the review branch cannot be pushed, so the old fallback."""
    pr = conflicted_workflow_pr(watch)
    watch.runner.script_push_refused_for_workflows()
    watch.runner.script_resolve(changed=(NIGHTLY,))

    watch.watch(polls=1)

    [opened] = watch.forge.pull_requests()
    assert watch.forge.tier_of(opened) is Tier.T2
    assert f"+++ b/{NIGHTLY}" in watch.forge.why_of(opened)
    assert watch.runner.force_pushes == []
    assert not watch.forge.is_marked_resolved(pr)
