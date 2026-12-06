"""`depot status`: one read of the factory, from GitHub, Docker and the host's own files.

Driven through the CLI over FakeForge; tests read the `--json` facts, plus the rendered
tables for what a person sees.
"""

import json
import os
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from conftest import FakeDocker
from depot.check import Services
from depot.cli import app
from depot.forge.base import DecidingPath, DecisionRecord, PullRequestRef, Tier
from depot.hoststate import ImageBroken, LimitWait
from depot.watch import HostLock
from watch_world import REPO, TOML, WatchWorld, make_watch_world

REVERT = "https://fake.example/revert/1"


@pytest.fixture
def world(
    cli: CliRunner,
    clock: Callable[[], datetime],
    tmp_path: Path,
    fake_docker: FakeDocker,  # noqa: ARG001 - status reads Docker; never the real one
) -> WatchWorld:
    return make_watch_world(cli, clock, tmp_path)


def status(
    world: WatchWorld, *args: str, later: timedelta = timedelta(0)
) -> tuple[int, str]:
    services = Services(
        forge=world.forge,
        host_name=world.host_name,
        host_state=world.host_state,
        clock=lambda: world.clock() + later,
        lock_path=world.lock,
    )
    result = world.cli.invoke(
        app, ["status", "--config", str(world.config), *args], obj=services
    )
    return result.exit_code, result.output


def facts(world: WatchWorld, *args: str, **kw: Any) -> dict[str, Any]:
    code, output = status(world, "--json", *args, **kw)
    assert code == 0
    parsed: dict[str, Any] = json.loads(output)
    return parsed


def test_json_carries_all_six_sections(world: WatchWorld) -> None:
    """The JSON has the host, running, waiting, lanes, counts and agreement."""
    data = facts(world)

    assert set(data) >= {
        "host",
        "running",
        "waiting",
        "lanes",
        "counts",
        "agreement",
        "skipped",
    }
    assert data["counts"][0]["repo"] == REPO


def test_the_tables_name_each_section(world: WatchWorld) -> None:
    """A person sees the six sections by name."""
    code, output = status(world)

    assert code == 0
    for heading in (
        "Host",
        "Running",
        "Waiting on Jeff",
        "Merge lanes",
        "Counts",
        "Agreement",
    ):
        assert heading in output


def test_the_daemon_reads_down_with_no_watcher(world: WatchWorld) -> None:
    """With nothing holding the host lock the daemon is down, and status still works."""
    assert facts(world)["host"]["daemon_up"] is False


def test_the_daemon_reads_up_with_its_pid_while_it_holds_the_lock(
    world: WatchWorld,
) -> None:
    """A held host lock means up, and the holder's pid is shown."""
    with HostLock(world.lock):
        host = facts(world)["host"]

    assert host["daemon_up"] is True
    assert host["daemon_pid"] == os.getpid()
    assert facts(world)["host"]["daemon_up"] is False


def test_a_poll_records_the_last_poll_time(world: WatchWorld) -> None:
    """After `depot watch` polls, the host section shows when."""
    world.watch()

    assert facts(world)["host"]["last_poll"] is not None


def test_the_host_shows_the_limit_wait_and_the_webhook(world: WatchWorld) -> None:
    """A Limit wait, the webhook port and its last delivery come from the host's memory."""
    until = world.clock() + timedelta(hours=2)
    world.host_state.start_limit_wait(LimitWait(until=until, message="resets at 2pm"))
    world.host_state.set_webhook_listening(8080)
    world.host_state.record_webhook_delivery(world.clock())

    host = facts(world)["host"]

    assert datetime.fromisoformat(host["limit_wait_until"]) == until
    assert host["limit_message"] == "resets at 2pm"
    assert host["webhook_port"] == 8080
    assert host["last_webhook_delivery"] is not None


