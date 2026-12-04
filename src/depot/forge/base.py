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


# --- Dispatch (ticket #27): claiming a Ticket and opening its PR ------------------


class AlreadyClaimedError(ForgeError):
    """A Ticket is claimed (or has a live attempt) already; nothing was changed."""


class TicketState(StrEnum):
    """Where a Ticket is in Depot's life for it."""

    UNCLAIMED = "unclaimed"
    RUNNING = "running"
    IN_REVIEW = "in_review"
    NEEDS_JEFF = "needs_jeff"


class Ticket(BaseModel):
    """A Ticket as the Forge reads it: what a claim records and a run needs."""

    model_config = ConfigDict(frozen=True)

    repo: str
    number: int
    title: str
    body: str
    state: TicketState
    body_hash: str
    last_comment_id: str | None = None


class Claim(BaseModel):
    """What a claim comment records about one attempt."""

    model_config = ConfigDict(frozen=True)

    host: str
    run_id: str
    image_tag: str
    image_id: str
    claude_code_version: str
    plugin_version: str
    body_hash: str
    last_comment_id: str | None = None


class PullRequest(BaseModel):
    """A pull request Depot opened for a Ticket."""

    model_config = ConfigDict(frozen=True)

    repo: str
    number: int
    url: str
    branch: str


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

    # --- Dispatch (ticket #27) ---

    def get_ticket(self, repo: str, number: int) -> Ticket:
        """Read a Ticket with its state, body hash and last non-Depot comment id.

        Raises:
            ForgeError: There is no such issue, or it could not be read.
        """
        ...

    def claim_ticket(self, repo: str, number: int, claim: Claim) -> None:
        """Claim a Ticket for one attempt, then re-read to confirm it is ours.

        Postcondition: on return, no other attempt holds the Ticket.

        Raises:
            AlreadyClaimedError: The Ticket was claimed first by someone else.
        """
        ...

    def count_running(self, repos: tuple[str, ...]) -> int:
        """How many open Tickets across `repos` are claimed and running."""
        ...

    def find_open_pr(self, repo: str, number: int) -> PullRequest | None:
        """The open Depot PR for a Ticket, whatever attempt opened it."""
        ...

    def attempt_branch(self, number: int, run_id: str) -> str:
        """The branch name an attempt on a Ticket is pushed under."""
        ...

    def open_pr(
        self, repo: str, number: int, branch: str, title: str, body: str
    ) -> PullRequest:
        """Open a PR from `branch` and move the Ticket to review.

        Until the Bar lands, the PR is escalated (T2, `needs-jeff`) as it opens:
        it fails closed.
        """
        ...

    def escalate_ticket(self, repo: str, number: int, reason: str) -> None:
        """Route a Ticket to Jeff with `reason`, ending the attempt on it."""
        ...
