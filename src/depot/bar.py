"""The deterministic half of the Bar: Protected paths, suppressions, T0, the why-comment.

Everything here is a pure function of a PR's diff and the repo's `depot.toml` (read
from the default branch by the caller, never from the PR), so each rule is testable
alone. `run_bar` is the one function that talks to the Forge.

A T2 reason can be stacked: every rule that fires is named, and the first one
fired is the Decision's `path`, which the decision record keeps for `depot export`. A PR no rule sends to T2
and that is not T0 goes to the Assessor through the `Assessor` seam below.

`auto_merge = false` (observe mode) is not a Tier rule: the Tier is computed exactly
as with it on, and a T0/T1 is only `held` (`needs-jeff`, no merge, no @mention).
Under it the Assessor also judges every unpaused PR, so its verdict is recorded.
"""

import re
from dataclasses import dataclass, replace
from enum import StrEnum
from functools import lru_cache
from typing import Protocol

from depot.config import ConfigError, RepoConfig, parse_repo_config
from depot.forge.base import (
    DecidingPath,
    DecisionRecord,
    FileChange,
    Forge,
    PullRequestDiff,
    PullRequestRef,
    Tier,
    VerdictRecord,
)

# Added lines that silence a check. `drill: waive` is pytest-drill-sergeant's waiver.
SUPPRESSION = re.compile(
    r"\bnoqa\b|type:\s*ignore|pragma:\s*no\s*cover|drill:\s*waive", re.IGNORECASE
)
# Files that are nothing but ruff, mypy, drill-sergeant or coverage config.
LINT_CONFIG_FILES = frozenset(
    {
        "ruff.toml",
        ".ruff.toml",
        "mypy.ini",
        ".mypy.ini",
        ".coveragerc",
        ".drill-sergeant.toml",
        "drill-sergeant.toml",
    }
)
# Files that hold those configs among other things: only a changed line about one counts.
SHARED_CONFIG_FILES = frozenset({"pyproject.toml", "setup.cfg", "tox.ini"})
LINT_CONFIG_LINE = re.compile(r"ruff|mypy|drill[-_]sergeant|coverage|fail_under")
QUOTE_MAX = 200


class Category(StrEnum):
    """Which Tier rule a file falls under."""

    PROTECTED = "protected"
    T0 = "t0"
    OTHER = "other"


@dataclass(frozen=True)
class FileVerdict:
    """One file, its category, and the rule that put it there."""

    path: str
    category: Category
    rule: str


@dataclass(frozen=True)
class Suppression:
    """A suppression the PR adds: where, and the line quoted."""

    path: str
    line: str


@dataclass(frozen=True)
class Assessment:
    """What the Assessor seam returns for a PR no deterministic rule settled."""

    tier: Tier
    reasons: tuple[str, ...]
    # The facts behind the Tier, for the decision record (all None for a bare stub).
    verdict: VerdictRecord | None = None
    playbook_sha: str | None = None
    model: str | None = None
    attempts: int | None = None
    timed_out: bool = False
    fail_closed: bool = False  # no usable verdict: T2 because it could not be judged


class Assessor(Protocol):
    """The seam for the Assessor (ticket #30): judges what the rules did not settle."""

    def assess(self, pr: PullRequestRef, diff: PullRequestDiff) -> Assessment:
        """Return T1 or T2 for a PR that is neither T0 nor touching a Protected path."""
        ...


class NoAssessor:
    """Until the Assessor lands, everything it would judge stays T2 (fails closed)."""

    def assess(self, pr: PullRequestRef, diff: PullRequestDiff) -> Assessment:  # noqa: ARG002 - the seam's signature
        """Always T2: there is nobody to clear it."""
        return Assessment(
            Tier.T2, ("needs the Assessor, which has not landed",), fail_closed=True
        )


@dataclass(frozen=True)
class Decision:
    """The Bar's verdict on one PR, with everything the why-comment names."""

    tier: Tier
    reasons: tuple[str, ...]
    files: tuple[FileVerdict, ...]
    path: DecidingPath
    assessment: Assessment | None = None  # set only when the Assessor was asked
    # A rule fired (Pause included): the PR is T2 whatever the mode.
    script_rules_fired: bool = False
    # Observe mode (`auto_merge = false`) holds a T0/T1 for Jeff: the Tier is real,
    # only the merge is held.
    held: bool = False


@lru_cache(maxsize=256)
def _glob(pattern: str) -> re.Pattern[str]:
    """A glob as a regex: `*` stays in a directory, `**` crosses them.

    A pattern with no slash matches that name at any depth, like a `.gitignore` line,
    so a nested `CLAUDE.md` or `pyproject.toml` is as protected as the root one.
    """
    out: list[str] = []
    i = 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    body = "".join(out)
    if "/" not in pattern:
        body = f"(?:.*/)?{body}"
    return re.compile(body)


def glob_match(pattern: str, path: str) -> bool:
    """True when `path` (repo-relative, `/`-separated) matches the glob."""
    return _glob(pattern).fullmatch(path) is not None