def test_the_host_shows_the_image_tag_docker_holds(
    world: WatchWorld, fake_docker: FakeDocker
) -> None:
    """The newest sandbox image's tag is read from Docker; none reads as null."""
    assert facts(world)["host"]["image_tag"] is None
    (fake_docker.state / "images.json").write_text(
        json.dumps(
            {
                "depot-sandbox:abc123": {
                    "Id": "sha256:1",
                    "Created": "2026-12-01T00:00:00Z",
                    "Config": {"Labels": {}},
                }
            }
        )
    )

    assert facts(world)["host"]["image_tag"] == "abc123"


def test_a_running_ticket_shows_its_phase_and_elapsed_time(world: WatchWorld) -> None:
    """A claimed Ticket is implementing, and its elapsed time counts from the claim."""
    world.leave_orphan(1, "aaaa1111")

    [row] = facts(world, later=timedelta(minutes=5))["running"]

    assert (row["repo"], row["number"], row["phase"]) == (REPO, 1, "implementing")
    assert row["elapsed_seconds"] == 300


def test_a_running_ticket_with_an_open_pr_is_assessing(world: WatchWorld) -> None:
    """Once its PR is open and the Bar has yet to finish, the phase is assessing."""
    world.leave_orphan(1, "aaaa1111")
    world.forge.add_open_pr(REPO, "depot/1-aaaa1111")

    [row] = facts(world)["running"]

    assert row["phase"] == "assessing"


def lane_head(world: WatchWorld) -> PullRequestRef:
    """A T1 PR the Merge lane has marked as its head."""
    world.add_ticket(1)
    world.forge.script_diff()
    world.watch()
    pr = world.forge.pull_requests()[-1]
    ref = PullRequestRef(repo=REPO, number=pr.number)
    world.forge.set_tier(ref, Tier.T1, "ok")
    world.forge.mark_merging(ref)
    return ref


def test_the_lane_head_is_merging_and_listed_in_its_lane(world: WatchWorld) -> None:
    """The PR the lane is merging shows as a running Ticket and as lane position 1."""
    ref = lane_head(world)

    data = facts(world)

    assert [r["phase"] for r in data["running"]] == ["merging"]
    [entry] = data["lanes"]
    assert (entry["pr"], entry["position"], entry["merging"]) == (ref.number, 1, True)


def test_an_escalated_ticket_waits_on_jeff_with_a_link_and_an_action(
    world: WatchWorld,
) -> None:
    """An Escalation is listed with where to go and what to do there."""
    world.leave_orphan(1, "aaaa1111")
    world.forge.escalate_ticket(REPO, 1, "gave up")

    [row] = facts(world)["waiting"]

    assert row["kind"] == "escalation"
    assert row["url"]
    assert row["action"]


def test_a_broken_image_waits_on_jeff(world: WatchWorld) -> None:
    """The image-broken latch is something waiting on Jeff, with its reason and the fix."""
    world.host_state.set_image_broken(ImageBroken("smoke check failed", world.clock()))

    [row] = facts(world)["waiting"]

    assert row["kind"] == "image_broken"
    assert "smoke check failed" in row["title"]
    assert "depot image build" in row["action"]


def test_a_paused_repo_waits_on_jeff_until_the_pause_issue_closes(
    world: WatchWorld,
) -> None:
    """An open Pause issue is listed with its link; closing it clears the row."""
    pr = world.forge.add_merged_pr(REPO, 11)
    url = world.forge.record_strike(REPO, pr, "reverted")

    [row] = facts(world)["waiting"]
    world.forge.close_issue(url)

    assert (row["kind"], row["url"]) == ("pause", url)
    assert facts(world)["waiting"] == []


def test_exit_code_is_1_only_when_something_waits_and_asked_for(
    world: WatchWorld,
) -> None:
    """`--exit-code` turns a waiting item into exit 1; otherwise status exits 0."""
    assert status(world, "--exit-code")[0] == 0
    world.host_state.set_image_broken(ImageBroken("broken", world.clock()))

    assert status(world, "--exit-code")[0] == 1
    assert status(world)[0] == 0


