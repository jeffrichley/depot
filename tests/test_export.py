"""`depot export`: per-PR history as JSON lines, driven through the CLI over FakeForge.

PRs are made two ways: by running the Bar (FakeRunner scripts the Assessor), so the
decision the export reads is the one the Bar recorded; and as merged PRs with outcomes
(`add_merged_pr`), for strikes and over-escalation. Tests read the JSON facts, never
the rendered text.
"""

import json
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner
from waystation import TimedOut
from waystation.results import OutcomeInvalid

from depot.assessor import playbook_sha
from depot.check import Services
from depot.cli import app
from depot.forge.base import FileChange, PullRequestRef, Tier
from dispatch_world import REPO, World, make_world

SOURCE = FileChange(path="src/a.py", additions=2, patch="@@\n+x = 1")
DOCS = FileChange(path="README.md", additions=1, patch="@@\n+docs")
SINCE = "2026-12-01"
OTHER = "jeffrichley/other"


@pytest.fixture
def world(cli: CliRunner, clock: Callable[[], datetime], tmp_path: Path) -> World:
    world = make_world(cli, clock, tmp_path)
    world.runner.script_success(pr_title="feat: widget", summary="done")
    return world


def export(world: World, *args: str) -> tuple[int, list[dict[str, Any]], str]:
    result = world.cli.invoke(
        app,
        ["export", "--config", str(world.config), *args],
        obj=Services(forge=world.forge),
    )
    lines = [json.loads(line) for line in result.stdout.splitlines() if line]
    return result.exit_code, lines, result.stderr


def records(world: World, kind: str, *args: str) -> list[dict[str, Any]]:
    code, lines, _ = export(world, "--since", SINCE, *args)
    assert code == 0
    return [r for r in lines if r["kind"] == kind]


def the_pr(world: World) -> dict[str, Any]:
    [pr] = records(world, "pull_request")
    return pr


def merged(world: World, number: int, **kw: Any) -> PullRequestRef:
    return world.forge.add_merged_pr(REPO, number, **kw)


# --- the decision the Bar records ---------------------------------------------------


def test_a_t1_pr_carries_its_verdict_enums_and_how_it_was_judged(world: World) -> None:
    """The Assessor's enums, finding counts, Playbook, model, image and head are all there."""
    world.forge.script_diff(SOURCE)
    world.runner.script_verdict(
        {
            "complexity": "medium",
            "findings": [{"severity": "minor", "file": "a.py", "text": "nit"}],
        }
    )

    world.run()

    pr = the_pr(world)
    [opened] = world.forge.pull_requests()
    assert pr["tier"] == "t1"
    assert pr["deciding_path"] == "assessor"
    assert pr["verdict"] == {
        "ticket_match": "full",
        "scope_creep": "none",
        "test_integrity": "clean",
        "test_adequacy": "adequate",
        "risk_flags": [],
        "complexity": "medium",
        "findings": {"blocker": 0, "major": 0, "minor": 1},
        "escalate": False,
        "ci_integrity": "not_touched",
    }
    assert pr["playbook_sha"] == playbook_sha()
    assert pr["model"]
    assert pr["image_tag"] == world.forge.claim_of(REPO, 5).image_tag  # type: ignore[union-attr] - the run wrote its claim
    assert pr["classified_sha"] == world.forge.head_sha(
        PullRequestRef(repo=REPO, number=opened.number)
    )
    assert (pr["assessor_attempts"], pr["assessor_timed_out"]) == (1, False)
    assert pr["script_rules_fired"] is False


def test_a_failed_condition_is_t2_decided_by_the_assessor(world: World) -> None:
    """A verdict that fails the AND is still the Assessor's decision, with its enums."""
    world.forge.script_diff(SOURCE)
    world.runner.script_verdict({"complexity": "high", "escalate": True})

    world.run()

    pr = the_pr(world)
    assert (pr["tier"], pr["deciding_path"]) == ("t2", "assessor")
    assert pr["verdict"]["complexity"] == "high"
    assert pr["verdict"]["escalate"] is True


def test_a_docs_only_pr_is_t0_by_rule_with_no_verdict(world: World) -> None:
    """T0 never reaches the Assessor, so there is no verdict, Playbook or model."""
    world.forge.script_diff(DOCS)

    world.run()

    pr = the_pr(world)
    assert (pr["tier"], pr["deciding_path"]) == ("t0", "t0_rule")
    assert pr["verdict"] is None
    assert pr["playbook_sha"] is None
    assert pr["model"] is None
    assert pr["image_tag"]
    assert pr["classified_sha"]


