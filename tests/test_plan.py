import json
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from depot.check import Services
from depot.cli import app
from depot.forge.fake import FakeForge

REPO = "a/b"


@pytest.fixture
def forge(clock: Callable[[], datetime]) -> FakeForge:
    forge = FakeForge(clock)
    forge.add_repo(REPO, depot_toml='setup = "uv sync"\n')
    return forge


def plan(
    cli: CliRunner, forge: FakeForge, tmp_path: Path, extra: str = ""
) -> dict[str, Any]:
    """Run `depot plan --json` on a host file listing `REPO` plus `extra`."""
    host = tmp_path / "host.toml"
    host.write_text(f'repos = ["{REPO}", "a/other"]\n{extra}')
    result = cli.invoke(
        app, ["plan", "--config", str(host), "--json"], obj=Services(forge=forge)
    )
    assert result.exit_code == 0, result.output
    data: dict[str, Any] = json.loads(result.output)
    return data


def claimed(data: dict[str, Any]) -> list[int]:
    return [c["number"] for c in data["claims"]]


def skips(data: dict[str, Any]) -> dict[int, str]:
    return {s["number"]: s["reason"] for s in data["skipped"]}


def test_a_plain_ticket_is_claimed(
    cli: CliRunner, forge: FakeForge, tmp_path: Path
) -> None:
    """An open ready Ticket with nothing against it is what the next poll claims."""
    forge.add_ticket(REPO, 1)

    data = plan(cli, forge, tmp_path)

    assert claimed(data) == [1]
    assert data["skipped"] == []


def test_a_ticket_already_claimed_is_skipped(
    cli: CliRunner, forge: FakeForge, tmp_path: Path
) -> None:
    """A Ticket carrying a Depot state is never claimed again."""
    forge.add_ticket(REPO, 1, claimed=True)

    data = plan(cli, forge, tmp_path)

    assert claimed(data) == []
    assert skips(data) == {1: "claimed"}


def test_a_hold_label_skips_the_ticket(
    cli: CliRunner, forge: FakeForge, tmp_path: Path
) -> None:
    """Any default hold label keeps a Ticket from running."""
    forge.add_ticket(REPO, 1, labels=("needs-info",))
    forge.add_ticket(REPO, 2, labels=("wontfix",))
    forge.add_ticket(REPO, 3, labels=("docs",))

    data = plan(cli, forge, tmp_path)

    assert claimed(data) == [3]
    assert skips(data) == {1: "hold-label", 2: "hold-label"}


def test_hold_labels_come_from_the_host_config(
    cli: CliRunner, forge: FakeForge, tmp_path: Path
) -> None:
    """A host file's own `hold_labels` replaces the defaults."""
    forge.add_ticket(REPO, 1, labels=("needs-info",))
    forge.add_ticket(REPO, 2, labels=("parked",))

    data = plan(cli, forge, tmp_path, 'hold_labels = ["parked"]\n')

    assert claimed(data) == [1]
    assert skips(data) == {2: "hold-label"}


def test_a_parent_with_sub_issues_is_skipped(
    cli: CliRunner, forge: FakeForge, tmp_path: Path
) -> None:
    """An issue with sub-issues is a parent, not a coding Ticket."""
    forge.add_ticket(REPO, 1, sub_issues=True)

    data = plan(cli, forge, tmp_path)

    assert skips(data) == {1: "spec"}


def test_a_problem_statement_heading_marks_a_spec(
    cli: CliRunner, forge: FakeForge, tmp_path: Path
) -> None:
    """An issue with a `## Problem Statement` heading is a spec, skipped."""
    forge.add_ticket(REPO, 1, problem_statement=True)

    data = plan(cli, forge, tmp_path)

    assert skips(data) == {1: "spec"}


def test_an_open_blocker_keeps_a_ticket_waiting(
    cli: CliRunner, forge: FakeForge, tmp_path: Path
) -> None:
    """A blocker that is not closed as completed blocks; a completed one does not."""
    forge.add_ticket(REPO, 1, blockers=(False,))
    forge.add_ticket(REPO, 2, blockers=(True,))
    forge.add_ticket(REPO, 3, blockers=(True, False))

    data = plan(cli, forge, tmp_path)

    assert claimed(data) == [2]
    assert skips(data) == {1: "blocked", 3: "blocked"}


