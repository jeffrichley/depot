"""`depot upgrade`: upgrade the package, rebuild the image, restart the daemon.

Every command goes through one injectable `run`, so tests never upgrade a package or
restart a service. Which service manager to ask depends on the OS: systemd user unit
`depot-watch.service` on Linux (WSL), launchd agent `com.jeffrichley.depot` on macOS.
`docs/running-as-a-service.md` ships both definitions.
"""

import os
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass

SYSTEMD_UNIT = "depot-watch.service"
LAUNCHD_LABEL = "com.jeffrichley.depot"

Run = Callable[[Sequence[str]], "subprocess.CompletedProcess[str]"]


class UpgradeError(Exception):
    """An upgrade step failed; the message says which and why."""


@dataclass(frozen=True)
class UpgradeResult:
    """What `upgrade_host` did: the service manager that restarted the daemon, or None."""

    restarted: str | None


def run_command(args: Sequence[str]) -> "subprocess.CompletedProcess[str]":
    """Run a command, capturing output; a missing program is a non-zero result."""
    try:
        return subprocess.run(list(args), capture_output=True, text=True, check=False)
    except FileNotFoundError as exc:
        return subprocess.CompletedProcess(list(args), 127, "", str(exc))


def _must(run: Run, args: Sequence[str], what: str) -> None:
    done = run(args)
    if done.returncode != 0:
        raise UpgradeError(f"{what} failed: {(done.stderr or done.stdout).strip()}")


def _restart(run: Run, os_name: str) -> str | None:
    """Restart the daemon through the service manager that has it, else None."""
    if os_name == "darwin":
        target = f"gui/{os.getuid()}/{LAUNCHD_LABEL}"
        if run(["launchctl", "print", target]).returncode != 0:
            return None
        _must(run, ["launchctl", "kickstart", "-k", target], "launchctl kickstart")
        return "launchd"
    if os_name.startswith("linux"):
        if run(["systemctl", "--user", "cat", SYSTEMD_UNIT]).returncode != 0:
            return None
        _must(
            run, ["systemctl", "--user", "restart", SYSTEMD_UNIT], "systemctl restart"
        )
        return "systemd"
    return None


def upgrade_host(
    pin: str | None = None,
    run: Run | None = None,
    os_name: str | None = None,
) -> UpgradeResult:
    """Upgrade `depot-factory`, rebuild the image with the new version, restart the daemon.

    The rebuild runs `depot image build` as a new process, so it uses the upgraded
    recipe. A failure at any step stops there and leaves the running daemon alone.

    Args:
        pin: The `image_pin` tag, kept through pruning.
        run: Runs a command; the real one unless a test injects it.
        os_name: `sys.platform`, unless a test injects it.

    Returns:
        Which service manager restarted the daemon, or None when none has it.

    Raises:
        UpgradeError: A step failed.
    """
    runner = run or run_command
    _must(runner, ["uv", "tool", "upgrade", "depot-factory"], "uv tool upgrade")
    build = ["depot", "image", "build"]
    _must(runner, [*build, "--pin", pin] if pin else build, "depot image build")
    return UpgradeResult(restarted=_restart(runner, os_name or sys.platform))