def test_a_protected_path_is_t2_by_rule_with_no_verdict(world: World) -> None:
    """The first rule that fires names the path; the Assessor is never asked."""
    world.forge.script_diff(FileChange(path="CLAUDE.md", additions=1, patch="@@\n+x"))

    world.run()

    pr = the_pr(world)
    assert (pr["tier"], pr["deciding_path"]) == ("t2", "protected_path")
    assert pr["verdict"] is None


def test_a_suppression_is_its_own_deciding_path(world: World) -> None:
    """An added `# noqa` sends the PR to T2 as a suppression."""
    world.forge.script_diff(
        FileChange(path="src/a.py", additions=1, patch="@@\n+x = 1  # noqa")
    )

    world.run()

    assert the_pr(world)["deciding_path"] == "suppression"


def test_an_edited_ticket_is_its_own_deciding_path(world: World) -> None:
    """A Ticket edited mid-run sends the PR to T2 before anything is judged."""
    world.forge.script_diff(SOURCE)
    world.forge.edit_ticket_after_claim(REPO, 5, body="Changed my mind.")

    world.run()

    assert the_pr(world)["deciding_path"] == "edited_ticket"


def test_a_paused_repo_is_its_own_deciding_path(world: World) -> None:
    """While the repo is Paused, every PR is T2 by the Pause."""
    world.forge.script_diff(SOURCE)
    world.forge.record_strike(REPO, merged(world, 40), "reverted")

    world.run()

    [opened] = world.forge.pull_requests()
    found = {r["pr"]: r for r in records(world, "pull_request")}
    assert found[opened.number]["deciding_path"] == "pause"


def test_a_timeout_fails_closed_and_says_so(world: World) -> None:
    """No usable verdict is T2 by fail-closed, with the timeout noted."""
    world.forge.script_diff(SOURCE)
    world.runner.script_assess_failure(
        "agent", TimedOut(bound="agent_wall", limit=60.0, elapsed=61.0)
    )

    world.run()

    pr = the_pr(world)
    assert (pr["tier"], pr["deciding_path"]) == ("t2", "fail_closed")
    assert pr["verdict"] is None
    assert (pr["assessor_attempts"], pr["assessor_timed_out"]) == (1, True)


def test_a_retry_shows_as_two_attempts(world: World) -> None:
    """Bad output then a clean verdict: the retry decided, so attempts is 2."""
    world.forge.script_diff(SOURCE)
    world.runner.script_assess_failure("agent", OutcomeInvalid(raw="{}", error="bad"))
    world.runner.script_verdict()

    world.run()

    pr = the_pr(world)
    assert (pr["tier"], pr["assessor_attempts"]) == ("t1", 2)


# --- what became of the PR ----------------------------------------------------------


def test_a_pr_with_no_recorded_decision_has_nulls_where_github_cannot_say(
    world: World,
) -> None:
    """A PR classified before decisions were recorded: identity and outcome, no verdict."""
    merged(world, 41, ticket=7)

    pr = the_pr(world)

    assert (pr["pr"], pr["ticket"], pr["tier"]) == (41, 7, "t1")
    for field in (
        "deciding_path",
        "playbook_sha",
        "model",
        "image_tag",
        "classified_sha",
        "verdict",
        "assessor_attempts",
        "assessor_timed_out",
        "script_rules_fired",
    ):
        assert pr[field] is None


def test_identity_says_who_merged_and_when(
    world: World, clock: Callable[[], datetime]
) -> None:
    """Repo, number, Ticket, branch, run id, the merge time and who merged."""
    merged(world, 42, ticket=9, merged_by="jeffrichley")

    pr = the_pr(world)

    assert (pr["repo"], pr["pr"], pr["ticket"]) == (REPO, 42, 9)
    assert pr["branch"].startswith("depot/9-")
    assert pr["run_id"]
    assert pr["merged_by"] == "jeffrichley"
    assert datetime.fromisoformat(pr["merged_at"]) == clock()
    assert pr["closed_unmerged"] is False


def test_a_pr_closed_unmerged_is_flagged_and_has_no_merge(world: World) -> None:
    """Closed without merging: `closed_unmerged`, and no merged_at or merged_by."""
    world.forge.script_diff(SOURCE)
    world.runner.script_verdict()
    world.run()
    [opened] = world.forge.pull_requests()
    world.forge.close_unmerged(opened)

    pr = the_pr(world)

    assert pr["closed_unmerged"] is True
    assert (pr["merged_at"], pr["merged_by"]) == (None, None)


