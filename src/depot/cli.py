"""The `depot` command line, always run as `uv run depot <cmd>`."""

import contextlib
import json
import logging
import re
import socket
import threading
from collections.abc import Callable
from dataclasses import asdict
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.table import Table

from depot import image as sandbox_image
from depot.agreement import ENOUGH
from depot.assessor import PLAYBOOK
from depot.check import Services, check_sandbox, check_webhook, exit_code, run_checks
from depot.config import (
    ConfigError,
    Credentials,
    HostConfig,
    load_host_config,
    resolve_config_path,
    webhook_secret,
)
from depot.dispatch import Outcome, RunRefusedError, run_ticket
from depot.evaluate import (
    DEFAULT_CORPUS,
    EvalError,
    eval_exit_code,
    load_corpus,
    matrix,
    run_corpus,
)
from depot.export import build_export
from depot.export import parse_since as parse_export_since
from depot.forge.base import AppNotInstalledError, ForgeError
from depot.forge.github import GitHubForge
from depot.hoststate import FileHostState, HostState
from depot.pause import PauseStep
from depot.reverts import RevertScanStep
from depot.runner.base import RunnerError
from depot.runner.waystation import WaystationRunner
from depot.selector import RepoSkipReason, build_plan, repo_skip
from depot.status import Status, build_status, parse_since
from depot.upgrade import UpgradeError, upgrade_host
from depot.watch import (
    AlreadyWatchingError,
    Daemon,
    HostLock,
    ImageRefresh,
    PollStep,
    TimerWake,
    Wake,
    default_lock_path,
)
from depot.webhook import Trigger, WebhookReceiver

INVALID_EXIT = 2  # exit code for an invalid config, per the 0/1/2 convention

app = typer.Typer(no_args_is_help=True, rich_markup_mode="rich")
image_app = typer.Typer(no_args_is_help=True, help="The sandbox image.")
app.add_typer(image_app, name="image")


def _version_callback(show: bool) -> None:
    """Print the installed version and exit when `--version` is given."""
    if show:
        typer.echo(version("depot-factory"))
        raise typer.Exit


@app.callback()
def main(
    _version: bool = typer.Option(
        False,
        "--version",
        callback=_version_callback,
        is_eager=True,
        help="Print the version and exit.",
    ),
) -> None:
    """Depot: GitHub issues in, agent-built PRs out."""


def _real_clock() -> datetime:
    return datetime.now(UTC)  # noqa: TID251 - the one place the real clock is wired in


def _services(ctx: typer.Context) -> Services:
    """The injected services, else the real ones built from the environment."""
    if isinstance(ctx.obj, Services):
        return ctx.obj
    return Services(forge=GitHubForge(Credentials.from_env(), _real_clock))


