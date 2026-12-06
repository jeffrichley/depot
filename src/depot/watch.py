"""`depot watch`: the daemon loop over the same run path as `depot run`.

One `Daemon` per host, held by a lockfile. Each `poll` re-reads the host config, then
runs its **steps** in order. The first four are `lane_step` (the Merge lane), `release_step` (Tickets whose PR
was closed unmerged go back in line), `bar_step` (PRs no Tier has been given yet get the
Bar) and `claim_step`, which selects Tickets and hands
each to `run_ticket` on a worker thread, the very function `depot run` calls, so
claim, guard, failure handling and the PR are never forked.

Later work plugs into the loop without touching it:

- a **step** is `Callable[[PollContext], None]`; the Merge lane (`lane_step`, run before
  `claim_step` so its head takes the next free slot ahead of new Tickets), the Revert
  scan and the daily image refresh each become one, added to `Daemon.steps`;
- a **wake** is what the daemon sleeps on between polls; a webhook receiver triggers it
  to poll at once, and the interval stays the fallback.
"""

import fcntl
import logging
import os
import threading
from collections.abc import Callable, Sequence
from concurrent.futures import Executor, Future, ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from types import TracebackType
from typing import Protocol, Self

from depot import image as sandbox_image
from depot.assessor import RunnerAssessor
from depot.bar import load_repo_config, run_bar
from depot.config import ConfigError, HostConfig
from depot.dispatch import RunRefusedError, claiming_stopped, run_ticket
from depot.forge.base import (
    Forge,
    ForgeError,
    LanePR,
    PullRequest,
    PullRequestRef,
    RunningTicket,
    TicketState,
    Tier,
    ticket_of_branch,
)
from depot.hoststate import HostState
from depot.lane import ConflictHandler, MergeLane
from depot.resolver import resolve_conflict
from depot.runner.base import Runner, RunnerError
from depot.selector import RepoSkip, RepoSkipReason, build_plan

log = logging.getLogger("depot.watch")

# How long a run's transcript is kept on the host.
TRANSCRIPT_KEEP = timedelta(days=30)


class AlreadyWatchingError(Exception):
    """Another `depot watch` holds this host's lock."""


def default_lock_path() -> Path:
    """`watch.lock` under Depot's XDG state home."""
    state = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(state) / "depot" / "watch.lock"


class HostLock:
    """An exclusive, non-blocking lock on a file; the OS drops it if the holder dies."""

    def __init__(self, path: Path) -> None:
        """Name the lock file; nothing is locked until `__enter__`."""
        self._path = path
        self._fd: int | None = None

    def __enter__(self) -> Self:
        """Take the lock.

        Raises:
            AlreadyWatchingError: Another process holds it.
        """
        self._path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self._path, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            raise AlreadyWatchingError(
                f"another `depot watch` holds {self._path}"
            ) from None
        os.ftruncate(fd, 0)
        os.write(fd, str(os.getpid()).encode())  # `depot status` names the holder
        self._fd = fd
        return self

    def __exit__(
        self,
        _exc_type: type[BaseException] | None,
        _exc: BaseException | None,
        _tb: TracebackType | None,
    ) -> None:
        """Release the lock."""
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None


class Wake(Protocol):
    """What the daemon sleeps on between polls."""

    def wait(self, timeout: float) -> None:
        """Return when triggered, or after `timeout` seconds."""
        ...


class TimerWake:
    """A `Wake` that sleeps up to the interval and returns early on `trigger`."""

    def __init__(self) -> None:
        """Start untriggered."""
        self._event = threading.Event()

    def trigger(self) -> None:
        """Wake the daemon now (a webhook handler calls this)."""
        self._event.set()

    def wait(self, timeout: float) -> None:
        """Sleep until triggered or `timeout`; a trigger is consumed."""
        self._event.wait(timeout)
        self._event.clear()


@dataclass(frozen=True)
class PollContext:
    """What a poll step gets: this poll's host config and the daemon's collaborators."""

    host: HostConfig
    forge: Forge
    runner: Runner
    host_name: str
    host_state: HostState
    clock: Callable[[], datetime]


PollStep = Callable[[PollContext], None]


@dataclass(frozen=True)
class Recovered:
    """An orphan found at startup: claimed by this host with no live run."""

    repo: str
    number: int
    run_id: str
    in_review: bool


