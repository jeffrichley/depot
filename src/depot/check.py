"""`depot check`: validate setup before the daemon runs.

It covers host config, each repo's App installation and tokens, `depot.toml` and Gate
config, and the host's Docker and sandbox image (a smoke check of the image a run uses).
"""

import socket
import subprocess
from collections.abc import Callable, Sequence
from concurrent.futures import Executor
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path

from pydantic import BaseModel

from depot import image as sandbox_image
from depot.agreement import ENOUGH, agreement
from depot.config import ConfigError, HostConfig, parse_repo_config, webhook_secret
from depot.forge.base import AppNotInstalledError, Forge, ForgeError
from depot.hoststate import HostState
from depot.runner.base import Runner
from depot.watch import PollStep, Wake


class Status(StrEnum):
    """A check's outcome: `INVALID` is a config error (exit 2), `FAIL` exit 1."""

    OK = "ok"
    WARN = "warn"  # worth knowing, never a failure: the exit code ignores it
    FAIL = "fail"
    INVALID = "invalid"


class CheckResult(BaseModel):
    """One check on one repo."""

    name: str
    repo: str
    status: Status
    detail: str = ""


@dataclass(frozen=True)
class Services:
    """What a command needs from the outside; tests inject a FakeForge."""

    forge: Forge
    # `depot run` (ticket #27): the real Runner and hostname unless a test injects them.
    runner: Runner | None = None
    host_name: str | None = None
    # Run failure handling (ticket #28): the host's memory and its clock, else the real ones.
    host_state: HostState | None = None
    clock: Callable[[], datetime] | None = None
    # `depot watch` (ticket #34): where runs execute, what the daemon sleeps on, its lock.
    executor: Executor | None = None
    wake: Wake | None = None
    lock_path: Path | None = None
    # Image refresh and `depot upgrade` (ticket #40): the daily refresh step, the commands
    # `depot upgrade` runs on the host, and the OS name it picks systemd or launchd by.
    image_refresh: PollStep | None = None
    run_command: Callable[[Sequence[str]], subprocess.CompletedProcess[str]] | None = (
        None
    )
    os_name: str | None = None


def exit_code(results: list[CheckResult]) -> int:
    """2 if any config is invalid, else 1 if any check failed, else 0."""
    statuses = {r.status for r in results}
    if Status.INVALID in statuses:
        return 2
    return 1 if Status.FAIL in statuses else 0


def _observe_first(
    repo: str,
    forge: Forge,
    add: Callable[[str, Status, str], None],
    *,
    auto_merge: bool,
) -> None:
    """A note for a repo that auto-merges before the Assessor has earned it."""
    if not auto_merge:
        return
    try:
        seen = agreement(forge, repo)
    except ForgeError as error:
        add("observe first", Status.WARN, f"could not read the PR history: {error}")
        return
    if seen.agreed >= ENOUGH:
        add("observe first", Status.OK, f"agreed {seen.agreed} of {seen.judged}")
        return
    add(
        "observe first",
        Status.WARN,
        f"auto_merge is on, but the count is agreed "
        f"{seen.agreed} of {seen.judged} (last {seen.window} Depot PRs; about "
        f"{ENOUGH} wanted). A new repo should start with `auto_merge = false`.",
    )


def _ticket_label(
    repo: str, forge: Forge, add: Callable[[str, Status, str], None]
) -> None:
    """Warn when the repo lacks `ready-for-agent`: Depot would find no Tickets."""
    try:
        has_label = forge.has_ticket_label(repo)
    except ForgeError as error:
        add("ready-for-agent label", Status.FAIL, str(error))
        return
    if has_label:
        add("ready-for-agent label", Status.OK, "")
        return
    add(
        "ready-for-agent label",
        Status.WARN,
        "the repo has no `ready-for-agent` label, and Depot claims only issues with "
        "it, so it will find no Tickets until you create it",
    )


def _workflows_permission(
    forge: Forge, repo: str, add: Callable[[str, Status, str], None]
) -> None:
    """Warn when the App cannot push workflow files: reviewed CI changes would be refused."""
    try:
        granted = forge.write_token(repo).permissions.get("workflows")
    except ForgeError:
        return  # `app installed` already said what is wrong
    if granted == "write":
        add("workflows permission", Status.OK, "")
        return
    add(
        "workflows permission",
        Status.WARN,
        "the App lacks the `workflows` permission, so GitHub refuses any push that "
        "changes `.github/workflows`; Depot falls back to escalating such a change "
        "with its patch. Grant `workflows: write` to the App to let the Assessor "
        "review these changes instead.",
    )


