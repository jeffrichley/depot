"""The Forge contract suite: the same cases against FakeForge and GitHubForge.

The GitHub leg talks to a throwaway proving-ground repo and runs only under
`just contract` (it needs DEPOT_CONTRACT=1 and the credentials in the environment);
the PR gate runs the fake leg alone, so the fake cannot drift from the real adapter.
"""

import os
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

import pytest

from depot.config import Credentials, parse_repo_config
from depot.forge.base import AppNotInstalledError, Forge, Scope
from depot.forge.fake import FakeForge
from depot.forge.github import GitHubForge

VALID_DEPOT_TOML = 'auto_merge = true\nsetup = "uv sync"\n'


@dataclass
class World:
    """A Forge plus the repos the cases ask it about."""

    forge: Forge
    repo: str  # App installed, valid depot.toml, sound Gate
    uninstalled_repo: str  # App not installed
    no_toml_repo: str | None  # App installed, no depot.toml
    bad_gate_repo: str | None  # App installed, Gate config unsound


def fake_world(clock: Callable[[], datetime]) -> World:
    forge = FakeForge(clock)
    forge.add_repo("jeffrichley/ok", depot_toml=VALID_DEPOT_TOML)
    forge.add_ticket("jeffrichley/ok", 1, "Ready", labels=("ready-for-agent", "docs"))
    forge.add_repo("jeffrichley/no-toml")
    forge.add_repo("jeffrichley/bad-gate", gate_problems=("strict checks are off",))
    return World(
        forge,
        repo="jeffrichley/ok",
        uninstalled_repo="jeffrichley/stranger",
        no_toml_repo="jeffrichley/no-toml",
        bad_gate_repo="jeffrichley/bad-gate",
    )


def github_world(clock: Callable[[], datetime]) -> World:
    if os.environ.get("DEPOT_CONTRACT") != "1":
        pytest.skip("GitHub leg runs under `just contract` only")
    return World(
        GitHubForge(Credentials.from_env(), clock),
        repo=os.environ.get("DEPOT_CONTRACT_REPO", "jeffrichley/depot-proving-ground"),
        uninstalled_repo=os.environ["DEPOT_CONTRACT_UNINSTALLED_REPO"],
        no_toml_repo=os.environ.get("DEPOT_CONTRACT_NO_TOML_REPO"),
        bad_gate_repo=os.environ.get("DEPOT_CONTRACT_BAD_GATE_REPO"),
    )


@pytest.fixture(params=["fake", "github"])
def world(request: pytest.FixtureRequest, clock: Callable[[], datetime]) -> World:
    return fake_world(clock) if request.param == "fake" else github_world(clock)


def test_sandbox_token_is_one_repo_with_issues_and_contents_read_only(
    world: World,
) -> None:
    """The per-run token is scoped to one repo with only issues:read and contents:read."""
    token = world.forge.sandbox_token(world.repo)

    assert token.repositories == (world.repo.split("/")[1],)
    # `metadata: read` rides along on every token and grants nothing of its own.
    assert {k: v for k, v in token.permissions.items() if k != "metadata"} == {
        "issues": "read",
        "contents": "read",
    }


def test_write_token_can_write_contents_pull_requests_and_issues(world: World) -> None:
    """The host token carries the write permissions the daemon works with."""
    token = world.forge.write_token(world.repo)

    assert token.permissions["contents"] == "write"
    assert token.permissions["pull_requests"] == "write"
    assert token.permissions["issues"] == "write"


def test_a_repo_without_the_app_refuses_both_tokens(world: World) -> None:
    """Minting on a repo the App is not installed on raises AppNotInstalledError."""
    with pytest.raises(AppNotInstalledError):
        world.forge.write_token(world.uninstalled_repo)
    with pytest.raises(AppNotInstalledError):
        world.forge.sandbox_token(world.uninstalled_repo)


def test_depot_toml_is_read_from_the_default_branch(world: World) -> None:
    """The text of a valid `depot.toml` comes back and parses."""
    text = world.forge.read_depot_toml(world.repo)

    assert text is not None
    parse_repo_config(text)


def test_a_repo_without_depot_toml_reads_as_none(world: World) -> None:
    """No `depot.toml` on the default branch is None, not an error."""
    if world.no_toml_repo is None:
        pytest.skip("no repo without depot.toml configured")

    assert world.forge.read_depot_toml(world.no_toml_repo) is None


def test_a_sound_gate_has_no_problems(world: World) -> None:
    """The proving ground's Gate config verifies clean."""
    assert world.forge.verify_gate_config(world.repo).ok


def test_an_unsound_gate_names_its_problems(world: World) -> None:
    """A repo whose Gate config is off reports at least one problem."""
    if world.bad_gate_repo is None:
        pytest.skip("no repo with an unsound gate configured")

    report = world.forge.verify_gate_config(world.bad_gate_repo)

    assert not report.ok
    assert report.problems


def test_remote_url_points_at_the_repo_for_each_scope(world: World) -> None:
    """Plain git gets a URL for the repo with a credential; read and write differ."""
    read = world.forge.remote_url(world.repo, Scope.READ)
    write = world.forge.remote_url(world.repo, Scope.WRITE)

    assert read.endswith(f"/{world.repo}.git")
    assert write.endswith(f"/{world.repo}.git")
    assert read != write


def test_listed_tickets_carry_facts_but_no_depot_state_label(world: World) -> None:
    """Every listed Ticket has a number and title, and no `depot:` label leaks out."""
    tickets = world.forge.list_tickets(world.repo)

    assert all(t.number > 0 and t.title for t in tickets)
    assert not any(label.startswith("depot:") for t in tickets for label in t.labels)


def test_running_count_is_never_negative(world: World) -> None:
    """The number of Tickets Depot is running is a count."""
    assert world.forge.count_running(world.repo) >= 0