@app.command()
def check(
    ctx: typer.Context,
    config: Annotated[
        Path | None,
        typer.Option("--config", envvar="DEPOT_CONFIG", help="The host config file."),
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Machine output.")] = False,
) -> None:
    """Validate host config, each repo's depot.toml, App tokens and Gate config.

    Exit 0 when all pass, 1 when a check fails, 2 when a config is invalid.
    """
    try:
        host = load_host_config(resolve_config_path(config))
        services = _services(ctx)
        results = [
            *run_checks(host, services.forge),
            *check_sandbox(host),
            *check_webhook(host),
        ]
    except ConfigError as error:
        if as_json:
            typer.echo(json.dumps({"ok": False, "error": str(error)}))
        else:
            typer.echo(f"error: {error}", err=True)
        raise typer.Exit(INVALID_EXIT) from error

    code = exit_code(results)
    if as_json:
        typer.echo(
            json.dumps(
                {
                    "ok": code == 0,
                    "checks": [r.model_dump(mode="json") for r in results],
                }
            )
        )
    else:
        table = Table("repo", "check", "status", "detail")
        for r in results:
            table.add_row(r.repo, r.name, r.status.value, r.detail)
        Console().print(table)
    if code == INVALID_EXIT:
        details = [r.detail for r in results if r.status.value == "invalid"]
        if not as_json:
            typer.echo("error: " + "; ".join(details), err=True)
    raise typer.Exit(code)


# --- depot plan ---------------------------------------------------------------------


@app.command()
def plan(
    ctx: typer.Context,
    config: Annotated[
        Path | None,
        typer.Option("--config", envvar="DEPOT_CONFIG", help="The host config file."),
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Machine output.")] = False,
) -> None:
    """Show which Tickets the next poll would claim, in order, and why others wait.

    Exit 0 on a plan, 2 when the host config is invalid.
    """
    try:
        host = load_host_config(resolve_config_path(config))
        services = _services(ctx)
    except ConfigError as error:
        if as_json:
            typer.echo(json.dumps({"ok": False, "error": str(error)}))
        else:
            typer.echo(f"error: {error}", err=True)
        raise typer.Exit(INVALID_EXIT) from error

    result = build_plan(host, services.forge)
    if as_json:
        typer.echo(result.model_dump_json())
        return
    table = Table("order", "repo", "ticket", "title", "outcome")
    for order, pick in enumerate(result.claims, start=1):
        table.add_row(str(order), pick.repo, f"#{pick.number}", pick.title, "claim")
    for skip in result.skipped:
        table.add_row("", skip.repo, f"#{skip.number}", skip.title, skip.reason.value)
    for skipped_repo in result.repos_skipped:
        table.add_row(
            "", skipped_repo.repo, "", skipped_repo.detail, skipped_repo.reason.value
        )
    Console().print(table)
    typer.echo(f"free slots: {result.free_slots}")


@image_app.command("build")
def image_build(
    ctx: typer.Context,
    claude_code_version: str | None = typer.Option(
        None, help="Claude Code version to install. Default: the newest."
    ),
    plugin_version: str | None = typer.Option(
        None, help="Pocock plugin version to record. Default: the newest."
    ),
    pin: str | None = typer.Option(
        None, help="The image_pin tag; kept when old images are removed."
    ),
    as_json: bool = typer.Option(False, "--json", help="Print the result as JSON."),
) -> None:
    """Build the sandbox image, smoke check it and keep the last 3.

    A build that passes its smoke check also clears the image-broken latch, so claiming
    resumes; a failed build leaves the latch set.
    """
    try:
        result = sandbox_image.build_image(claude_code_version, plugin_version, pin)
    except sandbox_image.ImageError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(1) from exc
    services = ctx.obj if isinstance(ctx.obj, Services) else None
    (
        services.host_state if services and services.host_state else FileHostState()
    ).clear_image_broken()
    if as_json:
        typer.echo(
            json.dumps(
                {
                    **asdict(result.image),
                    "built": result.built,
                    "removed": result.removed,
                }
            )
        )
    else:
        verb = "built" if result.built else "already built"
        typer.echo(f"{verb} {sandbox_image.REPOSITORY}:{result.image.tag}")


@image_app.command("list")
def image_list(
    as_json: bool = typer.Option(False, "--json", help="Print the images as JSON."),
) -> None:
    """List the sandbox images on this host, newest first."""
    sandbox_image.prepare_docker_env()
    try:
        images = sandbox_image.list_images()
    except sandbox_image.ImageError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(1) from exc
    if as_json:
        typer.echo(json.dumps([asdict(image) for image in images]))
        return
    table = Table("Tag", "Claude Code", "Plugin", "Created")
    for image in images:
        table.add_row(
            image.tag, image.claude_code_version, image.plugin_version, image.created
        )
    Console().print(table)


# --- depot run (ticket #27) -------------------------------------------------------------

TICKET_PATTERN = re.compile(r"^([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(\d+)$")


@app.command()
def run(
    ctx: typer.Context,
    ticket: Annotated[str, typer.Argument(help="The Ticket, as owner/repo#number.")],
    config: Annotated[
        Path | None,
        typer.Option("--config", envvar="DEPOT_CONFIG", help="The host config file."),
    ] = None,
    force: Annotated[
        bool, typer.Option("--force", help="Run even when every slot is taken.")
    ] = False,
) -> None:
    """Take one Ticket to an open PR, in the foreground.

    Exit 0 when a PR is open, 1 when Depot refused, escalated or released the Ticket, 2 when
    a config is invalid.
    """
    matched = TICKET_PATTERN.match(ticket)
    if matched is None:
        typer.echo(f"error: {ticket!r} is not owner/repo#number", err=True)
        raise typer.Exit(INVALID_EXIT)
    repo, number = matched.group(1), int(matched.group(2))
    try:
        host = load_host_config(resolve_config_path(config))
        services = _services(ctx)
        report = run_ticket(
            host=host,
            forge=services.forge,
            runner=services.runner or WaystationRunner(),
            repo=repo,
            number=number,
            host_name=services.host_name or socket.gethostname(),
            host_state=services.host_state or FileHostState(),
            clock=services.clock or _real_clock,
            force=force,
        )
    except ConfigError as error:
        typer.echo(f"error: {error}", err=True)
        raise typer.Exit(INVALID_EXIT) from error
    except (RunRefusedError, AppNotInstalledError, ForgeError) as error:
        typer.echo(f"refused: {error}", err=True)
        raise typer.Exit(1) from error
    if report.outcome is Outcome.PR_OPENED:
        label = f" ({report.tier.value.upper()})" if report.tier else ""
        typer.echo(f"{report.detail}{label}")
        return
    if report.outcome is Outcome.RELEASED:
        typer.echo(f"released {repo}#{number}: {report.detail}", err=True)
        raise typer.Exit(1)
    typer.echo(f"escalated {repo}#{number}: {report.detail}", err=True)
    raise typer.Exit(1)


# --- depot watch (ticket #34) -----------------------------------------------------------


@app.command()
def watch(
    ctx: typer.Context,
    config: Annotated[
        Path | None,
        typer.Option("--config", envvar="DEPOT_CONFIG", help="The host config file."),
    ] = None,
    polls: Annotated[
        int | None,
        typer.Option(
            "--polls", min=1, help="Stop after this many polls (default: never)."
        ),
    ] = None,
) -> None:
    """Run the daemon: poll the Watch list, claim Tickets and run them in the background.

    One per host. Re-reads the host config every poll. Exit 0 on a clean stop, 1 when
    another watcher holds the host lock or the App is on no Watch list repo, 2 when the host
    config is invalid at startup. A repo that fails the start guard (no App, no
    `depot.toml`, unsound Gate) is skipped and retried each poll; the others run.
    """
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )
    path = resolve_config_path(config)
    try:
        host = load_host_config(
            path
        )  # fail at startup on a typo; later polls just skip
        services = _services(ctx)
    except ConfigError as error:
        typer.echo(f"error: {error}", err=True)
        raise typer.Exit(INVALID_EXIT) from error
    workable = _start_guard(services, host)
    if host.repos and not workable:
        typer.echo("refused: Depot's GitHub App is on no Watch list repo", err=True)
        raise typer.Exit(1)
    try:
        lock = HostLock(services.lock_path or default_lock_path())
        with lock, contextlib.ExitStack() as stack:
            host_state = services.host_state or FileHostState()
            clock = services.clock or _real_clock
            wake: Wake = services.wake or TimerWake()
            host_state.set_webhook_listening(None)  # a crash may have left it set
            _start_webhook(
                stack,
                host=host,
                path=path,
                wake=wake,
                host_state=host_state,
                clock=clock,
            )
            daemon = Daemon(
                load_host=lambda: load_host_config(path),
                forge=services.forge,
                runner=services.runner or WaystationRunner(),
                host_name=services.host_name or socket.gethostname(),
                host_state=host_state,
                clock=clock,
                executor=services.executor,
                wake=wake,
            )
            # The strike scan and the Pause tripwire run before the Merge lane, so a
            # Pause opened this poll stops the lane in the same poll.
            revert_scan = RevertScanStep()  # ticket #37
            daemon.steps[:0] = [revert_scan, PauseStep(revert_scan.last)]  # ticket #38
            daemon.steps.extend(_poll_steps(services))
            stop = threading.Event()
            interval = _interval_reader(path)
            try:
                daemon.serve(stop, interval, max_polls=polls)
            except KeyboardInterrupt:
                typer.echo("stopping: waiting for running Tickets to finish", err=True)
            finally:
                stop.set()
                daemon.shutdown()
    except AlreadyWatchingError as error:
        typer.echo(f"refused: {error}", err=True)
        raise typer.Exit(1) from error


def _start_guard(services: Services, host: HostConfig) -> list[str]:
    """The Watch list repos the daemon can reach; each other is said once, then skipped.

    A repo without the App is skipped. One with a missing or bad `depot.toml` or an
    unsound Gate is said too but still counts as reachable: it may hold queued PRs the
    Merge lane must still send to Jeff. Every skipped repo is checked again each poll, so
    installing the App later just works.
    """
    reachable: list[str] = []
    for repo in host.repos:
        skip = repo_skip(repo, services.forge)
        if skip is None:
            reachable.append(repo)
            continue
        typer.echo(
            f"skipping {repo}: {skip.reason.value} {skip.detail}".rstrip(), err=True
        )
        if skip.reason is not RepoSkipReason.APP_NOT_INSTALLED:
            reachable.append(repo)
    return reachable


def _start_webhook(  # noqa: PLR0913 - the pieces the receiver wires to
    stack: contextlib.ExitStack,
    *,
    host: HostConfig,
    path: Path,
    wake: Wake,
    host_state: HostState,
    clock: Callable[[], datetime],
) -> None:
    """Listen for webhooks when `webhook_port` and the secret are set; else polling only.

    A listener that cannot start is logged and skipped: a webhook is only a wake-up, so
    the daemon never depends on it.
    """
    if host.webhook_port is None:
        return
    if not isinstance(wake, Trigger):
        logging.getLogger("depot.webhook").error("this wake cannot be triggered")
        return
    secret = webhook_secret()
    if secret is None:
        logging.getLogger("depot.webhook").error(
            "webhook_port is set but DEPOT_WEBHOOK_SECRET is not: webhooks are off"
        )
        return
    receiver = WebhookReceiver(
        port=host.webhook_port,
        secret=secret,
        load_host=lambda: load_host_config(path),
        wake=wake,
        host_state=host_state,
        clock=clock,
    )
    try:
        stack.enter_context(receiver)
    except OSError as error:
        logging.getLogger("depot.webhook").error(
            "cannot listen on port %s, so webhooks are off: %s",
            host.webhook_port,
            error,
        )


def _poll_steps(services: Services) -> list[PollStep]:
    """The steps that follow the claim step, one line each as tickets add them."""
    return [
        services.image_refresh or ImageRefresh(),  # ticket #40
    ]


def _interval_reader(path: Path) -> Callable[[], float]:
    """The current `poll_interval`, re-read each time; the last good one if unreadable."""
    last = 60.0

    def read() -> float:
        nonlocal last
        with contextlib.suppress(ConfigError):
            last = float(load_host_config(path).poll_interval)
        return last

    return read


# --- depot eval (ticket #32) ------------------------------------------------------------


@app.command("eval")
def eval_corpus(
    ctx: typer.Context,
    playbook: Annotated[
        Path | None,
        typer.Option("--playbook", help="A Playbook file to use instead of Depot's."),
    ] = None,
    model: Annotated[
        str | None,
        typer.Option(
            "--model", help="The Assessor model ID to use instead of the pin."
        ),
    ] = None,
    corpus: Annotated[
        Path,
        typer.Option("--corpus", help="The folder of fixture TOML files."),
    ] = DEFAULT_CORPUS,
    as_json: Annotated[bool, typer.Option("--json", help="Machine output.")] = False,
) -> None:
    """Run the Assessor fixture corpus against the real model; print expected vs got.

    Costs money and needs Docker and Claude auth, so it is outside the PR gate. Run it
    before any Playbook or model change. Exit 0 when no expected-T2 fixture came back
    T1 (T1 to T2 is reported, not failing), 1 when one did, 2 when the corpus or
    Playbook is unusable.
    """
    try:
        if playbook is not None and not playbook.is_file():
            raise EvalError(f"no Playbook at {playbook}")
        fixtures = load_corpus(corpus)
        services = ctx.obj if isinstance(ctx.obj, Services) else None
        rows = run_corpus(
            fixtures,
            runner=(services and services.runner) or WaystationRunner(),
            model=model,
            clock=(services and services.clock) or _real_clock,
            playbook=playbook or PLAYBOOK,
        )
    except (EvalError, RunnerError) as error:
        typer.echo(f"error: {error}", err=True)
        raise typer.Exit(INVALID_EXIT) from error

    code = eval_exit_code(rows)
    counts = matrix(rows)
    if as_json:
        typer.echo(
            json.dumps(
                {
                    "ok": code == 0,
                    "matrix": counts,
                    "fixtures": [
                        {
                            "name": r.fixture.name,
                            "rule": r.fixture.rule,
                            "expected": r.fixture.expected.value,
                            "got": r.got.value,
                            "missed": r.missed,
                            "over_flagged": r.over_flagged,
                        }
                        for r in rows
                    ],
                }
            )
        )
    else:
        table = Table("fixture", "rule", "expected", "got", "result")
        for r in rows:
            result = (
                "MISSED" if r.missed else "over-flagged" if r.over_flagged else "ok"
            )
            table.add_row(
                r.fixture.name,
                r.fixture.rule,
                r.fixture.expected.value.upper(),
                r.got.value.upper(),
                result,
            )
        Console().print(table)
        summary = Table("expected \\ got", "T1", "T2")
        for expected, got in counts.items():
            summary.add_row(expected.upper(), str(got["t1"]), str(got["t2"]))
        Console().print(summary)
    raise typer.Exit(code)


# --- depot upgrade (ticket #40) ---------------------------------------------------------


@app.command()
def upgrade(
    ctx: typer.Context,
    config: Annotated[
        Path | None,
        typer.Option("--config", envvar="DEPOT_CONFIG", help="The host config file."),
    ] = None,
) -> None:
    """Upgrade Depot, rebuild the sandbox image and restart the daemon.

    Runs `uv tool upgrade depot-factory`, then `depot image build` from the new version,
    then restarts the daemon through its systemd user unit or launchd agent. With neither
    installed it says to restart `depot watch` yourself. Exit 0 on success, 1 when a step
    fails (the daemon is left running), 2 when the host config is invalid.
    """
    services = ctx.obj if isinstance(ctx.obj, Services) else None
    try:
        host = load_host_config(resolve_config_path(config))
        result = upgrade_host(
            pin=host.image_pin,
            run=services.run_command if services else None,
            os_name=services.os_name if services else None,
        )
    except ConfigError as error:
        typer.echo(f"error: {error}", err=True)
        raise typer.Exit(INVALID_EXIT) from error
    except UpgradeError as error:
        typer.echo(f"error: {error}", err=True)
        raise typer.Exit(1) from error
    typer.echo("upgraded depot-factory and rebuilt the sandbox image")
    if result.restarted is None:
        typer.echo("restart `depot watch` yourself")
    else:
        typer.echo(f"restarted the daemon through {result.restarted}")


# --- depot status (ticket #39) ----------------------------------------------------------


def _ago(then: datetime | None, now: datetime) -> str:
    if then is None:
        return "never"
    return f"{_span(int((now - then).total_seconds()))} ago"


def _span(seconds: int) -> str:
    minutes, secs = divmod(max(seconds, 0), 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}h{minutes:02d}m"
    return f"{minutes}m{secs:02d}s" if minutes else f"{secs}s"


def _render_status(result: Status, now: datetime) -> None:
    console = Console()
    host = result.host
    daemon = "up" if host.daemon_up else "down"
    if host.daemon_pid is not None:
        daemon += f" (pid {host.daemon_pid})"
    table = Table("host", "daemon", "image", "last poll", "limit", "webhook")
    limit = (
        f"until {host.limit_wait_until:%Y-%m-%d %H:%M} UTC"
        if host.limit_wait_until
        else "none"
    )
    if host.webhook_port is None:
        hook = "off"
    else:
        hook = f"port {host.webhook_port}, last {_ago(host.last_webhook_delivery, now)}"
    table.add_row(
        host.host,
        daemon,
        host.image_tag or "none",
        _ago(host.last_poll, now),
        limit,
        hook,
    )
    console.print("[bold]Host[/bold]")
    console.print(table)

    running = Table("repo", "ticket", "phase", "elapsed")
    for r in result.running:
        elapsed = "" if r.elapsed_seconds is None else _span(r.elapsed_seconds)
        running.add_row(r.repo, f"#{r.number}", r.phase.value, elapsed)
    console.print("[bold]Running[/bold]")
    console.print(running)

    waiting = Table("kind", "repo", "item", "title", "link", "action")
    for w in result.waiting:
        waiting.add_row(w.kind.value, w.repo, w.ref, w.title, w.url, w.action)
    console.print("[bold]Waiting on Jeff[/bold]")
    console.print(waiting)

    lanes = Table("repo", "position", "PR", "ticket", "state")
    for e in result.lanes:
        lanes.add_row(
            e.repo,
            str(e.position),
            f"#{e.pr}",
            f"#{e.ticket}",
            "merging" if e.merging else "queued",
        )
    console.print("[bold]Merge lanes[/bold]")
    console.print(lanes)

    counts = Table(
        "repo",
        "tier",
        "merged",
        "reverts",
        "incidents",
        "over-escalation",
        "resolved (struck)",
        "clean (struck)",
        "conflicts",
    )
    for c in result.counts:
        for tier, t in c.by_tier.items():
            counts.add_row(
                c.repo,
                tier.upper(),
                str(t.merged),
                str(t.reverts),
                str(t.incidents),
                str(t.over_escalation),
                f"{t.resolved_merged} ({t.resolved_struck})",
                f"{t.clean_merged} ({t.clean_struck})",
                str(t.conflicts),
            )
    console.print("[bold]Counts[/bold]")
    console.print(counts)

    agreed = Table("repo", "agreement", "window")
    for a in result.agreement:
        agreed.add_row(
            a.repo,
            f"agreed {a.agreed} of {a.judged}",
            f"last {a.window} Depot PRs",
        )
    console.print(f"[bold]Agreement[/bold] (about {ENOUGH} to switch auto_merge on)")
    console.print(agreed)
    _render_skipped(console, result)
    for error in result.errors:
        typer.echo(f"warning: could not read {error}", err=True)


def _render_skipped(console: Console, result: Status) -> None:
    if not result.skipped:
        return
    skipped = Table("repo", "reason", "detail")
    for s in result.skipped:
        skipped.add_row(s.repo, s.reason.value, s.detail)
    console.print("[bold]Skipped repos[/bold] (checked again every poll)")
    console.print(skipped)


def _sandbox_image_tag(pin: str | None) -> str | None:
    """The image runs would use now, read from Docker; None when there is none."""
    sandbox_image.prepare_docker_env()
    try:
        return sandbox_image.select_image(sandbox_image.list_images(), pin).tag
    except sandbox_image.ImageError:
        return None


@app.command()
def status(  # noqa: PLR0913, PLR0917 - the options of one command
    ctx: typer.Context,
    config: Annotated[
        Path | None,
        typer.Option("--config", envvar="DEPOT_CONFIG", help="The host config file."),
    ] = None,
    repo: Annotated[
        str | None, typer.Option("--repo", help="Only this Watch list repo.")
    ] = None,
    since: Annotated[
        str, typer.Option("--since", help="Count window, such as 30d, 12h or 2w.")
    ] = "30d",
    as_json: Annotated[bool, typer.Option("--json", help="Machine output.")] = False,
    exit_code_flag: Annotated[
        bool,
        typer.Option("--exit-code", help="Exit 1 when something waits on Jeff."),
    ] = False,
) -> None:
    """Show host health, running Tickets, what waits on Jeff, Merge lanes and counts.

    Reads GitHub and Docker directly, so it works with the daemon down. Exit 0 on a
    status, 1 with `--exit-code` when something waits on Jeff, 2 when the host config or
    an option is invalid.
    """
    try:
        host = load_host_config(resolve_config_path(config))
        window = parse_since(since)
        if repo is not None:
            if repo not in host.repos:
                raise ConfigError(f"{repo} is not on the Watch list")
            host = host.model_copy(update={"repos": (repo,)})
        services = _services(ctx)
    except (ConfigError, ValueError) as error:
        if as_json:
            typer.echo(json.dumps({"ok": False, "error": str(error)}))
        else:
            typer.echo(f"error: {error}", err=True)
        raise typer.Exit(INVALID_EXIT) from error
    now = (services.clock or _real_clock)()
    result = build_status(
        host=host,
        forge=services.forge,
        host_state=services.host_state or FileHostState(),
        host_name=services.host_name or socket.gethostname(),
        lock_path=services.lock_path or default_lock_path(),
        image_tag=_sandbox_image_tag(host.image_pin),
        now=now,
        window=window,
    )
    if as_json:
        typer.echo(result.model_dump_json())
    else:
        _render_status(result, now)
    if exit_code_flag and result.waits_on_jeff:
        raise typer.Exit(1)


# --- depot export (ticket #48) ----------------------------------------------------------


@app.command()
def export(
    ctx: typer.Context,
    since: Annotated[
        str,
        typer.Option(
            "--since", help="Absolute ISO date or time, such as 2026-12-01 (UTC)."
        ),
    ],
    config: Annotated[
        Path | None,
        typer.Option("--config", envvar="DEPOT_CONFIG", help="The host config file."),
    ] = None,
    repo: Annotated[
        str | None, typer.Option("--repo", help="Only this Watch list repo.")
    ] = None,
) -> None:
    """Print Depot's per-PR history as JSON lines, for quality-loop.

    One record per line, told apart by `kind` (watch_list, tier_counts, pause,
    pull_request), each with a `schema_version`; `docs/export-schema.md` has the fields.
    Includes every Depot PR touched at or after `--since`. Exit 0, 1 when GitHub could
    not be read (nothing is printed, so a partial history is never taken for a whole
    one), 2 when the host config or an option is invalid.
    """
    try:
        host = load_host_config(resolve_config_path(config))
        start = parse_export_since(since)
        if repo is not None and repo not in host.repos:
            raise ConfigError(f"{repo} is not on the Watch list")
        services = _services(ctx)
    except (ConfigError, ValueError) as error:
        typer.echo(f"error: {error}", err=True)
        raise typer.Exit(INVALID_EXIT) from error
    try:
        records = build_export(
            forge=services.forge, watch_list=host.repos, since=start, repo=repo
        )
    except ForgeError as error:
        typer.echo(f"error: {error}", err=True)
        raise typer.Exit(1) from error
    for record in records:
        typer.echo(record.model_dump_json())