def test_a_lane_merged_pr_was_merged_by_depot(world: World) -> None:
    """A T1 PR the lane merged reads as merged by the Depot bot, not a person."""
    world.forge.script_diff(SOURCE)
    world.runner.script_verdict()
    world.run()
    [opened] = world.forge.pull_requests()
    ref = PullRequestRef(repo=REPO, number=opened.number)
    world.forge.run_ci(ref, passed=True)
    world.forge.merge(ref, world.forge.head_sha(ref))

    pr = the_pr(world)

    assert pr["merged_at"] is not None
    assert pr["merged_by"].endswith("[bot]")


def test_a_revert_detected_by_depot_and_an_incident_marked_by_hand(
    world: World, clock: Callable[[], datetime]
) -> None:
    """Strikes name their kind, source and time, and whether Depot detected them."""
    reverted = merged(world, 43)
    world.forge.revert(reverted, "https://fake.example/revert/43")
    world.forge.mark_reverted(reverted, "https://fake.example/revert/43")
    harmed = merged(world, 44)
    world.forge.mark_incident(harmed)
    by_hand = merged(world, 45)
    world.forge.mark_reverted_by_hand(by_hand)

    found = {pr["pr"]: pr["strikes"] for pr in records(world, "pull_request")}

    assert found[43] == [
        {
            "kind": "revert",
            "source_url": "https://fake.example/revert/43",
            "struck_at": "2026-12-03T12:00:00Z",
            "detected": True,
        }
    ]
    assert [(s["kind"], s["detected"]) for s in found[44]] == [("incident", False)]
    assert [(s["kind"], s["detected"]) for s in found[45]] == [("revert", False)]


def test_a_t2_pr_merged_with_no_commits_after_escalation_is_over_escalation(
    world: World,
) -> None:
    """Depot's own rule: escalated, then merged unchanged. Reworked PRs are not."""
    merged(world, 46, tier=Tier.T2)
    merged(world, 47, tier=Tier.T2, commits_after_escalation=True)
    merged(world, 48, tier=Tier.T1)

    found = {pr["pr"]: pr for pr in records(world, "pull_request")}

    assert found[46]["over_escalation"] is True
    assert found[46]["commits_after_escalation"] == 0
    assert found[47]["over_escalation"] is False
    assert found[47]["commits_after_escalation"] == 1
    assert found[48]["over_escalation"] is False
    assert found[48]["commits_after_escalation"] is None
    assert found[48]["escalated_at"] is None


def test_resolver_runs_and_resolved_are_exported(world: World) -> None:
    """A PR the Resolver rescued says how many runs and that it was resolved."""
    merged(world, 49, resolved=True, conflicts=2)
    merged(world, 50)

    found = {pr["pr"]: pr for pr in records(world, "pull_request")}

    assert (found[49]["resolver_runs"], found[49]["resolved"]) == (2, True)
    assert (found[50]["resolver_runs"], found[50]["resolved"]) == (0, False)


# --- the other records --------------------------------------------------------------


def test_the_watch_list_and_tier_counts_come_out_as_records(world: World) -> None:
    """The Watch list is host config, so the export carries it; counts match `status`."""
    merged(world, 51)
    merged(world, 52, tier=Tier.T2)

    [watch] = records(world, "watch_list")
    [counts] = records(world, "tier_counts")

    assert watch["repos"] == [REPO]
    assert counts["repo"] == REPO
    assert counts["by_tier"]["t1"]["merged"] == 1
    assert counts["by_tier"]["t2"]["over_escalation"] == 1


def test_a_pause_comes_out_with_its_strikes_and_when_it_was_cleared(
    world: World,
) -> None:
    """Opened, the PRs that struck, and closed once Jeff clears it."""
    strike = merged(world, 53)
    url = world.forge.record_strike(REPO, strike, "reverted")
    [open_pause] = records(world, "pause")
    world.forge.close_issue(url)

    [cleared] = records(world, "pause")

    assert open_pause["strike_prs"] == [53]
    assert open_pause["closed_at"] is None
    assert cleared["url"] == url
    assert cleared["closed_at"] is not None


def test_every_line_carries_the_schema_version_and_a_kind(world: World) -> None:
    """One schema version on every record, and a kind to tell them apart."""
    merged(world, 54)
    world.forge.record_strike(REPO, merged(world, 55), "reverted")

    code, lines, _ = export(world, "--since", SINCE)

    assert code == 0
    assert {r["kind"] for r in lines} == {
        "watch_list",
        "tier_counts",
        "pause",
        "pull_request",
    }
    assert {r["schema_version"] for r in lines} == {3}


