"""The world a `depot watch` test lives in: FakeForge, FakeRunner, a scripted wake, the CLI."""

from collections.abc import Callable
from concurrent.futures import Executor, Future
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from typer.testing import CliRunner

from depot.check import Services
from depot.cli import app
from depot.forge.base import Claim, TicketState
from depot.forge.fake import FakeForge
from depot.hoststate import MemoryHostState
from depot.runner.base import ImplementReport, ImplementRequest
from depot.runner.fake import FakeRunner
from depot.watch import PollContext, PollStep

REPO = "jeffrichley/proving"
TOML = 'setup = "uv sync"\n'


class InlineExecutor(Executor):
    """Runs each job on submit, on the caller's thread; a crash lands in the future."""

    def submit(
        self, fn: Callable[..., Any], /, *args: Any, **kwargs: Any
    ) -> Future[Any]:
        future: Future[Any] = Future()
        try:
            future.set_result(fn(*args, **kwargs))
        except BaseException as error:  # noqa: BLE001 - a killed run is what we model
            future.set_exception(error)
        return future


class ScriptedWake:
    """Between polls, runs the next scripted action instead of sleeping."""

    def __init__(self) -> None:
        self.actions: list[Callable[[], None]] = []
        self.waits: list[float] = []

    def wait(self, timeout: float) -> None:
        self.waits.append(timeout)
        if self.actions:
            self.actions.pop(0)()


class TriggerWake(ScriptedWake):
    """A scripted wake a webhook receiver can trigger; counts the triggers."""

    def __init__(self) -> None:
        super().__init__()
        self.triggers = 0

    def trigger(self) -> None:
        self.triggers += 1


def no_image_refresh(_ctx: PollContext) -> None:
    """The daily image refresh, switched off: tests never touch docker or the network."""


class CrashingRunner(FakeRunner):
    """A runner whose process dies once the claim is written: the host crashed mid-run."""

    def implement(self, request: ImplementRequest) -> ImplementReport:
        super().implement(request)  # writes the claim via on_start
        raise SystemExit("killed")


@dataclass
class WatchWorld:
    cli: CliRunner
    forge: FakeForge
    runner: FakeRunner
    config: Path
    lock: Path
    host_state: MemoryHostState
    clock: Callable[[], datetime]
    wake: ScriptedWake = field(default_factory=ScriptedWake)
    host_name: str = "test-host"
    # None runs the real `ImageRefresh`; tests of it set their own over fake docker.
    image_refresh: PollStep | None = no_image_refresh

    def services(self, runner: FakeRunner | None = None) -> Services:
        return Services(
            forge=self.forge,
            runner=runner or self.runner,
            host_name=self.host_name,
            host_state=self.host_state,
            clock=self.clock,
            executor=InlineExecutor(),
            wake=self.wake,
            lock_path=self.lock,
            image_refresh=self.image_refresh,
        )

    def watch(
        self, polls: int = 1, runner: FakeRunner | None = None
    ) -> tuple[int, str]:
        result = self.cli.invoke(
            app,
            ["watch", "--config", str(self.config), "--polls", str(polls)],
            obj=self.services(runner),
        )
        return result.exit_code, result.output

    def write_config(self, text: str) -> None:
        self.config.write_text(text)

    def add_ticket(self, number: int, repo: str = REPO, **facts: Any) -> None:
        """A ready Ticket the Selector sees and the dispatcher can claim."""
        self.forge.add_ticket(repo, number, f"Ticket {number}", **facts)
        self.forge.add_issue(repo, number, title=f"Ticket {number}")

    def state(self, number: int, repo: str = REPO) -> TicketState:
        return self.forge.get_ticket(repo, number).state

    def leave_orphan(self, number: int, run_id: str, host: str | None = None) -> None:
        """A Ticket a daemon claimed and died on."""
        self.add_ticket(number)
        self.forge.claim_ticket(
            REPO,
            number,
            Claim(
                host=host or self.host_name,
                run_id=run_id,
                image_tag="t",
                image_id="i",
                claude_code_version="1",
                plugin_version="1",
                body_hash="h",
            ),
        )


def make_watch_world(
    cli: CliRunner, clock: Callable[[], datetime], tmp_path: Path
) -> WatchWorld:
    forge = FakeForge(clock)
    forge.add_repo(REPO, depot_toml=TOML)
    config = tmp_path / "host.toml"
    config.write_text(f'repos = ["{REPO}"]\nmax_concurrency = 2\npoll_interval = 7\n')
    return WatchWorld(
        cli,
        forge,
        FakeRunner(),
        config,
        tmp_path / "watch.lock",
        MemoryHostState(),
        clock,
    )
