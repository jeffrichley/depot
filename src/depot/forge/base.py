"""The `Forge` protocol: domain verbs the core speaks, never forge primitives.

Core code never sees label names, comment formats or branch names; the adapter owns
all encoding. Guarantees are postconditions of a verb, not flags. Later slices add
verbs here, to `FakeForge` and to `GitHubForge` together; the contract suite
(`tests/test_forge_contract.py`) keeps the two in step.
"""

from collections.abc import Mapping
from datetime import datetime
from enum import StrEnum
from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field

# Installation tokens are cached only while this many seconds remain on them.
TOKEN_MIN_REMAINING_SECONDS = 600


class ForgeError(Exception):
    """A Forge verb could not do what it was asked."""


class AppNotInstalledError(ForgeError):
    """Depot's App is not installed on a repo it was asked to work on."""

    def __init__(self, repo: str) -> None:
        """Name the repo that lacks the App."""
        super().__init__(f"Depot's GitHub App is not installed on {repo}")
        self.repo = repo


class Scope(StrEnum):
    """What a git credential may do: `READ` is the sandbox's, `WRITE` the host's."""

    READ = "read"
    WRITE = "write"


class Token(BaseModel):
    """A short-lived credential, cut to named repos and permissions."""

    model_config = ConfigDict(frozen=True)

    value: str = Field(repr=False)
    expires_at: datetime
    repositories: tuple[str, ...]
    permissions: Mapping[str, str]


class GateReport(BaseModel):
    """What is wrong with a repo's Gate config; no problems means it is sound."""

    model_config = ConfigDict(frozen=True)

    problems: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        """True when the Gate config has no problems."""
        return not self.problems


class Ticket(BaseModel):
    """The facts about one ready Ticket that the Selector orders and filters by.

    The adapter hides every encoding: `claimed` means Depot already holds a state on
    it, `labels` are the user's own labels, and the rest are plain domain facts.
    """

    model_config = ConfigDict(frozen=True)

    number: int
    title: str
    created_at: datetime
    is_bug: bool = False
    labels: tuple[str, ...] = ()
    claimed: bool = False
    has_sub_issues: bool = False
    has_problem_statement: bool = False
    # One flag per native blocker: closed as completed. None: they could not be read.
    blockers_completed: tuple[bool, ...] | None = ()
    # The parent spec already has merged or running work.
    parent_has_work: bool = False
    # How many open Tickets finishing this one would unblock.
    unblocks: int = 0


class Forge(Protocol):
    """Everything Depot asks of a code forge."""

    def write_token(self, repo: str) -> Token:
        """Mint (or reuse, if >10 min remain) the host's write token for `repo`.

        Raises:
            AppNotInstalledError: the App is not installed on `repo`.
        """
        ...

    def sandbox_token(self, repo: str) -> Token:
        """Mint a fresh per-run token: `issues: read` and `contents: read`, one repo.

        Raises:
            AppNotInstalledError: the App is not installed on `repo`.
        """
        ...

    def read_depot_toml(self, repo: str) -> str | None:
        """The text of `depot.toml` on the default branch, or None if it has none."""
        ...

    def verify_gate_config(self, repo: str) -> GateReport:
        """Check the repo's Gate: strict, pinned required check, admins bound, active."""
        ...

    def remote_url(self, repo: str, scope: Scope) -> str:
        """A git remote URL carrying a credential of `scope`, for plain git."""
        ...

    # --- Ticket facts (the Selector's inputs) ---

    def list_tickets(self, repo: str) -> list[Ticket]:
        """Every open ready Ticket in `repo`, with the facts ordering needs."""
        ...

    def count_running(self, repo: str) -> int:
        """How many Tickets in `repo` Depot is running right now."""
        ...
