"""The Assessor through the Bar: its verdict decides T1 or T2, and it fails closed.

Driven through the CLI with FakeForge and FakeRunner. Tests read back the Tier and what
the Runner was handed (the Assessor's prompt and request), never label strings.
"""

from collections.abc import Callable
from datetime import datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner
from waystation import TimedOut
from waystation.results import OutcomeInvalid

from depot.assessor import playbook_sha, playbook_text
from depot.forge.base import FileChange, PullRequest, PullRequestRef, Tier
from depot.forge.fake import FakeForge
from depot.hoststate import MemoryHostState
from depot.runner.fake import FakeRunner
from dispatch_world import REPO, World

SOURCE = FileChange(path="src/a.py", additions=2, patch="@@\n+secret_diff_line")
FLAGGED = {"escalate": True, "escalate_reason": "unsure"}


@pytest.fixture
def world(cli: CliRunner, clock: Callable[[], datetime], tmp_path: Path) -> World:
    forge = FakeForge(clock)
    forge.add_repo(REPO, depot_toml="")
    forge.add_issue(REPO, 5, title="Add the widget", body="Build a widget.")
    config = tmp_path / "host.toml"
    config.write_text(f'repos = ["{REPO}"]\n')
    world = World(cli, forge, FakeRunner(), config, MemoryHostState(), clock)
    world.runner.script_success(pr_title="feat: PR_TITLE_ARGUMENT", summary="MY_CASE")
    world.forge.script_diff(SOURCE)
    return world


def tier(world: World) -> Tier:
    [pr] = world.forge.pull_requests()
    return world.forge.tier_of(pr)


def why(world: World) -> str:
    [pr] = world.forge.pull_requests()
    return world.forge.why_of(pr)


def pr_of(world: World) -> PullRequest:
    [pr] = world.forge.pull_requests()
    return pr


def test_a_clean_verdict_for_the_head_makes_the_pr_t1(world: World) -> None:
    """T1: merges through the lane, not escalated."""
    world.runner.script_verdict()

    world.run()

    assert tier(world) is Tier.T1
    assert world.forge.waits_for_merge_lane(pr_of(world))
    assert not world.forge.pr_escalated(pr_of(world))


@pytest.mark.parametrize(
    "overrides",
    [
        {"ticket_match": "partial"},
        {"ticket_match": "none"},
        {"ticket_match": "ticket_unclear"},
        {"scope_creep": "minor"},
        {"test_integrity": "suspicious"},
        {"test_integrity": "gamed"},
        {"test_adequacy": "thin"},
        {"test_adequacy": "missing"},
        {"risk_flags": ["perf"]},
        {"complexity": "high"},
        {"findings": [{"severity": "blocker", "file": "a.py", "text": "bad"}]},
        {"findings": [{"severity": "major", "file": "a.py", "text": "bad"}]},
        FLAGGED,
    ],
    ids=lambda o: next(iter(o)) + "=" + str(next(iter(o.values())))[:20],
)
def test_any_failed_condition_makes_the_pr_t2(
    world: World, overrides: dict[str, object]
) -> None:
    """The T1 AND is strict: one failed condition is T2."""
    world.runner.script_verdict(overrides)

    world.run()

    assert tier(world) is Tier.T2
    assert world.forge.pr_escalated(pr_of(world))


def test_minor_findings_and_medium_complexity_are_listed_but_do_not_block(
    world: World,
) -> None:
    """Minor findings are quoted in the why-comment; the PR is still T1."""
    world.runner.script_verdict(
        {
            "complexity": "medium",
            "findings": [{"severity": "minor", "file": "a.py", "text": "NITPICK"}],
        }
    )

    world.run()

    assert tier(world) is Tier.T1
    assert "NITPICK" in why(world)


def test_a_verdict_for_another_head_is_t2_after_one_retry(world: World) -> None:
    """A wrong-SHA verdict is retried once, then fails closed."""
    world.runner.script_verdict(head_sha="stale")
    world.runner.script_verdict(head_sha="stale")

    world.run()

    assert tier(world) is Tier.T2
    assert len(world.runner.assess_requests) == 2


def test_bad_output_is_retried_once_and_a_good_retry_counts(world: World) -> None:
    """Malformed output then a clean verdict: the retry decides."""
    world.runner.script_assess_failure(
        "agent", OutcomeInvalid(raw="{}", error="missing fields")
    )
    world.runner.script_verdict()

    world.run()

    assert tier(world) is Tier.T1
    assert len(world.runner.assess_requests) == 2


def test_bad_output_twice_is_t2(world: World) -> None:
    """No usable verdict after the retry fails closed."""
    world.runner.script_assess_failure("agent")
    world.runner.script_assess_failure("agent")

    world.run()

    assert tier(world) is Tier.T2


def test_a_timeout_is_t2_without_a_retry(world: World) -> None:
    """A timed-out Assessor is T2 at once."""
    world.runner.script_assess_failure(
        "agent", TimedOut(bound="agent_wall", limit=60.0, elapsed=61.0)
    )

    world.run()

    assert tier(world) is Tier.T2
    assert len(world.runner.assess_requests) == 1


def test_an_assessor_that_made_commits_is_not_trusted(world: World) -> None:
    """A read-only run that left commits behind is invalid, so T2."""
    world.runner.script_verdict(commits=1)
    world.runner.script_verdict(commits=1)

    world.run()

    assert tier(world) is Tier.T2