# --- the options --------------------------------------------------------------------


def test_the_same_input_prints_the_same_bytes_in_order(world: World) -> None:
    """PRs come out by number whatever order they were made in, and a rerun is identical."""
    for number in (60, 58, 59):
        merged(world, number)
    args = ["export", "--config", str(world.config), "--since", SINCE]

    def run() -> str:
        return world.cli.invoke(app, args, obj=Services(forge=world.forge)).stdout

    first = run()

    assert first == run()
    numbers = [
        json.loads(line)["pr"]
        for line in first.splitlines()
        if json.loads(line)["kind"] == "pull_request"
    ]
    assert numbers == [58, 59, 60]


def test_since_is_an_absolute_date_and_a_pr_before_it_is_left_out(
    world: World, clock: Callable[[], datetime]
) -> None:
    """Only PRs touched at or after `--since`; a date with no zone reads as UTC."""
    old = clock() - timedelta(days=1)
    merged(world, 61, merged_at=old, created_at=old)
    merged(world, 62)

    before = records(world, "pull_request")
    code, lines, _ = export(world, "--since", "2026-12-03T12:00:00Z")

    assert [p["pr"] for p in before] == [61, 62]
    assert code == 0
    assert [r["pr"] for r in lines if r["kind"] == "pull_request"] == [62]


@pytest.mark.parametrize("window", ["30d", "12h", "yesterday"])
def test_a_relative_window_is_refused(world: World, window: str) -> None:
    """`status` takes `30d`; export takes a date, so a collector can resume from one."""
    code, lines, error = export(world, "--since", window)

    assert code == 2
    assert lines == []
    assert "absolute" in error


def test_since_is_required(world: World) -> None:
    """No default window: a collector must say where it resumes from."""
    code, _, _ = export(world)

    assert code != 0


def test_repo_filters_the_records_but_the_watch_list_stays_whole(
    world: World, tmp_path: Path
) -> None:
    """`--repo` narrows PRs, counts and Pauses; the Watch list is still the whole list."""
    world.config.write_text(f'repos = ["{REPO}", "{OTHER}"]\n')
    world.forge.add_repo(OTHER, depot_toml="")
    merged(world, 63)
    world.forge.add_merged_pr(OTHER, 64)

    code, lines, _ = export(world, "--since", SINCE, "--repo", OTHER)

    assert code == 0
    assert [r["repos"] for r in lines if r["kind"] == "watch_list"] == [[OTHER, REPO]]
    assert {r["repo"] for r in lines if r["kind"] != "watch_list"} == {OTHER}
    assert [r["pr"] for r in lines if r["kind"] == "pull_request"] == [64]


def test_a_repo_off_the_watch_list_is_refused(world: World) -> None:
    """Like `status`, `--repo` must name a Watch list repo."""
    code, lines, error = export(world, "--since", SINCE, "--repo", OTHER)

    assert code == 2
    assert lines == []
    assert OTHER in error


def test_an_unreadable_repo_fails_with_no_output(world: World) -> None:
    """A partial history must never look whole: nothing prints, and the exit is 1."""
    world.config.write_text(f'repos = ["{REPO}", "{OTHER}"]\n')  # no App on OTHER
    merged(world, 65)

    code, lines, error = export(world, "--since", SINCE)

    assert code == 1
    assert lines == []
    assert OTHER in error


def test_a_pr_depot_did_not_open_is_not_exported(world: World) -> None:
    """Only Depot PRs (head `depot/*`) are history."""
    world.forge.add_merged_pr(REPO, 66, depot=False)

    assert records(world, "pull_request") == []


def test_the_clock_is_not_the_since(world: World) -> None:
    """A date in the future finds nothing and still succeeds."""
    merged(world, 67)

    code, lines, _ = export(world, "--since", "2027-01-01")

    assert code == 0
    assert [r for r in lines if r["kind"] == "pull_request"] == []


def test_an_observed_pr_a_protected_path_made_t2_exports_both_facts(
    world: World,
) -> None:
    """In observe mode with a Protected path: a verdict and `script_rules_fired`."""
    world.forge.add_repo(REPO, depot_toml="auto_merge = false\n")
    world.forge.script_diff(FileChange(path="justfile", additions=1, patch="@@\n+a"))
    world.runner.script_verdict()

    world.run()

    pr = the_pr(world)
    assert pr["deciding_path"] == "protected_path"
    assert pr["script_rules_fired"] is True
    assert pr["verdict"] is not None
