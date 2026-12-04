import json
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

from depot.check import Services
from depot.cli import app
from depot.forge.fake import FakeForge

GOOD_TOML = 'setup = "uv sync"\n'


@pytest.fixture
def forge(clock: Callable[[], datetime]) -> FakeForge:
    return FakeForge(clock)


def host_file(tmp_path: Path, *repos: str) -> Path:
    path = tmp_path / "host.toml"
    path.write_text("repos = [" + ", ".join(f'"{r}"' for r in repos) + "]")
    return path


def run_check(
    cli: CliRunner, forge: FakeForge, config: Path, *extra: str
) -> tuple[int, str]:
    result = cli.invoke(
        app, ["check", "--config", str(config), *extra], obj=Services(forge=forge)
    )
    return result.exit_code, result.output


def by_check(output: str) -> dict[tuple[str | None, str], str]:
    return {(c["repo"], c["name"]): c["status"] for c in json.loads(output)["checks"]}


def test_check_passes_when_every_piece_is_in_place(
    cli: CliRunner, forge: FakeForge, tmp_path: Path
) -> None:
    """A repo with the App, a valid depot.toml and a sound Gate exits 0."""
    forge.add_repo("a/b", depot_toml=GOOD_TOML)

    code, output = run_check(cli, forge, host_file(tmp_path, "a/b"), "--json")

    assert code == 0
    assert set(by_check(output).values()) == {"ok"}
    assert json.loads(output)["ok"] is True


def test_check_fails_naming_a_repo_the_app_is_not_installed_on(
    cli: CliRunner, forge: FakeForge, tmp_path: Path
) -> None:
    """An uninstalled repo exits 1 and the failing check names it."""
    forge.add_repo("a/b", depot_toml=GOOD_TOML)

    code, output = run_check(
        cli, forge, host_file(tmp_path, "a/b", "a/stranger"), "--json"
    )

    assert code == 1
    results = by_check(output)
    assert results[("a/stranger", "app installed")] == "fail"
    assert results[("a/b", "app installed")] == "ok"


def test_check_fails_naming_a_missing_depot_toml(
    cli: CliRunner, forge: FakeForge, tmp_path: Path
) -> None:
    """A repo with no depot.toml fails that one check and the rest still report."""
    forge.add_repo("a/b")

    code, output = run_check(cli, forge, host_file(tmp_path, "a/b"), "--json")

    assert code == 1
    results = by_check(output)
    assert results[("a/b", "depot.toml")] == "fail"
    assert results[("a/b", "gate config")] == "ok"


def test_check_fails_naming_an_unsound_gate(
    cli: CliRunner, forge: FakeForge, tmp_path: Path
) -> None:
    """An unsound Gate exits 1 and the problem text is in the detail."""
    forge.add_repo("a/b", depot_toml=GOOD_TOML, gate_problems=("strict is off",))

    code, output = run_check(cli, forge, host_file(tmp_path, "a/b"), "--json")

    assert code == 1
    gate = next(c for c in json.loads(output)["checks"] if c["name"] == "gate config")
    assert gate["status"] == "fail"
    assert "strict is off" in gate["detail"]


def test_an_invalid_depot_toml_exits_2_naming_the_repo(
    cli: CliRunner, forge: FakeForge, tmp_path: Path
) -> None:
    """A depot.toml that does not validate is a config error: exit 2."""
    forge.add_repo("a/b", depot_toml="auto_merge = 'maybe'")

    code, output = run_check(cli, forge, host_file(tmp_path, "a/b"))

    assert code == 2
    assert "a/b" in output
    assert "auto_merge" in output


def test_an_invalid_host_config_exits_2(
    cli: CliRunner, forge: FakeForge, tmp_path: Path
) -> None:
    """A host file that does not validate exits 2 with the reason."""
    path = tmp_path / "host.toml"
    path.write_text("max_concurrency = 4")

    code, output = run_check(cli, forge, path)

    assert code == 2
    assert "repos" in output


def test_a_missing_host_file_exits_2_with_json_error(
    cli: CliRunner, forge: FakeForge, tmp_path: Path
) -> None:
    """With --json the config error is still JSON and still exit 2."""
    code, output = run_check(cli, forge, tmp_path / "absent.toml", "--json")

    assert code == 2
    assert json.loads(output)["ok"] is False


def test_missing_credentials_exit_2_naming_each(
    cli: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without injected services, absent App credentials are a config error."""
    monkeypatch.delenv("DEPOT_APP_ID", raising=False)
    monkeypatch.delenv("DEPOT_APP_PRIVATE_KEY", raising=False)
    monkeypatch.delenv("DEPOT_APP_PRIVATE_KEY_FILE", raising=False)

    result = cli.invoke(app, ["check", "--config", str(host_file(tmp_path, "a/b"))])

    assert result.exit_code == 2
    assert "DEPOT_APP_ID" in result.output


def test_table_output_names_every_check_without_json(
    cli: CliRunner, forge: FakeForge, tmp_path: Path
) -> None:
    """The human output lists the checks for each repo."""
    forge.add_repo("a/b", depot_toml=GOOD_TOML)

    code, output = run_check(cli, forge, host_file(tmp_path, "a/b"))

    assert code == 0
    for name in ("app installed", "sandbox token", "depot.toml", "gate config"):
        assert name in output