def test_unreadable_blockers_skip_the_ticket_this_poll(
    cli: CliRunner, forge: FakeForge, tmp_path: Path
) -> None:
    """When blockers cannot be read the Ticket is skipped, with its own reason."""
    forge.add_ticket(REPO, 1, blockers=None)

    data = plan(cli, forge, tmp_path)

    assert claimed(data) == []
    assert skips(data) == {1: "blockers-unreadable"}


def test_bugs_come_first_then_parent_work_then_unblocking_then_oldest(
    cli: CliRunner,
    forge: FakeForge,
    tmp_path: Path,
    clock: Callable[[], datetime],
) -> None:
    """Order: bug, parent has work, unblocks most, oldest; each step decides alone."""
    day = timedelta(days=1)
    forge.add_ticket(REPO, 10, created_at=clock() - 1 * day)  # newest, plain
    forge.add_ticket(REPO, 11, created_at=clock() - 9 * day)  # oldest, plain
    forge.add_ticket(REPO, 12, created_at=clock() - 5 * day, unblocks=1)
    forge.add_ticket(REPO, 13, created_at=clock() - 2 * day, unblocks=3)
    forge.add_ticket(REPO, 14, created_at=clock() - 1 * day, parent_has_work=True)
    forge.add_ticket(REPO, 15, created_at=clock() - 1 * day, bug=True)

    data = plan(cli, forge, tmp_path, "max_concurrency = 10\n")

    assert claimed(data) == [15, 14, 13, 12, 11, 10]


def test_free_slots_cap_the_claims_and_the_rest_wait(
    cli: CliRunner, forge: FakeForge, tmp_path: Path
) -> None:
    """Running work uses concurrency; Tickets past the free slots wait for one."""
    forge.set_running(REPO, 1)
    forge.add_ticket(REPO, 1)
    forge.add_ticket(REPO, 2)
    forge.add_ticket(REPO, 3)

    data = plan(cli, forge, tmp_path, "max_concurrency = 2\n")

    assert data["free_slots"] == 1
    assert claimed(data) == [1]
    assert skips(data) == {2: "no-free-slot", 3: "no-free-slot"}


def test_a_repo_without_a_valid_depot_toml_claims_nothing(
    cli: CliRunner, forge: FakeForge, tmp_path: Path
) -> None:
    """A Watch list repo with no `depot.toml`, a bad one, or no App is skipped whole."""
    forge.add_repo("a/other")
    forge.add_ticket("a/other", 1)
    forge.add_repo("a/bad", depot_toml="auto_merge = 3\n")
    forge.add_ticket("a/bad", 1)
    host = tmp_path / "host.toml"
    host.write_text('repos = ["a/other", "a/bad", "a/stranger"]\n')

    result = cli.invoke(
        app, ["plan", "--config", str(host), "--json"], obj=Services(forge=forge)
    )

    data = json.loads(result.output)
    assert data["claims"] == []
    assert {r["repo"]: r["reason"] for r in data["repos_skipped"]} == {
        "a/other": "no-depot-toml",
        "a/bad": "invalid-depot-toml",
        "a/stranger": "app-not-installed",
    }


def test_the_table_lists_claims_and_skips(
    cli: CliRunner, forge: FakeForge, tmp_path: Path
) -> None:
    """Without `--json` the plan prints a table naming claims and skip reasons."""
    forge.add_ticket(REPO, 1, title="Do it")
    forge.add_ticket(REPO, 2, claimed=True)
    host = tmp_path / "host.toml"
    host.write_text(f'repos = ["{REPO}"]\n')

    result = cli.invoke(app, ["plan", "--config", str(host)], obj=Services(forge=forge))

    assert result.exit_code == 0
    assert "Do it" in result.output
    assert "claimed" in result.output


def test_an_invalid_host_file_exits_2(
    cli: CliRunner, forge: FakeForge, tmp_path: Path
) -> None:
    """A broken host file plans nothing and exits 2."""
    host = tmp_path / "host.toml"
    host.write_text("repos = []\n")

    result = cli.invoke(
        app, ["plan", "--config", str(host), "--json"], obj=Services(forge=forge)
    )

    assert result.exit_code == 2