def classify_path(path: str, config: RepoConfig) -> FileVerdict:
    """Sort one path by `depot.toml`'s globs: Protected wins over T0."""
    for glob in config.protected:
        if glob_match(glob, path):
            return FileVerdict(path, Category.PROTECTED, f"protected path `{glob}`")
    for glob in config.t0:
        if glob_match(glob, path):
            return FileVerdict(path, Category.T0, f"T0 path `{glob}`")
    return FileVerdict(path, Category.OTHER, "not a Protected or T0 path")


def _kind_rule(change: FileChange) -> str | None:
    if change.binary:
        return "a binary file"
    if change.symlink:
        return "a symlink"
    if change.submodule:
        return "a submodule"
    if change.mode_changed:
        return "a file mode change"
    return None


def classify_file(change: FileChange, config: RepoConfig) -> FileVerdict:
    """Sort one changed file: kind first, then its path (and its old path if renamed)."""
    if (rule := _kind_rule(change)) is not None:
        return FileVerdict(change.path, Category.PROTECTED, f"protected: {rule}")
    paths = [change.path] + ([change.previous_path] if change.previous_path else [])
    verdicts = [classify_path(p, config) for p in paths]
    for category in (Category.PROTECTED, Category.OTHER):
        for verdict in verdicts:
            if verdict.category is category:
                return FileVerdict(change.path, category, verdict.rule)
    return FileVerdict(change.path, Category.T0, verdicts[0].rule)


def _changed_lines(patch: str, sign: str) -> list[str]:
    return [
        line[1:] for line in patch.splitlines() if line.startswith(sign)
    ]  # hunks only: the caller passes a patch without `---`/`+++` file headers


def find_suppressions(changes: tuple[FileChange, ...]) -> list[Suppression]:
    """Added lines that silence a check, and edits to lint, type or coverage config."""
    found: list[Suppression] = []
    for change in changes:
        name = change.path.rsplit("/", 1)[-1]
        added = _changed_lines(change.patch, "+")
        found.extend(
            Suppression(change.path, line.strip()[:QUOTE_MAX])
            for line in added
            if SUPPRESSION.search(line)
        )
        if name in LINT_CONFIG_FILES:
            found.append(Suppression(change.path, "(lint, type or coverage config)"))
        elif name in SHARED_CONFIG_FILES:
            touched = added + _changed_lines(change.patch, "-")
            found.extend(
                Suppression(change.path, line.strip()[:QUOTE_MAX])
                for line in touched
                if LINT_CONFIG_LINE.search(line)
            )
    return found


def _fired_rules(
    diff: PullRequestDiff, files: tuple[FileVerdict, ...], ticket_edited: bool
) -> list[tuple[DecidingPath, str]]:
    """Each reason that sends a PR to T2, with the rule that raised it, in order.

    The first one names the Decision's path.
    """
    fired: list[tuple[DecidingPath, str]] = []
    if ticket_edited:
        fired.append((DecidingPath.EDITED_TICKET, "Ticket edited mid-run"))
    if not diff.files:
        fired.append((DecidingPath.NO_FILES, "the PR changes no files"))
    fired.extend(
        (DecidingPath.PROTECTED_PATH, f"Protected path: `{f.path}` ({f.rule})")
        for f in files
        if f.category is Category.PROTECTED
    )
    fired.extend(
        (DecidingPath.SUPPRESSION, f"suppression in `{s.path}`: `{s.line}`")
        for s in find_suppressions(diff.files)
    )
    return fired


def decide(  # noqa: PLR0913 - one parameter per input the Bar reads
    pr: PullRequestRef,
    diff: PullRequestDiff,
    config: RepoConfig,
    *,
    ticket_edited: bool,
    assessor: Assessor,
    paused: str | None = None,
) -> Decision:
    """Apply the Bar's deterministic rules, then the Assessor for what is left.

    The Pause check comes first: while `paused` (the Pause issue's URL) is set, every
    PR is T2 and says so, with no other rule or the Assessor consulted. With
    `auto_merge = false` (observe first) the Tier is the same as with it on, and a
    T0/T1 is marked `held`; the Assessor is consulted on every unpaused PR, so its
    verdict is recorded for `depot status` to compare with Jeff's action.
    """
    files = tuple(classify_file(change, config) for change in diff.files)
    if paused is not None:
        return Decision(
            Tier.T2,
            (f"repo is Paused: {paused}",),
            files,
            DecidingPath.PAUSE,
            script_rules_fired=True,
        )
    fired = _fired_rules(diff, files, ticket_edited)
    lines = sum(c.additions + c.deletions for c in diff.files)
    # Over the cap, docs-only is no longer T0: the Assessor judges it like any change.
    is_t0 = bool(
        files
        and all(f.category is Category.T0 for f in files)
        and lines <= config.t0_max_lines
    )
    observe = not config.auto_merge
    t0_reason = f"every file is a T0 path, {lines} changed lines"
    if fired and not observe:
        return Decision(
            Tier.T2,
            tuple(r for _, r in fired),
            files,
            fired[0][0],
            script_rules_fired=True,
        )
    if is_t0 and not fired and not observe:
        return Decision(
            Tier.T0,
            (t0_reason,),
            files,
            DecidingPath.T0_RULE,
        )
    # Observe first asks the Assessor even where a rule settles the Tier, so its
    # verdict is recorded for `depot status` to compare with Jeff's action.
    verdict = assessor.assess(pr, diff)
    if fired:
        tier, reasons, path = Tier.T2, tuple(r for _, r in fired), fired[0][0]
    elif is_t0:
        tier = Tier.T0
        reasons = (t0_reason,)
        path = DecidingPath.T0_RULE
    else:
        tier, reasons = verdict.tier, verdict.reasons
        path = (
            DecidingPath.FAIL_CLOSED if verdict.fail_closed else DecidingPath.ASSESSOR
        )
    if not observe:
        return Decision(tier, reasons, files, path, verdict)
    if tier is not verdict.tier:  # a rule settled it: show what the Assessor said too
        reasons = (
            *reasons,
            f"the Assessor would give {verdict.tier.value.upper()}",
            *verdict.reasons,
        )
    held = tier is not Tier.T2
    if held:
        reasons = (
            f"would have auto-merged as {tier.value.upper()}; held for Jeff because "
            "observe mode is on (`auto_merge = false` in depot.toml)",
            *reasons,
        )
    return Decision(
        tier,
        reasons,
        files,
        path,
        verdict,
        script_rules_fired=bool(fired),
        held=held,
    )


