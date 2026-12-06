"""Run failure handling: every way a run ends badly, through FakeForge and FakeRunner.

Limit hits, broken images and the hand-off back to line. Escalation of plain failures,
timeouts, setup failures, zero commits and conflicts is covered in `test_run.py`.
"""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

from conftest import FakeDocker
from depot.check import Services
from depot.cli import app
from depot.forge.base import TicketState
from depot.hoststate import FileHostState, ImageBroken, LimitWait
from dispatch_world import REPO, World, make_world

NOON = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)  # a Thursday
SESSION_HIT = "You've hit your session limit · resets 3:45pm"


@pytest.fixture
def world(cli: CliRunner, clock: Callable[[], datetime], tmp_path: Path) -> World:
    return make_world(cli, clock, tmp_path)


def build_image(world: World):
    services = Services(forge=world.forge, host_state=world.host_state)
    return world.cli.invoke(
        app,
        [
            "image",
            "build",
            "--claude-code-version",
            "2.1.0",
            "--plugin-version",
            "1.0.0",
        ],
        obj=services,
    )


def at(world: World, moment: datetime) -> None:
    world.clock = lambda: moment


# --- Labelling at claim time ----------------------------------------------------------


def test_a_failure_to_label_at_claim_time_gives_the_ticket_back(world: World) -> None:
    """Depot's own labelling trouble is no reason to send the Ticket to Jeff."""
    world.forge.fail_claim_labelling(REPO, 5)

    code, _ = world.run()

    assert code == 1
    assert world.state() is TicketState.UNCLAIMED
    assert world.forge.escalation_reason(REPO, 5) is None
    assert world.forge.release_reason(REPO, 5) is not None
    assert world.forge.pull_requests() == []


# --- Max limit hit ---------------------------------------------------------------------


@pytest.mark.parametrize("seen_in_output", [True, False])
def test_a_limit_hit_releases_the_claim_and_never_escalates(
    world: World, *, seen_in_output: bool
) -> None:
    """Whether the output hook or only the tail saw it: unclaimed, no escalation, no PR."""
    world.runner.script_limit_hit(SESSION_HIT, seen_in_output=seen_in_output)

    code, _ = world.run()

    assert code == 1
    assert world.state() is TicketState.UNCLAIMED
    assert world.forge.escalation_reason(REPO, 5) is None
    assert world.forge.release_reason(REPO, 5) is not None
    assert world.forge.pull_requests() == []
    assert world.forge.count_running(REPO) == 0


@pytest.mark.parametrize(
    ("message", "resumes_at"),
    [
        (SESSION_HIT, datetime(2026, 12, 3, 15, 45, tzinfo=UTC)),
        # Already past today, so tomorrow.
        (
            "You've hit your session limit · resets 9am",
            datetime(2026, 12, 4, 9, tzinfo=UTC),
        ),
        # The weekly limit names a weekday; Thursday the 3rd to Monday the 7th.
        (
            "You've hit your weekly limit · resets Mon 12:00am",
            datetime(2026, 12, 7, 0, 0, tzinfo=UTC),
        ),
        (
            "You've hit your Opus limit · resets 12pm",
            datetime(2026, 12, 4, 12, tzinfo=UTC),
        ),
        # No reset time to read: wait an hour.
        ("You've hit your session limit", NOON + timedelta(hours=1)),
    ],
)
def test_a_limit_hit_starts_a_limit_wait_until_the_reset(
    world: World, message: str, resumes_at: datetime
) -> None:
    """The reset time in the message is when claiming may resume, read for the host."""
    world.runner.script_limit_hit(message)

    world.run()

    wait = world.host_state.limit_wait(NOON)
    assert wait is not None
    assert wait.until == resumes_at
    assert message.split(" · ")[0] in wait.message


def test_while_a_limit_wait_lasts_nothing_is_claimed(world: World) -> None:
    """A second Ticket is refused untouched during the wait, even with --force."""
    world.forge.add_issue(REPO, 6)
    world.runner.script_limit_hit(SESSION_HIT)
    world.run()
    runs_before = len(world.runner.requests)

    code, output = world.run("--force", ticket=f"{REPO}#6")

    assert code == 1
    assert "Limit wait" in output
    assert "15:45" in output
    assert world.state(6) is TicketState.UNCLAIMED
    assert len(world.runner.requests) == runs_before


def test_after_the_reset_claiming_resumes(world: World) -> None:
    """Past the reset time the same Ticket runs and opens its PR."""
    world.runner.script_limit_hit(SESSION_HIT)
    world.run()
    at(world, datetime(2026, 12, 3, 15, 46, tzinfo=UTC))
    world.runner.script_success()

    code, _ = world.run()

    assert code == 0
    assert world.state() is TicketState.IN_REVIEW


def test_a_limit_wait_survives_a_restart(tmp_path: Path) -> None:
    """The wait is kept in a file, so a new process still honours it until it ends."""
    path = tmp_path / "state" / "host.json"
    wait = LimitWait(until=NOON + timedelta(hours=3), message=SESSION_HIT)
    FileHostState(path).start_limit_wait(wait)

    restarted = FileHostState(path)

    assert restarted.limit_wait(NOON) == wait
    assert restarted.limit_wait(NOON + timedelta(hours=4)) is None


