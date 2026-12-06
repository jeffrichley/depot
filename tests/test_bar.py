"""The Bar after `depot run`: Tier labels, the why-comment and each T2 reason.

Driven through the CLI with FakeForge and FakeRunner; tests read back the facts the
Forge holds (Tier, escalation, why text), never label strings.
"""

from collections.abc import Callable
from datetime import datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

from depot.forge.base import FileChange, PullRequest, Tier
from depot.forge.fake import FakeForge
from depot.hoststate import MemoryHostState
from depot.runner.fake import FakeRunner
from dispatch_world import REPO, World


@pytest.fixture
def world(cli: CliRunner, clock: Callable[[], datetime], tmp_path: Path) -> World:
    forge = FakeForge(clock)
    forge.add_repo(REPO, depot_toml="")
    forge.add_issue(REPO, 5, title="Add the widget", body="Build a widget.")
    config = tmp_path / "host.toml"
    config.write_text(f'repos = ["{REPO}"]\n')
    world = World(cli, forge, FakeRunner(), config, MemoryHostState(), clock)
    world.runner.script_success()
    return world


def pr_of(world: World) -> PullRequest:
    [pr] = world.forge.pull_requests()
    return pr


def docs() -> FileChange:
    return FileChange(path="docs/a.md", additions=3, patch="@@\n+a\n+b\n+c")


def test_a_docs_only_pr_is_t0_and_waits_for_the_merge_lane(world: World) -> None:
    """Every file a T0 path under the cap: T0, in the Merge lane, not an Escalation."""
    world.forge.script_diff(docs())

    code, output = world.run()

    pr = pr_of(world)
    assert code == 0
    assert world.forge.tier_of(pr) is Tier.T0
    assert world.forge.waits_for_merge_lane(pr)
    assert not world.forge.pr_escalated(pr)
    assert "T0" in output


def test_a_protected_path_is_t2_and_escalated_with_the_file_named(
    world: World,
) -> None:
    """Touching `justfile` is T2, escalated, and the why-comment names the file."""
    world.forge.script_diff(docs(), FileChange(path="justfile", additions=1))

    world.run()

    pr = pr_of(world)
    assert world.forge.tier_of(pr) is Tier.T2
    assert world.forge.pr_escalated(pr)
    assert not world.forge.waits_for_merge_lane(pr)
    assert "`justfile`" in world.forge.why_of(pr)


def test_a_suppression_is_t2_and_the_matched_line_is_quoted(world: World) -> None:
    """An added `type: ignore` makes the PR T2, quoting the line."""
    line = "x = f()  # type: ignore[misc]"
    world.forge.script_diff(
        FileChange(path="src/a.py", additions=1, patch=f"@@ -1 +1 @@\n+{line}")
    )

    world.run()

    pr = pr_of(world)
    assert world.forge.tier_of(pr) is Tier.T2
    assert line in world.forge.why_of(pr)


def test_a_ticket_edited_mid_run_is_t2_whatever_the_diff(world: World) -> None:
    """A body change since the claim forces T2 with the reason named."""
    world.forge.script_diff(docs())
    world.forge.edit_ticket_after_claim(REPO, 5, body="Build a DIFFERENT widget.")

    world.run()

    pr = pr_of(world)
    assert world.forge.tier_of(pr) is Tier.T2
    assert "Ticket edited mid-run" in world.forge.why_of(pr)


def test_a_new_comment_mid_run_is_t2(world: World) -> None:
    """A changed last non-Depot comment since the claim forces T2."""
    world.forge.script_diff(docs())
    world.forge.edit_ticket_after_claim(REPO, 5, comment_id="9")

    world.run()

    assert world.forge.tier_of(pr_of(world)) is Tier.T2


def test_auto_merge_false_labels_a_docs_pr_t0_but_holds_it_for_jeff(
    world: World,
) -> None:
    """Observe mode: the real Tier (T0), needs-jeff, out of the lane, no @mention."""
    world.forge.add_repo(REPO, depot_toml="auto_merge = false\n")
    world.forge.script_diff(docs())
    world.runner.script_verdict()

    world.run()

    pr = pr_of(world)
    assert world.forge.tier_of(pr) is Tier.T0
    assert world.forge.pr_escalated(pr)
    assert not world.forge.waits_for_merge_lane(pr)
    assert "observe mode" in world.forge.why_of(pr)
    assert world.forge.mentions(REPO) == []


def test_auto_merge_false_labels_a_clean_change_t1_but_holds_it_for_jeff(
    world: World,
) -> None:
    """Observe mode, an Assessor T1: labelled T1, held, waiting, no @mention."""
    world.forge.add_repo(REPO, depot_toml="auto_merge = false\n")
    world.forge.script_diff(FileChange(path="src/a.py", additions=2, patch="@@\n+a"))
    world.runner.script_verdict()

    world.run()

    pr = pr_of(world)
    assert world.forge.tier_of(pr) is Tier.T1
    assert world.forge.pr_escalated(pr)
    assert not world.forge.waits_for_merge_lane(pr)
    assert world.forge.mentions(REPO) == []


def test_auto_merge_false_keeps_a_protected_path_t2(world: World) -> None:
    """Observe mode with a Protected path: T2 with the Protected reason."""
    world.forge.add_repo(REPO, depot_toml="auto_merge = false\n")
    world.forge.script_diff(docs(), FileChange(path="justfile", additions=1))
    world.runner.script_verdict()

    world.run()

    pr = pr_of(world)
    assert world.forge.tier_of(pr) is Tier.T2
    assert "justfile" in world.forge.why_of(pr)


def test_a_pr_the_assessor_would_judge_stays_t2_until_it_lands(world: World) -> None:
    """Source changes with no rule against them wait for the Assessor, so stay T2."""
    world.forge.script_diff(FileChange(path="src/a.py", additions=2, patch="@@\n+a"))

    world.run()

    pr = pr_of(world)
    assert world.forge.tier_of(pr) is Tier.T2
    assert "Assessor" in world.forge.why_of(pr)


def test_the_rules_come_from_the_default_branch_not_the_pr(world: World) -> None:
    """A PR that rewrites depot.toml to unprotect paths is T2 and unprotects nothing."""
    world.forge.script_diff(
        FileChange(
            path="depot.toml",
            additions=1,
            patch="@@ -1 +1 @@\n+[paths]\n+protected = []",
        ),
        FileChange(path="pyproject.toml", additions=1),
    )

    world.run()

    why = world.forge.why_of(pr_of(world))
    assert world.forge.tier_of(pr_of(world)) is Tier.T2
    assert "`depot.toml`" in why
    assert "`pyproject.toml`" in why


def test_a_bar_that_cannot_read_the_diff_leaves_the_pr_unclassified(
    world: World,
) -> None:
    """If the diff cannot be read the PR has no Tier and notifies nobody; the run ends."""
    world.forge.script_diff(docs())
    world.forge.fail_diff_reads()

    code, _ = world.run()

    pr = pr_of(world)
    assert code == 0
    assert world.forge.tier_of(pr) is None
    assert not world.forge.pr_escalated(pr)


def test_the_why_comment_names_the_image_tag(world: World) -> None:
    """The comment records which sandbox image built the PR."""
    world.forge.script_diff(docs())

    world.run()

    assert world.runner.image.tag in world.forge.why_of(pr_of(world))


def test_the_why_comment_is_edited_not_duplicated(world: World) -> None:
    """The PR opens with a why-comment and the Bar edits that one in place."""
    world.forge.script_diff(docs())

    world.run()

    assert world.forge.why_comment_count(pr_of(world)) == 1