def render_why(decision: Decision, image_tag: str) -> str:
    """The why-comment text: the Tier, each file with its rule, the image."""
    lines = [f"**Tier: {decision.tier.value.upper()}**", ""]
    lines += [f"- {reason}" for reason in decision.reasons]
    lines += ["", "| File | Rule |", "| --- | --- |"]
    lines += [f"| `{f.path}` | {f.rule} |" for f in decision.files]
    lines += ["", f"Image: `{image_tag}`"]
    return "\n".join(lines)


def decision_record(
    decision: Decision, image_tag: str, classified_sha: str
) -> DecisionRecord:
    """The facts behind `decision`, as the Forge records them beside the why-comment."""
    judged = decision.assessment
    return DecisionRecord(
        tier=decision.tier,
        path=decision.path,
        classified_sha=classified_sha,
        playbook_sha=judged.playbook_sha if judged else None,
        model=judged.model if judged else None,
        image_tag=image_tag,
        verdict=judged.verdict if judged else None,
        assessed_tier=judged.tier if judged and not judged.fail_closed else None,
        attempts=judged.attempts if judged else None,
        timed_out=judged.timed_out if judged else False,
        script_rules_fired=decision.script_rules_fired,
    )


def load_repo_config(forge: Forge, repo: str) -> RepoConfig:
    """The `depot.toml` on `repo`'s default branch, never a PR's own.

    Raises:
        ConfigError: There is none, or it is invalid. Callers fail closed: T2.
    """
    text = forge.read_depot_toml(repo)
    if text is None:
        raise ConfigError(f"{repo} has no depot.toml on the default branch")
    return parse_repo_config(text, f"{repo} depot.toml")


def run_bar(
    forge: Forge,
    pr: PullRequestRef,
    ticket_number: int,
    config: RepoConfig,
    assessor: Assessor | None = None,
) -> Decision:
    """Sort an opened PR and stamp it with its Tier and why-comment.

    `config` must come from the default branch; this never reads the PR's own
    `depot.toml`. A PR that already carries a higher Tier keeps it: Depot raises a Tier,
    never lowers one, so the returned Decision names the Tier the PR ends with.
    """
    claim = forge.read_claim(pr.repo, ticket_number)
    ticket = forge.get_ticket(pr.repo, ticket_number)
    edited = claim is not None and (
        ticket.body_hash != claim.body_hash
        or ticket.last_comment_id != claim.last_comment_id
    )
    diff = forge.read_diff(pr)
    decision = decide(
        pr,
        diff,
        config,
        ticket_edited=edited,
        assessor=assessor or NoAssessor(),
        paused=forge.pause_issue(pr.repo),
    )
    prior = forge.read_tier(pr)
    if prior is not None and prior.rank > decision.tier.rank:
        decision = replace(
            decision,
            held=decision.held and prior is not Tier.T2,  # T2 waits for Jeff anyway
            tier=prior,
            reasons=(
                *decision.reasons,
                f"this assessment gives {decision.tier.value.upper()}, but Depot never "
                f"lowers a Tier, so the PR stays {prior.value.upper()}",
            ),
        )
    image = claim.image_tag if claim is not None else "unknown"
    forge.set_tier(
        pr,
        decision.tier,
        render_why(decision, image),
        # Only a verdict the Assessor could not give is something broken; every other
        # T2 (Protected path, suppression, a T2 verdict) awaits review.
        escalation=decision.path is DecidingPath.FAIL_CLOSED,
        held=decision.held,
    )
    # The Merge lane re-stamps this Tier onto a later head only if the diff is unchanged.
    forge.record_classification(pr, diff.head_sha, diff.digest)
    forge.record_decision(pr, decision_record(decision, image, diff.head_sha))
    return decision