def _check_repo(repo: str, forge: Forge) -> list[CheckResult]:
    results: list[CheckResult] = []

    def add(name: str, status: Status, detail: str = "") -> None:
        results.append(CheckResult(name=name, repo=repo, status=status, detail=detail))

    try:
        forge.write_token(repo)
    except AppNotInstalledError as error:
        add("app installed", Status.FAIL, str(error))
        return results
    except ForgeError as error:
        add("app installed", Status.FAIL, str(error))
        return results
    add("app installed", Status.OK)
    _workflows_permission(forge, repo, add)

    try:
        forge.sandbox_token(repo)
        add("sandbox token", Status.OK)
    except ForgeError as error:
        add("sandbox token", Status.FAIL, str(error))

    try:
        text = forge.read_depot_toml(repo)
        if text is None:
            add("depot.toml", Status.FAIL, "no depot.toml on the default branch")
        else:
            config = parse_repo_config(text, f"{repo} depot.toml")
            add("depot.toml", Status.OK)
            _observe_first(repo, forge, add, auto_merge=config.auto_merge)
    except ConfigError as error:
        add("depot.toml", Status.INVALID, str(error))
    except ForgeError as error:
        add("depot.toml", Status.FAIL, str(error))

    _ticket_label(repo, forge, add)

    try:
        report = forge.verify_gate_config(repo)
        if report.ok:
            add("gate config", Status.OK)
        else:
            add("gate config", Status.FAIL, "; ".join(report.problems))
    except ForgeError as error:
        add("gate config", Status.FAIL, str(error))
    return results


def run_checks(host: HostConfig, forge: Forge) -> list[CheckResult]:
    """Run every check on every repo of the Watch list."""
    return [result for repo in host.repos for result in _check_repo(repo, forge)]


def check_sandbox(host: HostConfig) -> list[CheckResult]:
    """Report Docker and the sandbox image a run would use, smoke checked."""
    sandbox_image.prepare_docker_env()
    try:
        images = sandbox_image.list_images()
    except sandbox_image.ImageError as error:
        return [
            CheckResult(name="docker", repo=HOST, status=Status.FAIL, detail=str(error))
        ]
    results = [CheckResult(name="docker", repo=HOST, status=Status.OK)]
    try:
        image = sandbox_image.select_image(images, host.image_pin)
    except sandbox_image.ImageError as error:
        status, detail = Status.FAIL, str(error)
    else:
        ref = f"{sandbox_image.REPOSITORY}:{image.tag}"
        problem = sandbox_image.smoke_check(ref, image.claude_code_version)
        status, detail = (Status.OK, "") if problem is None else (Status.FAIL, problem)
    results.append(
        CheckResult(name="image smoke check", repo=HOST, status=status, detail=detail)
    )
    return results


# --- webhook (ticket #42) -----------------------------------------------------------

HOST = "(host)"  # the repo column of a check that is about the host, not a repo
PROBE_TIMEOUT = 2.0


def check_webhook(host: HostConfig) -> list[CheckResult]:
    """Report the webhook: off, or its secret and whether its local port answers."""
    if host.webhook_port is None:
        return [
            CheckResult(
                name="webhook",
                repo=HOST,
                status=Status.OK,
                detail="off (no webhook_port)",
            )
        ]
    results = []
    if webhook_secret() is None:
        results.append(
            CheckResult(
                name="webhook secret",
                repo=HOST,
                status=Status.FAIL,
                detail="DEPOT_WEBHOOK_SECRET is not set, so webhooks stay off",
            )
        )
    else:
        results.append(CheckResult(name="webhook secret", repo=HOST, status=Status.OK))
    try:
        with socket.create_connection(("127.0.0.1", host.webhook_port), PROBE_TIMEOUT):
            pass
        results.append(
            CheckResult(name="webhook listener", repo=HOST, status=Status.OK)
        )
    except OSError:
        results.append(
            CheckResult(
                name="webhook listener",
                repo=HOST,
                status=Status.FAIL,
                detail=f"nothing listens on port {host.webhook_port}; start `depot watch`",
            )
        )
    return results
