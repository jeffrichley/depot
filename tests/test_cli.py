from importlib.metadata import version

from typer.testing import CliRunner

from depot.cli import app


def test_version_flag_prints_the_installed_version(cli: CliRunner) -> None:
    """`depot --version` prints the version of the installed depot-factory."""
    result = cli.invoke(app, ["--version"])

    assert result.exit_code == 0
    assert version("depot-factory") in result.output
