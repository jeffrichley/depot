"""`depot watch`: the daemon loop, driven through the CLI with FakeForge and FakeRunner.

Tests assert the facts the daemon leaves behind (Ticket states, PRs, what the Runner was
handed or asked to reap), never label strings or call order.
"""

import logging
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

from depot.config import HostConfig, load_host_config
from depot.forge.base import TicketState
from depot.hoststate import ImageBroken, LimitWait
from depot.runner.base import ImplementReport, ImplementRequest
from depot.runner.fake import FakeRunner
from depot.watch import (
    Daemon,
    HostLock,
    PollContext,
    TimerWake,
)
from watch_world import (
    REPO,
    TOML,
    CrashingRunner,
    InlineExecutor,
    WatchWorld,
    make_watch_world,
)


@pytest.fixture
def world(cli: CliRunner, clock: Callable[[], datetime], tmp_path: Path) -> WatchWorld:
    return make_watch_world(cli, clock, tmp_path)


# --- one per host ---------------------------------------------------------------------


def test_a_second_watch_on_the_same_host_refuses_to_start(world: WatchWorld) -> None:
    """While one daemon holds the host lock, another exits 1 without polling."""
    world.add_ticket(1)

    with HostLock(world.lock):
        code, output = world.watch()

    assert code == 1
    assert "depot watch" in output
    assert world.state(1) is TicketState.UNCLAIMED


def test_the_lock_is_free_again_once_the_daemon_stops(world: WatchWorld) -> None:
    """A clean stop releases the lock, so the next `depot watch` starts."""
    world.watch()

    code, _ = world.watch()

    assert code == 0


# --- polling and the Watch list -------------------------------------------------------


def test_a_poll_claims_ready_tickets_and_each_reaches_a_pr(world: WatchWorld) -> None:
    """The daemon uses the `depot run` path: claim, run, push, PR, Ticket in review."""
    world.add_ticket(1)
    world.add_ticket(2)

    code, _ = world.watch()

    assert code == 0
    assert len(world.forge.pull_requests()) == 2
    assert {world.state(1), world.state(2)} == {TicketState.IN_REVIEW}
    assert {p.branch.split("-")[0] for p in world.forge.pull_requests()} == {
        "depot/1",
        "depot/2",
    }


def test_three_first_claims_on_a_fresh_repo_all_succeed(world: WatchWorld) -> None:
    """Parallel first claims race to create the running label: none is escalated."""
    world.write_config(f'repos = ["{REPO}"]\nmax_concurrency = 3\n')
    for number in (1, 2, 3):
        world.add_ticket(number)

    world.watch(runner=None)

    assert {world.state(n) for n in (1, 2, 3)} == {TicketState.IN_REVIEW}
    assert len(world.forge.pull_requests()) == 3
    assert all(world.forge.escalation_reason(REPO, n) is None for n in (1, 2, 3))


def test_a_poll_claims_no_more_than_max_concurrency_allows(world: WatchWorld) -> None:
    """With max_concurrency 2 and one Ticket already running, only one more is claimed."""
    world.forge.set_running(REPO, 1)
    for number in (1, 2, 3):
        world.add_ticket(number)

    world.watch()

    assert len(world.forge.pull_requests()) == 1


def test_a_ticket_whose_pr_was_closed_unmerged_goes_back_in_line(
    world: WatchWorld,
) -> None:
    """Jeff closes the PR without merging: the next poll runs the Ticket again."""
    world.add_ticket(1)
    world.watch()
    [pr] = world.forge.pull_requests()
    assert world.state(1) is TicketState.IN_REVIEW
    world.forge.close_unmerged(pr)

    world.watch()

    assert len(world.runner.requests) == 2
    assert world.forge.find_open_pr(REPO, 1) is not None


def test_a_ticket_with_an_open_pr_stays_in_review(world: WatchWorld) -> None:
    """Only a closed PR frees its Ticket: an open one keeps it in review."""
    world.add_ticket(1)
    world.watch()

    world.watch()

    assert len(world.runner.requests) == 1
    assert world.state(1) is TicketState.IN_REVIEW


def test_a_ticket_already_run_is_not_run_again_on_the_next_poll(
    world: WatchWorld,
) -> None:
    """Once a Ticket is in review, later polls leave it alone."""
    world.add_ticket(1)

    world.watch(polls=3)

    assert len(world.runner.requests) == 1


def test_editing_the_watch_list_takes_effect_on_the_next_poll(
    world: WatchWorld,
) -> None:
    """A repo added to the host file between polls is worked without a restart."""
    other = "jeffrichley/second"
    world.forge.add_repo(other, depot_toml="")
    world.add_ticket(7, repo=other)
    world.wake.actions.append(
        lambda: world.write_config(f'repos = ["{REPO}", "{other}"]\n')
    )

    world.watch(polls=2)

    assert world.state(7, other) is TicketState.IN_REVIEW


