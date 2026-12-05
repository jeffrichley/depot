"""When Depot @-mentions Jeff: only when something broke, once per escalation.

Driven through whole `depot watch` polls with FakeForge and FakeRunner. A PR that is T2
only because it awaits review is still queued under `depot:needs-jeff` (the
Forge's `pr_escalated`), but nobody is mentioned. The GitHub text is in
`test_github_dispatch.py`.
"""

from collections.abc import Callable
from datetime import datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

from depot.forge.base import FileChange, PullRequest, Tier
from watch_world import REPO, TOML, WatchWorld, make_watch_world

DOCS = FileChange(path="docs/a.md", additions=1, patch="@@\n+a")
SOURCE = FileChange(path="src/a.py", additions=2, patch="@@\n+x = 1")
PROTECTED = FileChange(path="justfile", additions=1, patch="@@\n+x")
SUPPRESSED = FileChange(
    path="src/a.py", additions=1, patch="@@ -1 +1 @@\n+x = f()  # type: ignore[misc]"
)


@pytest.fixture
def world(cli: CliRunner, clock: Callable[[], datetime], tmp_path: Path) -> WatchWorld:
    return make_watch_world(cli, clock, tmp_path)


def the_pr(world: WatchWorld) -> PullRequest:
    [pr] = world.forge.pull_requests()
    return pr


# --- Review: waiting for Jeff, nobody mentioned -----------------------------------------


def test_an_observe_mode_pr_waits_in_the_needs_jeff_queue_without_a_mention(
    world: WatchWorld,
) -> None:
    """`auto_merge = false`: T2, queued for Jeff, no @mention however many polls."""
    world.forge.add_repo(REPO, depot_toml=f"{TOML}auto_merge = false\n")
    world.add_ticket(1)
    world.forge.script_diff(DOCS)

    world.watch(polls=3)

    assert world.forge.tier_of(the_pr(world)) is Tier.T2
    assert world.forge.pr_escalated(the_pr(world))
    assert world.forge.mentions(REPO) == []


@pytest.mark.parametrize("diff", [PROTECTED, SUPPRESSED], ids=["protected", "suppress"])
def test_a_protected_path_or_suppression_waits_for_review_without_a_mention(
    world: WatchWorld, diff: FileChange
) -> None:
    """The Bar's own rules send a PR to Jeff's queue, not to his notifications."""
    world.add_ticket(1)
    world.forge.script_diff(diff)

    world.watch()

    assert world.forge.tier_of(the_pr(world)) is Tier.T2
    assert world.forge.pr_escalated(the_pr(world))
    assert world.forge.mentions(REPO) == []


def test_an_assessor_t2_verdict_waits_for_review_without_a_mention(
    world: WatchWorld,
) -> None:
    """The Assessor's own T2 verdict is a judgement, not a failure."""
    world.add_ticket(1)
    world.forge.script_diff(SOURCE)
    world.runner.script_verdict({"escalate": True, "escalate_reason": "unsure"})

    world.watch()

    assert world.forge.tier_of(the_pr(world)) is Tier.T2
    assert world.forge.mentions(REPO) == []


def test_an_observe_mode_protected_path_pr_the_assessor_judged_mentions_no_one(
    world: WatchWorld,
) -> None:
    """Observe mode judges a Protected-path PR too; it still only awaits review."""
    world.forge.add_repo(REPO, depot_toml=f"{TOML}auto_merge = false\n")
    world.add_ticket(1)
    world.forge.script_diff(PROTECTED)
    world.runner.script_verdict()

    world.watch(polls=2)

    assert world.forge.tier_of(the_pr(world)) is Tier.T2
    assert world.forge.pr_escalated(the_pr(world))
    assert world.forge.mentions(REPO) == []


# --- Escalation: something broke, exactly one mention -----------------------------------


def test_a_failed_run_mentions_once_however_many_polls_follow(
    world: WatchWorld,
) -> None:
    """The Ticket escalates with one mention; later polls add none."""
    world.add_ticket(1)
    world.runner.script_failure()

    world.watch(polls=3)

    assert world.forge.mentions(REPO) == ["ticket#1"]


def test_a_ci_change_that_is_not_cleared_mentions_once(world: WatchWorld) -> None:
    """A CI change the review does not clear gets no PR; Jeff is told once."""
    world.add_ticket(1)
    world.runner.script_assess_unavailable("no image")
    world.runner.script_success(changed=(".github/workflows/ci.yml",))

    world.watch(polls=3)

    assert world.forge.mentions(REPO) == ["ticket#1"]
    assert world.forge.pull_requests() == []


def test_a_pause_mentions_once_however_many_strikes(world: WatchWorld) -> None:
    """The Pause issue opens with the one mention; a second strike only comments."""
    for number in (50, 51):
        pr = world.forge.add_merged_pr(REPO, number, tier=Tier.T1)
        world.forge.revert(pr, "https://fake.example/revert")

    world.watch(polls=3)

    assert world.forge.mentions(REPO) == ["pause"]


def test_an_assessor_that_cannot_judge_mentions_once(world: WatchWorld) -> None:
    """No usable verdict is a broken run, not a judgement: one mention on the PR."""
    world.add_ticket(1)
    world.forge.script_diff(SOURCE)
    world.runner.script_assess_unavailable("the assessor sandbox is down")

    world.watch(polls=3)

    assert world.forge.tier_of(the_pr(world)) is Tier.T2
    assert world.forge.mentions(REPO) == [f"pr#{the_pr(world).number}"]