def test_an_earlier_reset_never_shortens_a_wait(tmp_path: Path) -> None:
    """Two hits in a row keep the later reset."""
    state = FileHostState(tmp_path / "host.json")
    state.start_limit_wait(LimitWait(NOON + timedelta(hours=5), "later"))
    state.start_limit_wait(LimitWait(NOON + timedelta(hours=1), "sooner"))

    wait = state.limit_wait(NOON)

    assert wait is not None
    assert wait.message == "later"


def test_a_missing_or_garbled_state_file_means_no_wait(tmp_path: Path) -> None:
    """Nothing to read, or nothing readable, is no wait."""
    garbled = tmp_path / "host.json"
    garbled.write_text("{not json")

    assert FileHostState(tmp_path / "absent.json").limit_wait(NOON) is None
    assert FileHostState(garbled).limit_wait(NOON) is None


def test_an_agent_failure_that_is_not_a_limit_still_escalates(world: World) -> None:
    """A failure whose tail only resembles a limit message is the Ticket's, not the host's."""
    world.runner.script_failure()

    world.run()

    assert world.state() is TicketState.NEEDS_JEFF
    assert world.host_state.limit_wait(NOON) is None


# --- Skill-load failure ----------------------------------------------------------------


def test_a_broken_image_releases_the_claim_without_escalating_the_ticket(
    world: World,
) -> None:
    """The image blames itself: the Ticket goes back in line, and no PR opens."""
    world.runner.script_image_broken()

    code, _ = world.run()

    assert code == 1
    assert world.state() is TicketState.UNCLAIMED
    assert world.forge.escalation_reason(REPO, 5) is None
    assert world.forge.pull_requests() == []


def test_a_broken_image_latches_and_tells_jeff_on_the_ticket(world: World) -> None:
    """The latch holds the reason and time; one comment on the Ticket mentions the host."""
    world.runner.script_image_broken()

    world.run()

    broken = world.host_state.image_broken()
    assert broken is not None
    assert "mattpocock-skills" in broken.reason
    assert broken.at == NOON
    [note] = world.forge.owner_notes(REPO, 5)
    assert "test-host" in note
    assert "depot image build" in note
    assert "mattpocock-skills" in note
    assert world.forge.mentions(REPO) == ["ticket#5"]


def test_a_broken_image_stops_claiming_until_a_build_passes(
    world: World, fake_docker: FakeDocker
) -> None:
    """A failed build leaves the latch; a passing one clears it and claiming resumes."""
    world.runner.script_image_broken()
    world.run()
    runs_before = len(world.runner.requests)

    code, output = world.run()

    assert code == 1
    assert "image broken" in output
    assert len(world.runner.requests) == runs_before

    fake_docker.script_init_line(plugins=[])
    assert build_image(world).exit_code == 1
    assert world.host_state.image_broken() is not None

    fake_docker.script_init_line(plugins=["mattpocock-skills"])
    assert build_image(world).exit_code == 0
    assert world.host_state.image_broken() is None
    world.runner.script_success()
    code, _ = world.run()

    assert code == 0
    assert world.state() is TicketState.IN_REVIEW


def test_the_latch_survives_a_restart(world: World, tmp_path: Path) -> None:
    """A FileHostState reads the latch back from its file; clearing it removes it."""
    path = tmp_path / "host.json"
    FileHostState(path).set_image_broken(ImageBroken("no plugin", NOON))

    assert FileHostState(path).image_broken() == ImageBroken("no plugin", NOON)
    FileHostState(path).clear_image_broken()
    assert FileHostState(path).image_broken() is None


def test_a_build_elsewhere_clears_the_latch_a_daemon_holds(tmp_path: Path) -> None:
    """The daemon's FileHostState sees a clear made by another process, and a write keeps it."""
    path = tmp_path / "host.json"
    daemon = FileHostState(path)
    daemon.set_image_broken(ImageBroken("no plugin", NOON))
    FileHostState(path).clear_image_broken()

    daemon.record_poll(NOON)

    assert daemon.image_broken() is None


# --- Back in line, timeouts ------------------------------------------------------------


def test_removing_needs_jeff_puts_an_escalated_ticket_back_in_line(
    world: World,
) -> None:
    """Jeff clears the label and the Ticket runs again."""
    world.runner.script_failure()
    world.run()
    assert world.state() is TicketState.NEEDS_JEFF

    world.forge.remove_needs_jeff(REPO, 5)
    world.runner.script_success()
    code, _ = world.run()

    assert code == 0
    assert world.state() is TicketState.IN_REVIEW


def test_the_agent_bounds_come_from_the_host_config(world: World) -> None:
    """agent_wall 45m and agent_silence 10m by default reach the Runner."""
    world.runner.script_success()

    world.run()

    [request] = world.runner.requests
    assert (request.agent_wall, request.agent_silence) == (45 * 60, 10 * 60)


def test_a_prune_failure_survives_a_restart(tmp_path: Path) -> None:
    """`depot status` runs in another process, so the error is in the file."""
    path = tmp_path / "host.json"
    FileHostState(path).set_transcript_prune_error("disk gone")

    assert FileHostState(path).transcript_prune_error() == "disk gone"