def test_removing_a_repo_stops_new_claims_in_it(world: WatchWorld) -> None:
    """A repo taken off the Watch list mid-run gets no new claims; its Tickets stay put."""
    other = "jeffrichley/second"
    world.forge.add_repo(other, depot_toml="")
    world.write_config(f'repos = ["{REPO}", "{other}"]\n')

    def drop_the_repo_and_add_a_ticket() -> None:
        world.write_config(f'repos = ["{REPO}"]\n')
        world.add_ticket(9, repo=other)

    world.wake.actions.append(drop_the_repo_and_add_a_ticket)

    world.watch(polls=2)

    assert world.state(9, other) is TicketState.UNCLAIMED


def test_an_invalid_host_file_claims_nothing_that_poll_and_logs_loudly(
    world: WatchWorld, caplog: pytest.LogCaptureFixture
) -> None:
    """A typo mid-run costs one poll, is logged at error, and the next poll recovers."""
    during_typo: list[TicketState] = []

    def typo_and_a_ticket() -> None:
        world.write_config("repos = oops")
        world.add_ticket(1)

    def note_then_fix() -> None:
        during_typo.append(world.state(1))
        world.write_config(f'repos = ["{REPO}"]\n')

    world.wake.actions += [typo_and_a_ticket, note_then_fix]
    caplog.set_level(logging.ERROR, logger="depot.watch")

    world.watch(polls=3)

    assert during_typo == [TicketState.UNCLAIMED]
    assert any("invalid" in r.message for r in caplog.records)
    assert world.state(1) is TicketState.IN_REVIEW


def test_an_invalid_host_file_at_startup_exits_2(world: WatchWorld) -> None:
    """Startup refuses a host file it cannot read, before taking the lock."""
    world.write_config("repos = oops")

    code, _ = world.watch()

    assert code == 2


def test_a_repo_without_the_app_is_skipped_until_the_app_appears(
    world: WatchWorld,
) -> None:
    """The other repo is claimed at once; the stranger is picked up the poll after the App appears."""
    stranger = "jeffrichley/stranger"
    world.write_config(f'repos = ["{stranger}", "{REPO}"]\nmax_concurrency = 2\n')
    world.add_ticket(1)
    during: list[bool] = []

    def install_the_app() -> None:
        during.append(world.state(1) is not TicketState.UNCLAIMED)
        world.forge.add_repo(stranger, depot_toml=TOML)
        world.add_ticket(2, repo=stranger)

    world.wake.actions.append(install_the_app)

    code, _ = world.watch(polls=2)

    assert code == 0
    assert world.state(1) is not TicketState.UNCLAIMED
    assert during == [True]  # the working repo was claimed while the stranger waited
    assert world.state(2, stranger) is not TicketState.UNCLAIMED


def test_a_skipped_repo_is_logged_once_not_every_poll(
    world: WatchWorld, caplog: pytest.LogCaptureFixture
) -> None:
    """The same skip on poll after poll logs a single warning."""
    stranger = "jeffrichley/stranger"
    world.write_config(f'repos = ["{stranger}", "{REPO}"]\n')

    with caplog.at_level(logging.WARNING, logger="depot.watch"):
        world.watch(polls=3)

    assert (
        len(
            [
                r
                for r in caplog.records
                if r.getMessage().startswith(f"skipping {stranger}")
            ]
        )
        == 1
    )


def test_startup_refuses_when_the_app_is_on_no_watch_list_repo(
    world: WatchWorld,
) -> None:
    """With the App on none of the Watch list repos the daemon exits 1, naming them."""
    stranger = "jeffrichley/stranger"
    world.write_config(f'repos = ["{stranger}"]\n')

    code, output = world.watch()

    assert code == 1
    assert stranger in output


def test_a_repo_without_depot_toml_is_skipped(world: WatchWorld) -> None:
    """No valid depot.toml on the default branch: nothing is claimed there."""
    bare = "jeffrichley/bare"
    world.forge.add_repo(bare)
    world.write_config(f'repos = ["{bare}"]\n')
    world.add_ticket(1, repo=bare)

    world.watch()

    assert world.state(1, bare) is TicketState.UNCLAIMED


def test_a_repo_failing_its_gate_check_is_skipped(world: WatchWorld) -> None:
    """A repo whose Gate config is unsound gets no claims, however ready its Tickets."""
    soft = "jeffrichley/soft"
    world.forge.add_repo(soft, depot_toml="", gate_problems=("strict is off",))
    world.write_config(f'repos = ["{soft}"]\n')
    world.add_ticket(1, repo=soft)

    world.watch()

    assert world.state(1, soft) is TicketState.UNCLAIMED


