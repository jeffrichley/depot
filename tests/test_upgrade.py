"""`depot upgrade`: driven through the CLI with every host command faked.

Nothing here upgrades a package or restarts a service: the commands are recorded by a
`FakeCommands` that answers from a script.
"""

import subprocess
from collections.abc import Sequence
from pathlib import Path

import pytest
from typer.testing import CliRunner

from depot.check import Services
from depot.cli import app
from depot.forge.fake import FakeForge


class FakeCommands:
    """Records every command; one whose start matches a `fail` prefix exits 1."""

    def __init__(self, fail: Sequence[tuple[str, ...]] = ()) -> None:
        self.calls: list[tuple[str, ...]] = []
        self._fail = fail

    def __call__(self, args: Sequence[str]) -> "subprocess.CompletedProcess[str]":
        call = tuple(args)
        self.calls.append(call)
        failed = any(call[: len(prefix)] == prefix for prefix in self._fail)
        return subprocess.CompletedProcess(call, 1 if failed else 0, "", "nope")

    def ran(self, *prefix: str) -> bool:
        return any(call[: len(prefix)] == prefix for call in self.calls)


@pytest.fixture
def config(tmp_path: Path) -> Path:
    path = tmp_path / "host.toml"
    path.write_text('repos = ["jeffrichley/proving"]\n')
    return path


def upgrade(
    cli: CliRunner,
    config: Path,
    commands: FakeCommands,
    os_name: str,
    forge: FakeForge,
):
    return cli.invoke(
        app,
        ["upgrade", "--config", str(config)],
        obj=Services(forge=forge, run_command=commands, os_name=os_name),
    )


@pytest.fixture
def forge(clock) -> FakeForge:
    return FakeForge(clock)


def test_it_upgrades_the_package_then_rebuilds_the_image(
    cli: CliRunner, config: Path, forge: FakeForge
) -> None:
    """The package upgrade runs first, then the image build from the new version."""
    commands = FakeCommands(fail=[("systemctl",), ("launchctl",)])

    result = upgrade(cli, config, commands, "linux", forge)

    assert result.exit_code == 0
    assert commands.calls[0] == ("uv", "tool", "upgrade", "depot-factory")
    assert commands.calls[1][:3] == ("depot", "image", "build")


def test_it_restarts_the_daemon_through_systemd_on_linux(
    cli: CliRunner, config: Path, forge: FakeForge
) -> None:
    """With the user unit installed, the daemon is restarted through systemctl."""
    commands = FakeCommands()

    result = upgrade(cli, config, commands, "linux", forge)

    assert result.exit_code == 0
    assert commands.ran("systemctl", "--user", "restart", "depot-watch.service")
    assert not commands.ran("launchctl")


def test_it_restarts_the_daemon_through_launchd_on_a_mac(
    cli: CliRunner, config: Path, forge: FakeForge
) -> None:
    """With the launchd agent loaded, the daemon is kickstarted through launchctl."""
    commands = FakeCommands()

    result = upgrade(cli, config, commands, "darwin", forge)

    assert result.exit_code == 0
    assert commands.ran("launchctl", "kickstart", "-k")
    assert not commands.ran("systemctl")


def test_without_a_service_it_says_to_restart_watch_yourself(
    cli: CliRunner, config: Path, forge: FakeForge
) -> None:
    """No unit and no agent: nothing is restarted and the output says what to do."""
    commands = FakeCommands(fail=[("systemctl", "--user", "cat")])

    result = upgrade(cli, config, commands, "linux", forge)

    assert result.exit_code == 0
    assert "restart `depot watch` yourself" in result.output
    assert not commands.ran("systemctl", "--user", "restart")


def test_on_an_unknown_os_it_says_to_restart_watch_yourself(
    cli: CliRunner, config: Path, forge: FakeForge
) -> None:
    """An OS with neither service manager restarts nothing."""
    result = upgrade(cli, config, FakeCommands(), "win32", forge)

    assert result.exit_code == 0
    assert "restart `depot watch` yourself" in result.output


def test_a_failed_package_upgrade_stops_before_the_rebuild(
    cli: CliRunner, config: Path, forge: FakeForge
) -> None:
    """If `uv tool upgrade` fails nothing else runs and the exit code is 1."""
    commands = FakeCommands(fail=[("uv",)])

    result = upgrade(cli, config, commands, "linux", forge)

    assert result.exit_code == 1
    assert len(commands.calls) == 1


def test_a_failed_rebuild_leaves_the_daemon_running(
    cli: CliRunner, config: Path, forge: FakeForge
) -> None:
    """If the image build fails the daemon is not restarted."""
    commands = FakeCommands(fail=[("depot",)])

    result = upgrade(cli, config, commands, "linux", forge)

    assert result.exit_code == 1
    assert not commands.ran("systemctl")


def test_a_failed_restart_is_an_error(
    cli: CliRunner, config: Path, forge: FakeForge
) -> None:
    """A service manager that refuses the restart makes the command exit 1."""
    commands = FakeCommands(fail=[("systemctl", "--user", "restart")])

    result = upgrade(cli, config, commands, "linux", forge)

    assert result.exit_code == 1


def test_the_pinned_image_is_passed_to_the_rebuild(
    cli: CliRunner, tmp_path: Path, forge: FakeForge
) -> None:
    """`image_pin` from the host config is kept through the rebuild's pruning."""
    path = tmp_path / "pinned.toml"
    path.write_text('repos = ["jeffrichley/proving"]\nimage_pin = "abc123"\n')
    commands = FakeCommands()

    upgrade(cli, path, commands, "linux", forge)

    assert ("depot", "image", "build", "--pin", "abc123") in commands.calls


def test_an_invalid_host_config_exits_2_and_changes_nothing(
    cli: CliRunner, tmp_path: Path, forge: FakeForge
) -> None:
    """A bad host file stops the upgrade before any command runs."""
    path = tmp_path / "bad.toml"
    path.write_text("repos = []\n")
    commands = FakeCommands()

    result = upgrade(cli, path, commands, "linux", forge)

    assert result.exit_code == 2
    assert commands.calls == []