class Daemon:
    """Polls the Watch list and runs Tickets in the background."""

    def __init__(  # noqa: PLR0913 - the injected pieces of a host's daemon
        self,
        *,
        load_host: Callable[[], HostConfig],
        forge: Forge,
        runner: Runner,
        host_name: str,
        host_state: HostState,
        clock: Callable[[], datetime],
        executor: Executor | None = None,
        wake: Wake | None = None,
        steps: Sequence[PollStep] | None = None,
    ) -> None:
        """Wire the daemon; `steps` defaults to the lane, release, bar and claim steps."""
        self._load_host = load_host
        self._forge = forge
        self._runner = runner
        self._host_name = host_name
        self._host_state = host_state
        self._clock = clock
        self._executor = executor or ThreadPoolExecutor(thread_name_prefix="depot-run")
        self._wake = wake or TimerWake()
        self._lock = threading.Lock()
        self._inflight: dict[tuple[str, int], Future[None]] = {}
        self._recovered = False
        self._skip_logged: dict[str, tuple[RepoSkipReason, str]] = {}
        # Merge lane (ticket #35): at most one advance per repo at a time.
        self._lane_busy: dict[str, Future[None]] = {}
        self.on_conflict: ConflictHandler = resolve_conflict  # Resolver (ticket #36)
        self.steps: list[PollStep] = (
            [self.lane_step, self.release_step, self.bar_step, self.claim_step]
            if steps is None
            else list(steps)
        )

    # --- The loop ---

    def poll(self) -> None:
        """One poll: re-read the host config, recover orphans once, run each step.

        An invalid host config claims nothing and is logged loudly. A step that raises
        is logged and the rest still run, so one broken step never stops the loop.
        """
        try:
            host = self._load_host()
        except ConfigError as error:
            log.error("host config is invalid, so this poll claims nothing: %s", error)
            return
        self._host_state.record_poll(self._clock())  # `depot status` shows it
        ctx = PollContext(
            host,
            self._forge,
            self._runner,
            self._host_name,
            self._host_state,
            self._clock,
        )
        if not self._recovered:
            self._recovered = True
            self.recover(host)
            self.prune_transcripts()
        for step in list(self.steps):
            try:
                step(ctx)
            except Exception:
                log.exception("poll step %s failed", getattr(step, "__name__", step))

    def serve(
        self,
        stop: threading.Event,
        interval: Callable[[], float],
        max_polls: int | None = None,
    ) -> None:
        """Poll, then sleep on the wake, until `stop` is set or `max_polls` is reached.

        `interval` is read each time, so a changed `poll_interval` takes effect.
        """
        polls = 0
        while not stop.is_set():
            self.poll()
            polls += 1
            if max_polls is not None and polls >= max_polls:
                return
            self._wake.wait(interval())

    def wait_idle(self) -> None:
        """Block until every dispatched run has finished."""
        with self._lock:
            pending = [*self._inflight.values(), *self._lane_busy.values()]
        for future in pending:
            future.exception()

    def shutdown(self) -> None:
        """Let in-flight runs finish, then stop the workers."""
        self._executor.shutdown(wait=True)

    # --- Startup recovery ---

    def prune_transcripts(self) -> None:
        """Delete run transcripts older than `TRANSCRIPT_KEEP`; a failure shows in `depot status`."""
        try:
            removed = self._runner.prune_transcripts(self._clock() - TRANSCRIPT_KEEP)
        except RunnerError as error:
            log.error("cannot prune transcripts: %s", error)
            self._host_state.set_transcript_prune_error(str(error))
            return
        self._host_state.set_transcript_prune_error(None)
        if removed:
            log.info("pruned %s old run transcripts", removed)

    def recover(self, host: HostConfig) -> list[Recovered]:
        """Settle every Ticket this host left running, then reap only its runs.

        At startup nothing of this process is running, so a `running` Ticket whose
        claim names this host is an orphan: its PR exists (in review) or it does not
        (escalated). Tickets claimed by another host are left alone, and only run ids
        named in this host's own claims are reaped.
        """
        recovered: list[Recovered] = []
        for repo in host.repos:
            try:
                mine = [
                    t
                    for t in self._forge.running_tickets(repo)
                    if t.claim.host == self._host_name
                ]
            except ForgeError as error:
                log.error("cannot look for orphans in %s: %s", repo, error)
                continue
            for ticket in mine:
                try:
                    recovered.append(self._settle_orphan(ticket))
                except (ForgeError, RunnerError) as error:
                    log.error("cannot recover %s#%s: %s", repo, ticket.number, error)
        return recovered

    def _settle_orphan(self, orphan: RunningTicket) -> Recovered:
        repo, number, run_id = orphan.repo, orphan.number, orphan.claim.run_id
        pr = self._forge.find_open_pr(repo, number)
        if pr is not None:
            self._forge.move_to_review(repo, number)
        else:
            self._forge.escalate_ticket(
                repo,
                number,
                f"Depot restarted on {self._host_name} while run `{run_id}` was "
                "running this Ticket, and no PR was opened. Remove the label to retry."
                f"\n\nTranscript: `{self._runner.transcript_path(repo, run_id)}`",
            )
        log.warning(
            "recovered orphan %s#%s (run %s): %s",
            repo,
            number,
            run_id,
            "in review" if pr else "escalated",
        )
        self._runner.reap(run_id)
        return Recovered(repo, number, run_id, in_review=pr is not None)

    # --- The release step ---

    def release_step(self, ctx: PollContext) -> None:
        """Put Tickets whose PR was closed unmerged back in line, before claims run."""
        for repo in ctx.host.repos:
            try:
                released = ctx.forge.release_closed_reviews(repo)
            except ForgeError as error:
                log.error("cannot release closed reviews on %s: %s", repo, error)
                continue
            for number in released:
                log.info(
                    "%s#%s: its PR was closed unmerged; back in line", repo, number
                )

    # --- The Bar step ---

    def bar_step(self, ctx: PollContext) -> None:
        """Run the Bar on every Depot PR that has no Tier yet.

        A PR opens unclassified and the run that opened it classifies it at once; this
        finds the ones that run never reached (a crash, a Forge error), after a restart
        too. An unclassified PR is never in the Merge lane, so it waits unmerged. A PR
        whose run is still in flight is left to that run.
        """
        with self._lock:
            held = set(self._inflight)
        for repo in ctx.host.repos:
            try:
                waiting = ctx.forge.unclassified_prs(repo)
            except ForgeError as error:
                log.error("cannot list the unclassified PRs of %s: %s", repo, error)
                continue
            for pr in waiting:
                ticket = ticket_of_branch(pr.branch)
                if ticket is None or (repo, ticket) in held:
                    continue
                self._classify(ctx, pr, ticket)

    def _classify(self, ctx: PollContext, pr: PullRequest, ticket: int) -> None:
        key = (pr.repo, ticket)
        with self._lock:
            if key in self._inflight:
                return
        future = self._executor.submit(self._bar, ctx, pr, ticket)
        with self._lock:
            if not future.done():
                self._inflight[key] = future
        future.add_done_callback(lambda _f: self._finished(*key))

    def _bar(self, ctx: PollContext, pr: PullRequest, ticket: int) -> None:
        """The Bar on one PR, on a worker thread; a Forge error leaves it for next poll."""
        ref = PullRequestRef(repo=pr.repo, number=pr.number)
        try:
            config = load_repo_config(ctx.forge, pr.repo)
        except ConfigError as error:
            reason = f"Auto-merge cannot be confirmed from depot.toml: {error}"
            self._escalate_unclassifiable(ctx, ref, reason)
            return
        assessor = RunnerAssessor(ctx.forge, ctx.runner, ctx.host, ticket)
        try:
            decision = run_bar(ctx.forge, ref, ticket, config, assessor)
        except ForgeError as error:
            log.error("cannot run the Bar on %s#%s yet: %s", pr.repo, pr.number, error)
            return
        except Exception:
            log.exception("the Bar crashed on %s#%s", pr.repo, pr.number)
            return
        log.info("%s#%s: classified %s", pr.repo, pr.number, decision.tier.value)

    @staticmethod
    def _escalate_unclassifiable(
        ctx: PollContext, ref: PullRequestRef, reason: str
    ) -> None:
        """A PR the Bar can never judge goes to Jeff as T2: fail closed, loudly."""
        try:
            ctx.forge.set_tier(ref, Tier.T2, reason, escalation=True)
        except ForgeError as error:
            log.error("cannot escalate %s#%s: %s", ref.repo, ref.number, error)

    # --- The claim step ---

    def claim_step(self, ctx: PollContext) -> None:
        """Select Tickets and dispatch up to the free slots, never one already in flight."""
        stopped = claiming_stopped(ctx.host_state, ctx.host_name, ctx.clock())
        if stopped is not None:
            log.warning("claiming nothing: %s", stopped)
            return
        try:
            ctx.runner.check_image(ctx.host.image_pin)
        except RunnerError as error:
            log.error(
                "claiming nothing: no sandbox image (%s). Build one with "
                "`depot image build`.",
                error,
            )
            return
        with self._lock:
            held = set(self._inflight)
        plan = build_plan(
            ctx.host,
            ctx.forge,
            reserved_slots=self._unclaimed(ctx, held),
            in_flight=held,
        )
        self._log_skips(plan.repos_skipped)
        for pick in plan.claims:
            self._dispatch(ctx, pick.repo, pick.number)

    def _log_skips(self, skips: list[RepoSkip]) -> None:
        """Warn once per repo and reason; a repo that recovers is forgotten, so a relapse warns."""
        now = {s.repo: (s.reason, s.detail) for s in skips}
        for skipped in skips:
            if self._skip_logged.get(skipped.repo) != now[skipped.repo]:
                log.warning(
                    "skipping %s: %s %s; checking again each poll",
                    skipped.repo,
                    skipped.reason.value,
                    skipped.detail,
                )
        self._skip_logged = now

    def _workable_repos(self, ctx: PollContext) -> list[str]:
        """Repos with a readable, sound Gate; a skip is said once by `claim_step`, not here."""
        workable: list[str] = []
        for repo in ctx.host.repos:
            try:
                report = ctx.forge.verify_gate_config(repo)
            except ForgeError as error:
                log.debug("lane skips %s: cannot verify its Gate: %s", repo, error)
                continue
            if report.ok:
                workable.append(repo)
            else:
                log.debug("lane skips %s: Gate config is unsound", repo)
        return workable

    def _free_slots(self, ctx: PollContext) -> int:
        """Slots left: running Tickets, runs dispatched but not yet claimed, lane heads."""
        running = sum(ctx.forge.count_running(r) for r in ctx.host.repos)
        heads = sum(
            1
            for repo in ctx.host.repos
            for entry in ctx.forge.lane_queue(repo)
            if entry.merging and ctx.forge.pause_issue(repo) is None
        )
        with self._lock:
            held = set(self._inflight)
        unclaimed = self._unclaimed(ctx, held)
        return max(ctx.host.max_concurrency - running - unclaimed - heads, 0)

    @staticmethod
    def _unclaimed(ctx: PollContext, held: set[tuple[str, int]]) -> int:
        """Dispatched runs whose Ticket is not claimed yet, so not yet counted running."""
        return sum(
            1
            for repo, number in held
            if ctx.forge.get_ticket(repo, number).state is TicketState.UNCLAIMED
        )

    def _dispatch(self, ctx: PollContext, repo: str, number: int) -> None:
        future = self._executor.submit(self._run, ctx, repo, number)
        with self._lock:
            if not future.done():
                self._inflight[(repo, number)] = future
        future.add_done_callback(lambda _f: self._finished(repo, number))

    def _finished(self, repo: str, number: int) -> None:
        with self._lock:
            self._inflight.pop((repo, number), None)

    def _run(self, ctx: PollContext, repo: str, number: int) -> None:
        """One Ticket on a worker thread: `run_ticket`, whatever happens logged."""
        try:
            report = run_ticket(
                host=ctx.host,
                forge=ctx.forge,
                runner=ctx.runner,
                repo=repo,
                number=number,
                host_name=ctx.host_name,
                host_state=ctx.host_state,
                clock=ctx.clock,
                force=True,  # slots were counted by `claim_step`
            )
        except RunRefusedError as error:
            log.info("did not run %s#%s: %s", repo, number, error)
        except (ConfigError, ForgeError) as error:
            log.error("could not run %s#%s: %s", repo, number, error)
        except Exception:
            log.exception("run of %s#%s crashed", repo, number)
        else:
            log.info("%s#%s: %s: %s", repo, number, report.outcome.value, report.detail)

    # --- The Merge lane step (ticket #35) ---

    def lane_step(self, ctx: PollContext) -> None:
        """Give each repo's lane a head and advance it, ahead of new Tickets.

        A lane head holds a concurrency slot. A repo with a waiting PR and no head
        promotes its oldest only when a slot is free; this step runs before
        `claim_step`, so the slot goes to the lane first. Only repos with a sound Gate
        are touched: merging on an unsound one would defeat it.
        """
        for repo in self._workable_repos(ctx):
            try:
                if ctx.forge.pause_issue(repo) is not None:
                    continue  # Paused (ticket #38): the lane stops, claims go on
                queue = ctx.forge.lane_queue(repo)
                head = next((e for e in queue if e.merging), None)
                if head is None and queue:
                    if self._free_slots(ctx) < 1:
                        continue
                    head = queue[0]
                    ctx.forge.mark_merging(head.ref)
            except ForgeError as error:
                log.error("cannot read the Merge lane of %s: %s", repo, error)
                continue
            if head is not None:
                self._advance_lane(ctx, head)

    def _advance_lane(self, ctx: PollContext, head: LanePR) -> None:
        repo = head.ref.repo
        with self._lock:
            if repo in self._lane_busy:
                return
        future = self._executor.submit(self._lane_run, ctx, head)
        with self._lock:
            if not future.done():
                self._lane_busy[repo] = future
        future.add_done_callback(lambda _f: self._lane_done(repo))

    def _lane_done(self, repo: str) -> None:
        with self._lock:
            self._lane_busy.pop(repo, None)

    def _lane_run(self, ctx: PollContext, head: LanePR) -> None:
        lane = MergeLane(ctx.forge, ctx.runner, ctx.host, self.on_conflict)
        try:
            lane.advance(head)
        except Exception:
            log.exception(
                "Merge lane step on %s#%s failed", head.ref.repo, head.ref.number
            )


