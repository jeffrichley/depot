"""The Assessor's verdict and the strict AND that turns it into a Tier.

The agent flags with enums only; this code decides. Nothing here talks to an agent, so
the mapping is testable alone.
"""

from typing import Literal

from pydantic import BaseModel, ConfigDict

from depot.forge.base import Tier

RiskFlag = Literal[
    "security",
    "auth/secrets",
    "data loss/migration",
    "concurrency",
    "public API/CLI change",
    "error handling removed",
    "perf",
    "other",
]


class Finding(BaseModel):
    """One thing the Assessor found, where, and how bad."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    severity: Literal["blocker", "major", "minor"]
    file: str
    line: int | None = None
    text: str


class Verdict(BaseModel):
    """What the Assessor reports: enums for code to decide on, text for the why-comment."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    ticket_match: Literal["full", "partial", "none", "ticket_unclear"]
    scope_creep: Literal["none", "minor", "major"]
    test_integrity: Literal["clean", "suspicious", "gamed"]
    test_adequacy: Literal["adequate", "thin", "missing"]
    risk_flags: tuple[RiskFlag, ...]
    complexity: Literal["low", "medium", "high"]
    findings: tuple[Finding, ...]
    escalate: bool
    escalate_reason: str = ""
    head_sha: str
    summary: str


def blockers(verdict: Verdict, classified_sha: str) -> tuple[str, ...]:
    """Every condition of the T1 AND that this verdict fails; none means T1."""
    failed: list[str] = []
    if verdict.ticket_match != "full":
        failed.append(f"ticket_match is {verdict.ticket_match}")
    if verdict.scope_creep != "none":
        failed.append(f"scope_creep is {verdict.scope_creep}")
    if verdict.test_integrity != "clean":
        failed.append(f"test_integrity is {verdict.test_integrity}")
    if verdict.test_adequacy != "adequate":
        failed.append(f"test_adequacy is {verdict.test_adequacy}")
    if verdict.risk_flags:
        failed.append(f"risk flags: {', '.join(verdict.risk_flags)}")
    if verdict.complexity == "high":
        failed.append("complexity is high")
    failed.extend(
        f"{f.severity} finding in `{f.file}`: {f.text}"
        for f in verdict.findings
        if f.severity in ("blocker", "major")
    )
    if verdict.escalate:
        failed.append(
            f"the Assessor escalated: {verdict.escalate_reason or 'no reason'}"
        )
    if verdict.head_sha != classified_sha:
        failed.append(
            f"the verdict is for {verdict.head_sha[:12]}, not the classified "
            f"{classified_sha[:12]}"
        )
    return tuple(failed)


def tier_for(verdict: Verdict, classified_sha: str) -> Tier:
    """T1 iff every condition holds, else T2. Minor findings never block."""
    return Tier.T2 if blockers(verdict, classified_sha) else Tier.T1
