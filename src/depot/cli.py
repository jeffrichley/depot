"""The `depot` command line, always run as `uv run depot <cmd>`."""

from importlib.metadata import version

import typer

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
