"""The `depot` command line, always run as `uv run depot <cmd>`."""

import json
from dataclasses import asdict
from importlib.metadata import version

import typer
from rich.console import Console
from rich.table import Table

from depot import image as sandbox_image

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


@image_app.command("build")
def image_build(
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
    """Build the sandbox image, smoke check it and keep the last 3."""
    try:
        result = sandbox_image.build_image(claude_code_version, plugin_version, pin)
    except sandbox_image.ImageError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(1) from exc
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