def test_conflicts_count_resolver_runs_apart_from_the_resolved_split(
    world: WatchWorld,
) -> None:
    """A PR that hit two conflicts counts two, whether or not the Resolver settled it."""
    world.forge.add_merged_pr(REPO, 11, resolved=True, conflicts=2)
    world.forge.add_merged_pr(REPO, 12, tier=Tier.T2, conflicts=1)  # a failed resolve
    world.forge.add_merged_pr(REPO, 13)

    t1 = facts(world)["counts"][0]["by_tier"]["t1"]
    t2 = facts(world)["counts"][0]["by_tier"]["t2"]

    assert (t1["conflicts"], t1["resolved_merged"]) == (2, 1)
    assert (t2["conflicts"], t2["resolved_merged"]) == (1, 0)


def test_counts_cover_reverts_inside_the_window_only(world: WatchWorld) -> None:
    """A revert of a PR merged within the window counts; `--since` narrows the window."""
    now = world.clock()
    recent = world.forge.add_merged_pr(REPO, 11, merged_at=now - timedelta(days=2))
    world.forge.add_merged_pr(REPO, 12, merged_at=now - timedelta(days=10))
    world.forge.revert(recent, REVERT)
    world.forge.mark_reverted(recent, REVERT)

    wide = facts(world)["counts"][0]["by_tier"]["t1"]
    narrow = facts(world, "--since", "5d")["counts"][0]["by_tier"]["t1"]

    assert (wide["merged"], wide["reverts"]) == (2, 1)
    assert (narrow["merged"], narrow["reverts"]) == (1, 1)


def test_repo_filter_shows_one_repo(world: WatchWorld) -> None:
    """`--repo` keeps one Watch list repo and drops the rest."""
    world.forge.add_repo("a/other", depot_toml="")
    world.write_config(f'repos = ["{REPO}", "a/other"]\n')

    both = facts(world)["counts"]
    one = facts(world, "--repo", "a/other")["counts"]

    assert [c["repo"] for c in both] == [REPO, "a/other"]
    assert [c["repo"] for c in one] == ["a/other"]


@pytest.mark.parametrize("args", [["--repo", "x/not-watched"], ["--since", "soon"]])
def test_a_bad_option_exits_2(world: WatchWorld, args: list[str]) -> None:
    """A repo off the Watch list or a bad window is a usage error: exit 2."""
    assert status(world, *args)[0] == 2


def test_an_invalid_host_config_exits_2(world: WatchWorld) -> None:
    """A host config that does not parse exits 2."""
    world.write_config("repos = 5\n")

    assert status(world)[0] == 2


def test_a_repo_depot_skips_does_not_hide_the_rest(world: WatchWorld) -> None:
    """One repo without the App is skipped; the others still show."""
    world.write_config(f'repos = ["{REPO}", "a/stranger"]\n')

    data = facts(world)

    assert [c["repo"] for c in data["counts"]] == [REPO]
    assert [s["repo"] for s in data["skipped"]] == ["a/stranger"]


def test_a_repo_depot_skips_is_listed_with_its_reason(world: WatchWorld) -> None:
    """A repo without the App or a Gate shows under skipped repos, not as a read error."""
    world.forge.add_repo("a/unsound", depot_toml=TOML, gate_problems=("no check",))
    world.write_config(f'repos = ["{REPO}", "a/stranger", "a/unsound"]\n')

    data = facts(world)

    skipped = {s["repo"]: s["reason"] for s in data["skipped"]}
    assert skipped == {"a/stranger": "app-not-installed", "a/unsound": "gate-unsound"}
    assert data["errors"] == []