def test_the_daemon_sleeps_the_hosts_poll_interval_between_polls(
    world: WatchWorld,
) -> None:
    """The wait between polls is the host file's poll_interval, re-read each time."""
    world.wake.actions.append(
        lambda: world.write_config(f'repos = ["{REPO}"]\npoll_interval = 3\n')
    )

    world.watch(polls=3)

    assert world.wake.waits == [7, 3]


# --- stopping claims ------------------------------------------------------------------


def test_a_limit_wait_stops_claiming(world: WatchWorld) -> None:
    """After a Max limit hit, no Ticket is claimed until the reset has passed."""
    world.add_ticket(1)
    world.host_state.start_limit_wait(
        LimitWait(world.clock().replace(hour=23), "resets 11pm")
    )

    world.watch()

    assert world.state(1) is TicketState.UNCLAIMED
    assert world.runner.requests == []


def test_the_image_broken_latch_stops_claiming_until_it_is_cleared(
    world: WatchWorld,
) -> None:
    """While the latch is set nothing is claimed, and no Forge read is needed; clearing resumes."""
    world.add_ticket(1)
    world.host_state.set_image_broken(ImageBroken("no plugin", world.clock()))
    world.wake.actions.append(world.host_state.clear_image_broken)

    world.watch(polls=2)

    assert world.state(1) is TicketState.IN_REVIEW
    assert len(world.runner.requests) == 1


def test_a_missing_image_claims_nothing_and_hints_at_the_build(
    world: WatchWorld, caplog: pytest.LogCaptureFixture
) -> None:
    """With no sandbox image the poll claims nothing and says how to build one."""
    world.add_ticket(1)
    world.runner.script_unavailable("no sandbox image")
    caplog.set_level(logging.ERROR, logger="depot.watch")

    world.watch()

    assert world.state(1) is TicketState.UNCLAIMED
    assert "depot image build" in caplog.text


# --- orphans and reaping --------------------------------------------------------------


def test_a_killed_daemon_is_recovered_on_restart_without_running_a_ticket_twice(
    world: WatchWorld,
) -> None:
    """The core test: crash after the claim, restart, and the Ticket is settled, not rerun."""
    world.add_ticket(1)
    world.add_ticket(2)
    crashing = CrashingRunner()

    world.watch(runner=crashing)  # both runs die after claiming
    assert world.state(1) is TicketState.RUNNING
    code, _ = world.watch(polls=2)  # restart: a fresh daemon on a fresh runner

    assert code == 0
    assert len(crashing.requests) == 2  # the dead daemon ran each exactly once
    assert world.runner.requests == []  # the restarted one ran nothing
    assert {world.state(1), world.state(2)} == {TicketState.NEEDS_JEFF}
    assert world.forge.escalation_reason(REPO, 1) is not None


def test_an_orphan_with_an_open_pr_goes_to_review_not_escalation(
    world: WatchWorld,
) -> None:
    """If the dead run had already opened its PR, the Ticket is in review."""
    world.leave_orphan(1, "aaaa1111")
    world.forge.add_open_pr(REPO, "depot/1-aaaa1111")

    world.watch()

    assert world.state(1) is TicketState.IN_REVIEW
    assert world.runner.requests == []


def test_a_ticket_claimed_by_another_host_is_left_alone(world: WatchWorld) -> None:
    """Another host's running Ticket is neither settled nor reaped."""
    world.leave_orphan(1, "bbbb2222", host="elsewhere")

    world.watch()

    assert world.state(1) is TicketState.RUNNING
    assert world.runner.reaped == []


def test_only_run_ids_from_this_hosts_claims_are_reaped(world: WatchWorld) -> None:
    """Reaping names exactly this host's orphaned run ids and nothing else."""
    world.leave_orphan(1, "aaaa1111")
    world.leave_orphan(2, "bbbb2222", host="elsewhere")
    world.leave_orphan(3, "cccc3333")

    world.watch()

    assert sorted(world.runner.reaped) == ["aaaa1111", "cccc3333"]


def test_recovery_happens_once_per_start_not_every_poll(world: WatchWorld) -> None:
    """A claim written after startup is a live run to the daemon, not an orphan."""
    world.wake.actions.append(lambda: world.leave_orphan(1, "aaaa1111"))

    world.watch(polls=3)

    assert world.state(1) is TicketState.RUNNING
    assert world.runner.reaped == []


# --- the loop's plug-in points --------------------------------------------------------


def make_daemon(world: WatchWorld, **kwargs: object) -> Daemon:
    return Daemon(
        load_host=lambda: load_host_config(world.config),
        forge=world.forge,
        runner=world.runner,
        host_name=world.host_name,
        host_state=world.host_state,
        clock=world.clock,
        **kwargs,  # type: ignore[arg-type]  # the Daemon keyword arguments in every caller
    )


