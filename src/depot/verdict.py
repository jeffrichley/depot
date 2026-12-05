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


CiIntegrity = Literal["not_touched", "preserved", "weakened"]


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
    # Playbook "CI integrity": what the change does to `.github/workflows/`. The default
    # is the value for a diff that does not touch them.
    ci_integrity: CiIntegrity = "not_touched"
    head_sha: str
    summary: str


def ci_blockers(verdict: Verdict, classified_sha: str) -> tuple[str, ...]:
    """Why a verdict does not clear a change to CI workflows; none means it clears.

    This is the whole of the pre-PR review: it asks only whether the change keeps the
    Gate sound. Everything else about the change is the Bar's, once its PR is open.
    """
    failed: list[str] = []
    if verdict.ci_integrity != "preserved":
        failed.append(f"ci_integrity is {verdict.ci_integrity}")
    failed.extend(
        f"{f.severity} finding in `{f.file}`: {f.text}"
        for f in verdict.findings
        if f.severity == "blocker"
    )
    if verdict.escalate:
        failed.append(
            f"the Assessor escalated: {verdict.escalate_reason or 'no reason'}"
        )
    if verdict.head_sha != classified_sha:
        failed.append(
            f"the verdict is for {verdict.head_sha[:12]}, not the reviewed "
            f"{classified_sha[:12]}"
        )
    return tuple(failed)


def _ci_condition(verdict: Verdict, *, ci_touched: bool) -> tuple[str, ...]:
    if verdict.ci_integrity == "weakened":
        return ("ci_integrity is weakened",)
    if ci_touched and verdict.ci_integrity == "not_touched":
        return ("the diff changes CI workflows, but ci_integrity is not_touched",)
    return ()


def blockers(
    verdict: Verdict, classified_sha: str, *, ci_touched: bool = False
) -> tuple[str, ...]:
    """Every condition of the T1 AND that this verdict fails; none means T1.

    `ci_touched`: the diff changes CI workflows, so the verdict must say they are
    `preserved`; `weakened` is T2 either way.
    """
    failed: list[str] = list(_ci_condition(verdict, ci_touched=ci_touched))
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