def test_a_skipped_repo_with_a_gate_problem_still_shows_what_waits_on_jeff(
    world: WatchWorld,
) -> None:
    """Only a repo with no App is hidden: an unsound Gate does not hide its needs-jeff Tickets."""
    world.forge.add_repo("a/unsound", depot_toml=TOML, gate_problems=("no check",))
    world.forge.add_issue("a/unsound", 7, title="Stuck")
    world.forge.escalate_ticket("a/unsound", 7, "broke")
    world.write_config('repos = ["a/unsound"]\n')

    data = facts(world)

    assert [s["repo"] for s in data["skipped"]] == ["a/unsound"]
    assert [w["repo"] for w in data["waiting"]] == ["a/unsound"]


def test_the_table_names_the_skipped_repos(world: WatchWorld) -> None:
    """A person sees a Skipped repos section with the repo and why."""
    world.write_config(f'repos = ["{REPO}", "a/stranger"]\n')

    _, output = status(world)

    assert "Skipped repos" in output
    assert "app-not-installed" in output


# --- observe first (ticket #44): how often the Assessor agreed with Jeff --------------


def judged_pr(
    world: WatchWorld,
    number: int,
    verdict: Tier,
    *,
    merged_by: str = "jeffrichley",
    human_commits: int = 0,
    path: DecidingPath = DecidingPath.AUTO_MERGE_OFF,
    script_rules_fired: bool | None = None,
) -> PullRequestRef:
    """A merged Depot PR that the Assessor judged `verdict`, that Jeff then acted on."""
    pr = world.forge.add_merged_pr(
        REPO,
        number,
        tier=Tier.T2,
        merged_by=merged_by,
        human_commits=human_commits,
        merged_at=world.clock() - timedelta(minutes=number),
    )
    world.forge.record_decision(
        pr,
        DecisionRecord(
            tier=Tier.T2,
            path=path,
            classified_sha="a" * 40,
            assessed_tier=verdict,
            script_rules_fired=script_rules_fired,
        ),
    )
    return pr


def closed_pr(world: WatchWorld, number: int, verdict: Tier) -> None:
    """A Depot PR the Assessor judged `verdict` that Jeff closed unmerged."""
    pr = world.forge.add_open_pr(REPO, f"depot/{number}-x")
    ref = PullRequestRef(repo=REPO, number=pr.number)
    world.forge.set_tier(ref, Tier.T2, "why")
    world.forge.record_decision(
        ref,
        DecisionRecord(
            tier=Tier.T2,
            path=DecidingPath.AUTO_MERGE_OFF,
            classified_sha="a" * 40,
            assessed_tier=verdict,
        ),
    )
    world.forge.close_unmerged(pr)


def agreement(world: WatchWorld, *args: str) -> dict[str, Any]:
    [row] = facts(world, *args)["agreement"]
    assert row["repo"] == REPO
    return row  # type: ignore[no-any-return]  # a row of the JSON facts


def test_a_t1_verdict_jeff_merged_unchanged_agrees(world: WatchWorld) -> None:
    """T1 verdict, Jeff merged with no commit of his own: one of one."""
    judged_pr(world, 11, Tier.T1)

    assert (agreement(world)["agreed"], agreement(world)["judged"]) == (1, 1)


def test_a_t1_held_by_observe_mode_that_jeff_merged_unchanged_agrees(
    world: WatchWorld,
) -> None:
    """The Bar's own T1 label (held, not T2) is the verdict Jeff's call is compared to."""
    pr = world.forge.add_merged_pr(
        REPO,
        13,
        tier=Tier.T1,
        merged_by="jeffrichley",
        merged_at=world.clock() - timedelta(minutes=13),
    )
    world.forge.record_decision(
        pr,
        DecisionRecord(
            tier=Tier.T1,
            path=DecidingPath.ASSESSOR,
            classified_sha="a" * 40,
            assessed_tier=Tier.T1,
        ),
    )

    row = agreement(world)

    assert (row["agreed"], row["judged"]) == (1, 1)


