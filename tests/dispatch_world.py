"""The world a `depot run` test lives in: FakeForge, FakeRunner and the CLI."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from typer.testing import CliRunner

from depot.check import Services
from depot.cli import app
from depot.forge.base import TicketState
from depot.forge.fake import FakeForge
from depot.hoststate import MemoryHostState
from depot.runner.fake import FakeRunner

REPO = "jeffrichley/proving"
TICKET = f"{REPO}#5"


@dataclass
class World:
    cli: CliRunner
    forge: FakeForge
    runner: FakeRunner
    config: Path
    host_state: MemoryHostState
    clock: Callable[[], datetime]

    def run(self, *extra: str, ticket: str = TICKET) -> tuple[int, str]:
        services = Services(
            forge=self.forge,
            runner=self.runner,
            host_name="test-host",
            host_state=self.host_state,
            clock=self.clock,
        )
        result = self.cli.invoke(
            app,
            ["run", ticket, "--config", str(self.config), *extra],
            obj=services,
        )
        return result.exit_code, result.output

    def state(self, number: int = 5) -> TicketState:
        return self.forge.get_ticket(REPO, number).state


def make_world(cli: CliRunner, clock: Callable[[], datetime], tmp_path: Path) -> World:
    forge = FakeForge(clock)
    forge.add_repo(REPO, depot_toml='setup = "uv sync"\n')
    forge.add_issue(REPO, 5, title="Add the widget", body="Build a widget.")
    config = tmp_path / "host.toml"
    config.write_text(f'repos = ["{REPO}"]\nmax_concurrency = 2\n')
    return World(cli, forge, FakeRunner(), config, MemoryHostState(), clock)
