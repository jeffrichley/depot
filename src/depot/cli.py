"""The `depot` command line, always run as `uv run depot <cmd>`."""

import json
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.table import Table

from depot.check import Services, exit_code, run_checks
from depot.config import (
    ConfigError,
    Credentials,
    load_host_config,
    resolve_config_path,
)
from depot.forge.github import GitHubForge

INVALID_EXIT = 2  # exit code for an invalid config, per the 0/1/2 convention

app = typer.Typer(no_args_is_help=True, rich_markup_mode="rich")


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


def _services(ctx: typer.Context) -> Services:
    """The injected services, else the real ones built from the environment."""
    if isinstance(ctx.obj, Services):
        return ctx.obj
    # The one place the real clock is wired in; everything else takes it injected.
    clock = lambda: datetime.now(UTC)  # noqa: E731, TID251
    return Services(forge=GitHubForge(Credentials.from_env(), clock))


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
        results = run_checks(host, services.forge)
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