def test_a_t1_verdict_jeff_changed_or_closed_disagrees(world: WatchWorld) -> None:
    """T1 verdict, Jeff pushed commits before merging, or closed it: no agreement."""
    judged_pr(world, 11, Tier.T1, human_commits=2)
    closed_pr(world, 12, Tier.T1)

    row = agreement(world)

    assert (row["agreed"], row["judged"]) == (0, 2)


def test_a_t2_verdict_jeff_changed_or_closed_agrees(world: WatchWorld) -> None:
    """T2 verdict, Jeff pushed commits or closed it: the Assessor was right."""
    judged_pr(world, 11, Tier.T2, human_commits=1)
    closed_pr(world, 12, Tier.T2)

    row = agreement(world)

    assert (row["agreed"], row["judged"]) == (2, 2)


def test_a_t2_verdict_jeff_merged_unchanged_disagrees(world: WatchWorld) -> None:
    """T2 verdict, Jeff merged it as it stood: over-escalation, no agreement."""
    judged_pr(world, 11, Tier.T2)

    row = agreement(world)

    assert (row["agreed"], row["judged"]) == (0, 1)


def test_a_verdict_on_a_pr_script_rules_made_t2_anyway_counts(
    world: WatchWorld,
) -> None:
    """Observe mode judges a Protected-path PR too, and Jeff's action is compared."""
    judged_pr(world, 11, Tier.T1, script_rules_fired=True)
    judged_pr(world, 12, Tier.T2, human_commits=1, script_rules_fired=True)

    row = agreement(world)

    assert (row["agreed"], row["judged"]) == (2, 2)


def test_prs_jeff_did_not_act_on_or_with_no_verdict_do_not_count(
    world: WatchWorld,
) -> None:
    """Depot's own merge, an open PR, an unclassified one and a rule-made T2 are skipped."""
    judged_pr(world, 11, Tier.T1, merged_by="depot[bot]")
    world.forge.add_open_pr(REPO, "depot/12-x")  # still open, unclassified
    still_open = world.forge.add_open_pr(REPO, "depot/13-x")
    world.forge.set_tier(
        PullRequestRef(repo=REPO, number=still_open.number), Tier.T2, "why"
    )
    world.forge.add_merged_pr(REPO, 14, tier=Tier.T2)  # no decision recorded
    by_rule = world.forge.add_merged_pr(REPO, 15, tier=Tier.T2)
    world.forge.record_decision(
        by_rule,
        DecisionRecord(
            tier=Tier.T2, path=DecidingPath.PROTECTED_PATH, classified_sha="a" * 40
        ),
    )

    row = agreement(world)

    assert (row["agreed"], row["judged"]) == (0, 0)


def test_a_decision_from_before_assessed_tier_counts_when_the_assessor_decided(
    world: WatchWorld,
) -> None:
    """An older record has no assessed_tier; its T1 on the Assessor path is the verdict."""
    pr = world.forge.add_merged_pr(REPO, 11, tier=Tier.T1)
    world.forge.record_decision(
        pr,
        DecisionRecord(
            tier=Tier.T1, path=DecidingPath.ASSESSOR, classified_sha="a" * 40
        ),
    )

    row = agreement(world)

    assert (row["agreed"], row["judged"]) == (1, 1)


def test_agreement_looks_at_the_last_30_depot_prs_and_says_so(
    world: WatchWorld,
) -> None:
    """The 31st-newest PR is out of the window; the output names the window."""
    for number in range(1, 32):  # 11 is newest ... 31 is oldest
        judged_pr(world, number, Tier.T1)

    row = agreement(world)
    _, output = status(world)

    assert (row["agreed"], row["judged"], row["window"]) == (30, 30, 30)
    assert "agreed 30 of 30" in output
    assert "last 30" in output


def test_the_table_shows_agreed_x_of_y_per_repo(world: WatchWorld) -> None:
    """A person reads `agreed 1 of 2` beside the repo."""
    judged_pr(world, 11, Tier.T1)
    judged_pr(world, 12, Tier.T2)

    _, output = status(world)

    assert "agreed 1 of 2" in output