def test_a_runner_that_cannot_assess_leaves_the_pr_t2(world: World) -> None:
    """An unavailable Runner (no image) fails closed."""
    world.runner.script_assess_unavailable("no image")

    world.run()

    assert tier(world) is Tier.T2


def test_the_prompt_has_the_ticket_brief_parent_diff_and_ci_but_not_the_prs_words(
    world: World,
) -> None:
    """The Assessor sees the work asked for and the raw diff, never the implementer's case."""
    world.forge.set_ticket_context(
        REPO,
        5,
        brief="## Agent Brief\nBRIEF_TEXT",
        parent_title="PARENT_TITLE",
        parent_body="PARENT_BODY",
    )
    world.runner.script_verdict()

    world.run()

    [request] = world.runner.assess_requests
    prompt = request.prompt
    for seen in ("Build a widget.", "BRIEF_TEXT", "PARENT_TITLE", "secret_diff_line"):
        assert seen in prompt
    assert "src/a.py: +2 -0" in prompt
    assert "CI status on this head" in prompt
    assert playbook_text() in prompt
    for hidden in ("MY_CASE", "PR_TITLE_ARGUMENT", "Closes #5"):
        assert hidden not in prompt


def test_the_request_asks_for_the_classified_head_with_the_pinned_model_and_read_token(
    world: World,
) -> None:
    """The run is on the PR head, as the pinned model, with only the read token."""
    world.runner.script_verdict()

    world.run()

    [request] = world.runner.assess_requests
    assert request.head_sha == world.forge.read_diff(pr_of(world)).head_sha
    assert request.model.startswith("claude-")
    assert dict(request.sandbox_token.permissions) == {
        "issues": "read",
        "contents": "read",
    }


def test_the_why_comment_names_verdict_playbook_sha_and_model(world: World) -> None:
    """The why-comment explains the routing: summary, Playbook SHA and model."""
    world.runner.script_verdict({"summary": "VERDICT_SUMMARY"})

    world.run()

    text = why(world)
    assert "VERDICT_SUMMARY" in text
    assert playbook_sha() in text
    assert world.runner.assess_requests[0].model in text


def test_the_assessor_is_not_run_when_a_rule_already_decided(world: World) -> None:
    """Protected paths go straight to T2, T0 docs straight to T0: no Assessor run."""
    world.forge.script_diff(FileChange(path="justfile", additions=1))

    world.run()

    assert world.runner.assess_requests == []


def test_the_playbook_carries_the_seven_rules_and_every_verdict_field() -> None:
    """The Playbook names the seven test-gaming rules and defines each verdict field."""
    text = playbook_text()

    assert "TODO" not in text
    rules = text.split("<test-gaming>")[1].split("</test-gaming>")[0]
    assert len([x for x in rules.splitlines() if x.startswith("### ")]) == 7
    for field in (
        "ticket_match",
        "scope_creep",
        "test_integrity",
        "test_adequacy",
        "risk_flags",
        "complexity",
        "findings",
        "escalate",
    ):
        assert f"### {field}" in text


def test_auto_merge_false_still_runs_the_assessor_and_records_its_tier(
    world: World,
) -> None:
    """Observe first: T2 by the brake, the Assessor's T1 kept for `depot status`."""
    world.forge.add_repo(REPO, depot_toml="auto_merge = false\n")
    world.runner.script_verdict()

    world.run()

    decision = world.forge.read_decision(
        PullRequestRef(repo=REPO, number=pr_of(world).number)
    )
    assert tier(world) is Tier.T2
    assert world.forge.pr_escalated(pr_of(world))
    assert decision is not None
    assert decision.verdict_tier is Tier.T1


def test_a_t2_verdict_under_auto_merge_false_is_recorded_as_t2(world: World) -> None:
    """The recorded verdict Tier is the Assessor's, not the brake's."""
    world.forge.add_repo(REPO, depot_toml="auto_merge = false\n")
    world.runner.script_verdict({"complexity": "high"})

    world.run()

    decision = world.forge.read_decision(
        PullRequestRef(repo=REPO, number=pr_of(world).number)
    )
    assert decision is not None
    assert decision.verdict_tier is Tier.T2


def test_observe_mode_judges_a_pr_a_protected_path_already_made_t2(
    world: World,
) -> None:
    """Observe first: a Protected path does not skip the Assessor; its T1 is recorded."""
    world.forge.add_repo(REPO, depot_toml="auto_merge = false\n")
    world.forge.script_diff(
        FileChange(path="justfile", additions=1, patch="@@\n+secret_diff_line")
    )
    world.runner.script_verdict()

    world.run()

    decision = world.forge.read_decision(
        PullRequestRef(repo=REPO, number=pr_of(world).number)
    )
    assert tier(world) is Tier.T2
    assert "Protected path" in why(world)
    assert decision is not None
    assert decision.verdict_tier is Tier.T1
    assert decision.script_rules_fired is True


def test_observe_mode_with_no_script_rule_records_that_none_fired(
    world: World,
) -> None:
    """The brake alone is not a script rule: the record says so."""
    world.forge.add_repo(REPO, depot_toml="auto_merge = false\n")
    world.runner.script_verdict()

    world.run()

    decision = world.forge.read_decision(
        PullRequestRef(repo=REPO, number=pr_of(world).number)
    )
    assert decision is not None
    assert decision.script_rules_fired is False