def test_poll_steps_run_in_order_and_a_failing_step_does_not_stop_the_rest(
    world: WatchWorld,
) -> None:
    """Later tickets add steps (lane, revert scan, image refresh); one raising is isolated."""
    seen: list[str] = []

    def first(ctx: PollContext) -> None:
        seen.append(f"first:{ctx.host.max_concurrency}")

    def broken(_ctx: PollContext) -> None:
        raise RuntimeError("scan blew up")

    def last(_ctx: PollContext) -> None:
        seen.append("last")

    daemon = make_daemon(world, steps=[first, broken, last])

    daemon.poll()

    assert seen == ["first:2", "last"]


def test_a_step_can_be_added_around_the_claim_step(world: WatchWorld) -> None:
    """The Merge lane will go before `claim_step`; steps is a plain list to insert into."""
    world.add_ticket(1)
    seen: list[str] = []
    daemon = make_daemon(world, executor=InlineExecutor())
    daemon.steps.insert(0, lambda _ctx: seen.append(f"before:{world.state(1).value}"))
    daemon.steps.append(lambda _ctx: seen.append(f"after:{world.state(1).value}"))

    daemon.poll()

    assert seen == ["before:unclaimed", "after:in_review"]


def test_a_trigger_wakes_the_sleeping_daemon_before_the_interval(
    world: WatchWorld,
) -> None:
    """A webhook handler's trigger ends the wait at once; the interval is the fallback."""
    wake = TimerWake()
    finished = threading.Event()

    def sleeper() -> None:
        wake.wait(30)
        finished.set()

    thread = threading.Thread(target=sleeper)
    thread.start()
    wake.trigger()

    assert finished.wait(timeout=5)
    thread.join()


def test_a_wait_with_no_trigger_returns_after_the_timeout() -> None:
    """With no trigger the wait is just the interval."""
    TimerWake().wait(0.01)


class BlockingRunner(FakeRunner):
    """Holds each run open until released, to observe concurrent runs."""

    def __init__(self) -> None:
        super().__init__()
        self.started = threading.Barrier(2, timeout=10)
        self.release = threading.Event()
        self.lock = threading.Lock()

    def implement(self, request: ImplementRequest) -> ImplementReport:
        self.started.wait()
        self.release.wait(10)
        with self.lock:
            return super().implement(request)


def test_two_tickets_run_concurrently_and_a_running_one_is_not_claimed_twice(
    world: WatchWorld,
) -> None:
    """Both Tickets are in flight at once (the barrier needs both); a re-poll adds nothing."""
    world.add_ticket(1)
    world.add_ticket(2)
    runner = BlockingRunner()
    world.runner = runner
    executor = ThreadPoolExecutor(max_workers=4)
    daemon = make_daemon(world, executor=executor)

    daemon.poll()
    daemon.poll()  # both still in flight: nothing more to dispatch
    runner.release.set()
    daemon.wait_idle()
    daemon.shutdown()

    assert len(runner.requests) == 2
    assert len(world.forge.pull_requests()) == 2


def test_host_config_type_is_what_steps_receive(world: WatchWorld) -> None:
    """A step sees this poll's validated host config, so edits apply from the next poll."""
    got: list[HostConfig] = []
    daemon = make_daemon(world, steps=[lambda ctx: got.append(ctx.host)])

    daemon.poll()

    assert got[0].repos == (REPO,)


def test_watch_start_prunes_transcripts_older_than_thirty_days(
    world: WatchWorld,
) -> None:
    """The first poll prunes once; later polls leave transcripts alone."""
    world.watch(polls=3)

    assert world.runner.prunes == [world.clock() - timedelta(days=30)]


def test_a_failed_prune_does_not_stop_the_poll_and_shows_in_status(
    world: WatchWorld,
) -> None:
    """A prune that fails is recorded for `depot status`, and Tickets still run."""
    world.add_ticket(1)
    world.runner.script_prune_failure("disk gone")

    world.watch()

    assert world.runner.requests  # the Ticket still ran
    assert "disk gone" in (world.host_state.transcript_prune_error() or "")


def test_a_later_successful_prune_clears_the_recorded_failure(
    world: WatchWorld,
) -> None:
    """A prune that passes on restart removes the status line a failed one left."""
    world.host_state.set_transcript_prune_error("disk gone")

    world.watch()

    assert world.host_state.transcript_prune_error() is None


def test_a_recovered_orphan_escalation_names_the_runs_transcript(
    world: WatchWorld,
) -> None:
    """The dead run's record is the one thing Jeff wants after a restart."""
    world.leave_orphan(1, "aaaa1111")

    world.watch()

    reason = world.forge.escalation_reason(REPO, 1) or ""
    assert world.runner.transcript_path(REPO, "aaaa1111") in reason
