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
from depot.forge.base import PullRequestRef, Tier
from depot.hoststate import ImageBroken, LimitWait
from depot.watch import HostLock
from watch_world import REPO, WatchWorld, make_watch_world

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


def test_json_carries_all_five_sections(world: WatchWorld) -> None:
    """The JSON has the host, running, waiting, lanes and counts."""
    data = facts(world)

    assert set(data) >= {"host", "running", "waiting", "lanes", "counts"}
    assert data["counts"][0]["repo"] == REPO


def test_the_tables_name_each_section(world: WatchWorld) -> None:
    """A person sees the five sections by name."""
    code, output = status(world)

    assert code == 0
    for heading in ("Host", "Running", "Waiting on Jeff", "Merge lanes", "Counts"):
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


def test_a_repo_the_forge_cannot_read_is_reported_and_the_rest_still_show(
    world: WatchWorld,
) -> None:
    """One repo without the App is named in errors; the others still show."""
    world.write_config(f'repos = ["{REPO}", "a/stranger"]\n')

    data = facts(world)

    assert [c["repo"] for c in data["counts"]] == [REPO]
    assert "a/stranger" in data["errors"][0]
