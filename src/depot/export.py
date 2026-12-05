"""`depot export`: Depot's per-PR history as JSON lines, for quality-loop.

The schema lives here and in `docs/export-schema.md`; a change to either's fields bumps
`SCHEMA_VERSION`. Every line is one record, told apart by `kind`: `watch_list`, then
`tier_counts` and `pause` per repo, then one `pull_request` per Depot PR. Repos and PRs
come in sorted order, so one input gives one output.

The records are a view of the Forge's domain facts (`PullHistory`, `PauseEvent`), kept
apart from them so the Forge can change without moving the schema.
"""

from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict

from depot.forge.base import Forge, PauseEvent, PullHistory, Strike, Tier, TierCounts

SCHEMA_VERSION = 3


def parse_since(text: str) -> datetime:
    """Read an absolute ISO date or time; one with no zone is UTC.

    Raises:
        ValueError: The text is not an ISO date, such as a relative window (`30d`).
    """
    try:
        when = datetime.fromisoformat(text)
    except ValueError:
        raise ValueError(
            f"{text!r} is not an absolute ISO date such as 2026-12-01 or "
            "2026-12-01T06:00:00Z"
        ) from None
    return when if when.tzinfo else when.replace(tzinfo=UTC)


class _Record(BaseModel):
    model_config = ConfigDict(frozen=True)

    schema_version: int = SCHEMA_VERSION


class WatchListRecord(_Record):
    """The repos on the Watch list (host config): GitHub cannot say."""

    kind: Literal["watch_list"] = "watch_list"
    repos: tuple[str, ...]


class TierCountsRecord(_Record):
    """One repo's per-Tier counts, as `depot status` has them, from `since`."""

    kind: Literal["tier_counts"] = "tier_counts"
    repo: str
    since: datetime
    by_tier: dict[str, TierCounts]


class PauseRecord(_Record):
    """One Pause of a repo."""

    kind: Literal["pause"] = "pause"
    repo: str
    url: str
    opened_at: datetime
    closed_at: datetime | None
    strike_prs: tuple[int, ...]


class FindingCounts(BaseModel):
    """The Assessor's findings by severity."""

    model_config = ConfigDict(frozen=True)

    blocker: int
    major: int
    minor: int


class Verdict(BaseModel):
    """The Assessor's verdict enums."""

    model_config = ConfigDict(frozen=True)

    ticket_match: str
    scope_creep: str
    test_integrity: str
    test_adequacy: str
    risk_flags: tuple[str, ...]
    complexity: str
    findings: FindingCounts
    escalate: bool
    ci_integrity: str


class StrikeRecord(BaseModel):
    """A Revert or Incident on the PR."""

    model_config = ConfigDict(frozen=True)

    kind: Literal["revert", "incident"]
    source_url: str | None
    struck_at: datetime | None
    detected: bool


class PullRequestRecord(_Record):
    """One Depot PR: identity, how it was classified, and what became of it."""

    kind: Literal["pull_request"] = "pull_request"
    repo: str
    pr: int
    ticket: int | None
    branch: str
    run_id: str | None
    created_at: datetime
    updated_at: datetime
    merged_at: datetime | None
    merged_by: str | None
    closed_unmerged: bool
    tier: Tier | None  # None: not classified yet
    tier_marked: bool
    deciding_path: str | None
    playbook_sha: str | None
    model: str | None
    image_tag: str | None
    classified_sha: str | None
    verdict: Verdict | None
    assessor_attempts: int | None
    assessor_timed_out: bool | None
    script_rules_fired: bool | None
    strikes: tuple[StrikeRecord, ...]
    escalated_at: datetime | None
    commits_after_escalation: int | None
    over_escalation: bool
    resolver_runs: int
    resolved: bool


Record = WatchListRecord | TierCountsRecord | PauseRecord | PullRequestRecord


def _strike(strike: Strike) -> StrikeRecord:
    return StrikeRecord(
        kind=strike.kind,
        source_url=strike.source_url,
        struck_at=strike.struck_at,
        detected=strike.detected,
    )


def pull_request_record(history: PullHistory) -> PullRequestRecord:
    """One PR's history in the export's schema; what GitHub cannot give is null."""
    decision = history.decision
    verdict = decision.verdict if decision else None
    return PullRequestRecord(
        repo=history.repo,
        pr=history.number,
        ticket=history.ticket,
        branch=history.branch,
        run_id=history.run_id,
        created_at=history.created_at,
        updated_at=history.updated_at,
        merged_at=history.merged_at,
        merged_by=history.merged_by,
        closed_unmerged=history.closed_unmerged,
        tier=history.tier,
        tier_marked=history.tier_marked,
        deciding_path=decision.path.value if decision else None,
        playbook_sha=decision.playbook_sha if decision else None,
        model=decision.model if decision else None,
        image_tag=decision.image_tag if decision else None,
        classified_sha=history.classified_sha,
        verdict=(
            Verdict(
                ticket_match=verdict.ticket_match,
                scope_creep=verdict.scope_creep,
                test_integrity=verdict.test_integrity,
                test_adequacy=verdict.test_adequacy,
                risk_flags=verdict.risk_flags,
                complexity=verdict.complexity,
                findings=FindingCounts(
                    blocker=verdict.blocker_findings,
                    major=verdict.major_findings,
                    minor=verdict.minor_findings,
                ),
                escalate=verdict.escalate,
                ci_integrity=verdict.ci_integrity,
            )
            if verdict
            else None
        ),
        assessor_attempts=decision.attempts if decision else None,
        assessor_timed_out=decision.timed_out if decision else None,
        script_rules_fired=decision.script_rules_fired if decision else None,
        strikes=tuple(_strike(s) for s in history.strikes),
        escalated_at=history.escalated_at,
        commits_after_escalation=history.commits_after_escalation,
        over_escalation=history.over_escalation,
        resolver_runs=history.resolver_runs,
        resolved=history.resolved,
    )


def _pause_record(event: PauseEvent) -> PauseRecord:
    return PauseRecord(
        repo=event.repo,
        url=event.url,
        opened_at=event.opened_at,
        closed_at=event.closed_at,
        strike_prs=event.strike_prs,
    )


def build_export(
    *,
    forge: Forge,
    watch_list: tuple[str, ...],
    since: datetime,
    repo: str | None = None,
) -> list[Record]:
    """Every record for the Watch list (or just `repo`) from `since`, in output order.

    The `watch_list` record always names the whole Watch list; `repo` narrows the rest.

    Raises:
        ForgeError: A repo could not be read. Nothing is returned, so a reader never
            takes a partial history for a whole one.
    """
    repos = (repo,) if repo is not None else tuple(sorted(watch_list))
    records: list[Record] = [WatchListRecord(repos=tuple(sorted(watch_list)))]
    records += [
        TierCountsRecord(
            repo=r,
            since=since,
            by_tier={
                tier.value: counts.by_tier.get(tier, TierCounts()) for tier in Tier
            },
        )
        for r in repos
        for counts in (forge.revert_counts(r, since),)
    ]
    records += [_pause_record(e) for r in repos for e in forge.pause_events(r, since)]
    records += [
        pull_request_record(h) for r in repos for h in forge.pull_history(r, since)
    ]
    return records
