"""The Selector: which Tickets the next poll would claim, in order, and why not the rest.

`select` is a pure function of Forge facts and host config; `build_plan` gathers those
facts. `depot plan` prints the result.
"""

from collections.abc import Mapping
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from enum import StrEnum

from pydantic import BaseModel

from depot.config import ConfigError, HostConfig, parse_repo_config
from depot.forge.base import AppNotInstalledError, Forge, ForgeError, Ticket


class SkipReason(StrEnum):
    """Why a Ticket is not claimed this poll."""

    CLAIMED = "claimed"
    HOLD_LABEL = "hold-label"
    SPEC = "spec"
    BLOCKERS_UNREADABLE = "blockers-unreadable"
    BLOCKED = "blocked"
    NO_FREE_SLOT = "no-free-slot"


class RepoSkipReason(StrEnum):
    """Why a whole Watch list repo yields nothing this poll."""

    APP_NOT_INSTALLED = "app-not-installed"
    NO_DEPOT_TOML = "no-depot-toml"
    INVALID_DEPOT_TOML = "invalid-depot-toml"
    GATE_UNSOUND = "gate-unsound"
    FORGE_ERROR = "forge-error"


class Pick(BaseModel):
    """A Ticket the next poll would claim."""

    repo: str
    number: int
    title: str


class Skip(BaseModel):
    """A Ticket not claimed, and why."""

    repo: str
    number: int
    title: str
    reason: SkipReason


class RepoSkip(BaseModel):
    """A repo not worked this poll, and why."""

    repo: str
    reason: RepoSkipReason
    detail: str = ""


class Plan(BaseModel):
    """What the next poll would do."""

    free_slots: int
    claims: list[Pick]
    skipped: list[Skip]
    repos_skipped: list[RepoSkip]


@dataclass(frozen=True)
class RepoFacts:
    """What the Forge says about one workable repo."""

    tickets: list[Ticket]
    running: int
    lane_heads: int = 0  # Merge lane heads, each of which holds a concurrency slot


def _skip_reason(ticket: Ticket, hold_labels: tuple[str, ...]) -> SkipReason | None:
    if ticket.claimed:
        return SkipReason.CLAIMED
    if set(ticket.labels) & set(hold_labels):
        return SkipReason.HOLD_LABEL
    if ticket.has_sub_issues or ticket.has_problem_statement:
        return SkipReason.SPEC
    if ticket.blockers_completed is None:
        return SkipReason.BLOCKERS_UNREADABLE
    if not all(ticket.blockers_completed):
        return SkipReason.BLOCKED
    return None


def select(
    host: HostConfig,
    facts: Mapping[str, RepoFacts],
    repos_skipped: list[RepoSkip] | None = None,
    *,
    reserved_slots: int = 0,
    in_flight: AbstractSet[tuple[str, int]] = frozenset(),
) -> Plan:
    """Filter and order every repo's Tickets, then cap the claims at the free slots.

    Running Tickets, Merge lane heads and `reserved_slots` (runs dispatched but not yet
    claimed) take slots; a Ticket in `in_flight` is already being run, so never picked.
    """
    taken = sum(f.running + f.lane_heads for f in facts.values()) + reserved_slots
    free_slots = max(host.max_concurrency - taken, 0)

    eligible: list[tuple[str, Ticket]] = []
    skipped: list[Skip] = []
    for repo, repo_facts in facts.items():
        for ticket in repo_facts.tickets:
            if (repo, ticket.number) in in_flight:
                continue
            reason = _skip_reason(ticket, host.hold_labels)
            if reason is None:
                eligible.append((repo, ticket))
            else:
                skipped.append(
                    Skip(
                        repo=repo,
                        number=ticket.number,
                        title=ticket.title,
                        reason=reason,
                    )
                )

    eligible.sort(
        key=lambda item: (
            not item[1].is_bug,
            not item[1].parent_has_work,
            -item[1].unblocks,
            item[1].created_at,
        )
    )
    skipped.extend(
        Skip(
            repo=repo,
            number=ticket.number,
            title=ticket.title,
            reason=SkipReason.NO_FREE_SLOT,
        )
        for repo, ticket in eligible[free_slots:]
    )
    return Plan(
        free_slots=free_slots,
        claims=[
            Pick(repo=repo, number=t.number, title=t.title)
            for repo, t in eligible[:free_slots]
        ],
        skipped=skipped,
        repos_skipped=repos_skipped or [],
    )


def _guard(repo: str, forge: Forge) -> None:
    """Pass a workable repo; raise what makes it unworkable."""
    text = forge.read_depot_toml(repo)
    if text is None:
        raise _UnworkableError(
            RepoSkipReason.NO_DEPOT_TOML, "no depot.toml on the default branch"
        )
    try:
        parse_repo_config(text, f"{repo} depot.toml")
    except ConfigError as error:
        raise _UnworkableError(RepoSkipReason.INVALID_DEPOT_TOML, str(error)) from error
    report = forge.verify_gate_config(repo)
    if not report.ok:
        raise _UnworkableError(RepoSkipReason.GATE_UNSOUND, "; ".join(report.problems))


def _gather(repo: str, forge: Forge) -> RepoFacts:
    """Read one repo's facts, or raise what makes it unworkable."""
    _guard(repo, forge)
    heads = 0
    if forge.pause_issue(repo) is None:  # a Paused repo's lane is stopped
        heads = sum(1 for entry in forge.lane_queue(repo) if entry.merging)
    return RepoFacts(forge.list_tickets(repo), forge.count_running(repo), heads)


class _UnworkableError(Exception):
    def __init__(self, reason: RepoSkipReason, detail: str) -> None:
        super().__init__(detail)
        self.reason = reason
        self.detail = detail


def _skip_of(repo: str, error: _UnworkableError | ForgeError) -> RepoSkip:
    """The skip an error means for `repo`."""
    if isinstance(error, _UnworkableError):
        return RepoSkip(repo=repo, reason=error.reason, detail=error.detail)
    if isinstance(error, AppNotInstalledError):
        return RepoSkip(
            repo=repo, reason=RepoSkipReason.APP_NOT_INSTALLED, detail=str(error)
        )
    return RepoSkip(repo=repo, reason=RepoSkipReason.FORGE_ERROR, detail=str(error))


def repo_skip(repo: str, forge: Forge) -> RepoSkip | None:
    """Why `repo` cannot be worked now (no App, no or bad depot.toml, unsound Gate), else None.

    The start guard `depot watch`, `depot status` and `build_plan` share, so a repo
    skipped by one is skipped by all.
    """
    try:
        _guard(repo, forge)
    except (_UnworkableError, ForgeError) as error:
        return _skip_of(repo, error)
    return None


def build_plan(
    host: HostConfig,
    forge: Forge,
    *,
    reserved_slots: int = 0,
    in_flight: AbstractSet[tuple[str, int]] = frozenset(),
) -> Plan:
    """Gather facts for every Watch list repo and select.

    The one plan both `depot plan` and the daemon's claim step use, so they agree: a repo
    needs a valid `depot.toml` and a sound Gate, and lane heads hold slots.
    """
    facts: dict[str, RepoFacts] = {}
    repos_skipped: list[RepoSkip] = []
    for repo in host.repos:
        try:
            facts[repo] = _gather(repo, forge)
        except (_UnworkableError, ForgeError) as error:
            repos_skipped.append(_skip_of(repo, error))
    return select(
        host,
        facts,
        repos_skipped,
        reserved_slots=reserved_slots,
        in_flight=in_flight,
    )