# --- The image refresh step (ticket #40) -----------------------------------------------


class ImageRefresh:
    """A poll step: once a day, build a newer sandbox image off the run path.

    It asks for the newest Claude Code and Pocock plugin; when either is newer than the
    newest image on this host, the build and its smoke check run on a background thread,
    so polls and runs carry on. The new image takes its tag only after the smoke check
    passes (see `image.build_image`), so new claims switch over then and not before; runs
    already going finish on the image they started with. A passing build also clears the image-broken latch. A failed build or check keeps the
    old image and the latch and logs, with no Escalation. `image_pin` in the host config turns it off.
    """

    def __init__(
        self,
        *,
        every: timedelta = timedelta(days=1),
        spawn: Callable[[Callable[[], None]], None] | None = None,
    ) -> None:
        """Set how often to look, and how to run the build (a thread unless injected)."""
        self._every = every
        self._spawn = spawn or self._start_thread
        self._last_checked: datetime | None = None
        self._busy = threading.Lock()
        self._thread: threading.Thread | None = None

    def __call__(self, ctx: PollContext) -> None:
        """Start a refresh when one is due and none is running."""
        if ctx.host.image_pin is not None:
            return
        now = ctx.clock()
        due = self._last_checked is None or now - self._last_checked >= self._every
        if not due or not self._busy.acquire(blocking=False):
            return
        self._last_checked = now
        self._spawn(lambda: self._refresh(ctx.host_state))

    def join(self) -> None:
        """Block until a refresh started on a thread has finished."""
        if self._thread is not None:
            self._thread.join()

    def _start_thread(self, job: Callable[[], None]) -> None:
        self._thread = threading.Thread(target=job, name="depot-image", daemon=True)
        self._thread.start()

    def _refresh(self, host_state: HostState) -> None:
        try:
            sandbox_image.prepare_docker_env()
            claude = sandbox_image.latest_claude_code_version()
            plugin = sandbox_image.latest_plugin_version()
            images = sandbox_image.list_images()
            if images and (images[0].claude_code_version, images[0].plugin_version) == (
                claude,
                plugin,
            ):
                log.info("sandbox image is current (Claude Code %s)", claude)
                return
            log.info(
                "newer Claude Code or plugin found (%s, %s): building a new image",
                claude,
                plugin,
            )
            result = sandbox_image.build_image(claude, plugin)
            host_state.clear_image_broken()  # the smoke check passed: claiming resumes
            log.info("new claims use sandbox image %s", result.image.tag)
        except Exception:
            log.exception("image refresh failed; keeping the current sandbox image")
        finally:
            self._busy.release()
