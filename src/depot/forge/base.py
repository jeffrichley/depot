"""The `Forge` protocol: domain verbs the core speaks, never forge primitives.

Core code never sees label names, comment formats or branch names; the adapter owns
all encoding. Guarantees are postconditions of a verb, not flags. Later slices add
verbs here, to `FakeForge` and to `GitHubForge` together; the contract suite
(`tests/test_forge_contract.py`) keeps the two in step.
"""

import hashlib
from collections.abc import Mapping
from datetime import datetime
from enum import StrEnum
from typing import Literal, Protocol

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


class HeadMovedError(ForgeError):
    """The pull request's head is not the commit the caller meant."""


class NotMergeableError(ForgeError):
    """The forge will not merge the pull request yet; the caller waits and retries."""


class BranchConflictError(ForgeError):
    """Updating a pull request's branch from its base hit a merge conflict."""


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


class TicketDetail(BaseModel):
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


class RunningTicket(BaseModel):
    """A Ticket in `running` and the claim that holds it."""

    model_config = ConfigDict(frozen=True)

    repo: str
    number: int
    claim: Claim
    # When the claim was made; `depot status` shows the elapsed time.
    since: datetime | None = None


class PullRequest(BaseModel):
    """A pull request Depot opened for a Ticket."""

    model_config = ConfigDict(frozen=True)

    repo: str
    number: int
    url: str
    branch: str


def ticket_of_branch(branch: str) -> int | None:
    """The Ticket number in a `depot/<n>-<run_id>` branch, or None for any other."""
    head = branch.removeprefix("depot/").partition("-")[0]
    return int(head) if branch.startswith("depot/") and head.isdigit() else None


class PullRequestRef(BaseModel):
    """One pull request: the repo (`owner/name`) and its number."""

    model_config = ConfigDict(frozen=True)

    repo: str
    number: int


class GateStatus(StrEnum):
    """Where a pull request stands against the Gate, at one head commit."""

    PASSING = "passing"  # every required check green on that head, base fresh
    PENDING = "pending"  # a required check has not finished
    FAILING = "failing"  # a required check did not pass
    BEHIND = "behind"  # the base moved on; strict checks refuse a merge
    HEAD_MOVED = "head_moved"  # the head is no longer the commit asked about
    MERGED = "merged"


# --- Bar (ticket #29): reading a PR's diff and stamping its Tier ---------------------


class Tier(StrEnum):
    """The class the Bar assigns one pull request."""

    T0 = "t0"  # docs-only: auto-merge with no review
    T1 = "t1"  # the Assessor cleared it: auto-merge
    T2 = "t2"  # Escalation

    @property
    def rank(self) -> int:
        """0, 1, 2: a Tier is raised when its rank goes up, never lowered."""
        return {Tier.T0: 0, Tier.T1: 1, Tier.T2: 2}[self]


class FileChange(BaseModel):
    """One file a pull request changes, with the facts the Bar's rules read."""

    model_config = ConfigDict(frozen=True)

    path: str
    previous_path: str | None = None  # set when the file was renamed
    additions: int = 0
    deletions: int = 0
    patch: str = ""  # the hunks, as unified diff text
    binary: bool = False
    symlink: bool = False
    submodule: bool = False
    mode_changed: bool = False


class PullRequestDiff(BaseModel):
    """A pull request's whole diff against its base, at one head commit."""

    model_config = ConfigDict(frozen=True)

    head_sha: str
    files: tuple[FileChange, ...] = ()

    @property
    def digest(self) -> str:
        """A hash of the files alone, so two heads with the same own diff share it."""
        text = "\n".join(f.model_dump_json() for f in self.files)
        return hashlib.sha256(text.encode()).hexdigest()


# --- Merge lane (ticket #35): the per-repo queue of T0/T1 pull requests ---------------


class Classification(BaseModel):
    """What the Bar stamped on a PR: its Tier, and the head and diff it judged."""

    model_config = ConfigDict(frozen=True)

    tier: Tier
    head_sha: str
    diff_digest: str


class LanePR(BaseModel):
    """One pull request waiting in a repo's Merge lane."""

    model_config = ConfigDict(frozen=True)

    ref: PullRequestRef
    ticket: int
    queued_at: datetime  # when its why-comment was written: the lane is FIFO by this
    merging: bool = False  # it is the lane head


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


# --- Revert counter (ticket #37): reverts, incidents and the counts `status` shows ---


class DetectedRevert(BaseModel):
    """A merged Depot PR that a later change undid, as the Forge found it."""

    model_config = ConfigDict(frozen=True)

    original: PullRequestRef
    revert_url: str  # the revert commit or the Revert-button PR
    marked: bool  # the original already carries the Revert mark


class TierCounts(BaseModel):
    """What happened to the Depot PRs of one Tier merged in a window.

    `struck` counts a PR once however many marks it has: reverted, incident or both.
    """

    model_config = ConfigDict(frozen=True)

    merged: int = 0
    reverts: int = 0
    incidents: int = 0
    # T2 PRs Jeff merged with no commits after the Escalation.
    over_escalation: int = 0
    # Update-branch conflicts hit by the merged PRs, one per Resolver run started
    # (counted from the resolver comments), so a conflict the Resolver failed on counts
    # too. Distinct from the resolved/clean split below, which is per PR.
    conflicts: int = 0
    resolved_merged: int = 0  # merged after a Resolver run
    resolved_struck: int = 0
    clean_merged: int = 0  # merged with no Resolver run
    clean_struck: int = 0


class RepoCounts(BaseModel):
    """The per-Tier figures `depot status` shows and the Pause tripwire reads."""

    model_config = ConfigDict(frozen=True)

    repo: str
    window_days: int
    by_tier: Mapping[Tier, TierCounts]

    @property
    def auto_merged_strikes(self) -> int:
        """Reverts plus incidents on T0 and T1 PRs: what a Pause counts."""
        return sum(
            counts.reverts + counts.incidents
            for tier, counts in self.by_tier.items()
            if tier is not Tier.T2
        )


# --- depot status (ticket #39): what waits on Jeff ------------------------------------


class EscalationKind(StrEnum):
    """What waits on Jeff: a Ticket (its attempt ended) or a pull request (T2).

    A pull request here is an Escalation or a Review; only an Escalation was @-mentioned.
    """

    TICKET = "ticket"
    PULL_REQUEST = "pull_request"


class Escalation(BaseModel):
    """One open Escalation, with the exact GitHub action that clears it."""

    model_config = ConfigDict(frozen=True)

    repo: str
    number: int
    kind: EscalationKind
    title: str
    url: str
    action: str


class TicketContext(BaseModel):
    """What the Assessor may read about a Ticket: never the PR, only the work asked for."""

    model_config = ConfigDict(frozen=True)

    title: str
    body: str
    brief: str | None = None  # the newest `## Agent Brief` comment
    parent_title: str | None = None
    parent_body: str | None = None


# --- Resolver (ticket #36): what a Resolver run is told about the conflict ------------


class Sibling(BaseModel):
    """A pull request merged into the base while another was open: a likely conflict cause."""

    model_config = ConfigDict(frozen=True)

    number: int
    title: str


# --- depot export (ticket #48): what the Bar decided and what became of each PR --------


class DecidingPath(StrEnum):
    """Which rule settled a PR's Tier; with stacked rules, the first that fired."""

    PAUSE = "pause"
    AUTO_MERGE_OFF = "auto_merge_off"  # legacy: observe mode no longer sets the Tier
    EDITED_TICKET = "edited_ticket"
    NO_FILES = "no_files"
    PROTECTED_PATH = "protected_path"
    SUPPRESSION = "suppression"
    T0_RULE = "t0_rule"
    ASSESSOR = "assessor"  # the Assessor's verdict decided, T1 or T2
    FAIL_CLOSED = "fail_closed"  # no usable verdict: T2


class VerdictRecord(BaseModel):
    """The Assessor's verdict as facts: its enums and how many findings per severity."""

    model_config = ConfigDict(frozen=True)

    ticket_match: str
    scope_creep: str
    test_integrity: str
    test_adequacy: str
    risk_flags: tuple[str, ...]
    complexity: str
    blocker_findings: int
    major_findings: int
    minor_findings: int
    escalate: bool
    ci_integrity: str = "not_touched"  # a record from before it existed reads so


class DecisionRecord(BaseModel):
    """What the Bar decided for one PR and on what: the facts its reasons only print."""

    model_config = ConfigDict(frozen=True)

    tier: Tier
    path: DecidingPath
    classified_sha: str
    playbook_sha: str | None = None  # only when the Assessor judged
    model: str | None = None
    image_tag: str | None = None
    verdict: VerdictRecord | None = (
        None  # None when it was not asked (a Pause; a rule, T0 or docs with auto_merge on)
    )
    # The Tier the Assessor's own verdict gave, kept apart from `tier` because a rule
    # (Protected path, T0) can settle `tier` without it. None: it gave no verdict.
    assessed_tier: Tier | None = None

    attempts: int | None = None  # Assessor tries used: 2 means the retry ran
    timed_out: bool = False
    # A rule fired (Protected path, suppression, Pause...), so the PR was T2 anyway. None: a record from before this was kept.
    script_rules_fired: bool | None = None

    @property
    def verdict_tier(self) -> Tier | None:
        """The Tier the Assessor's verdict gave; None when it gave none.

        A record from before `assessed_tier` existed has it only where the Assessor
        decided the Tier outright.
        """
        if self.assessed_tier is not None:
            return self.assessed_tier
        return self.tier if self.path is DecidingPath.ASSESSOR else None


class Strike(BaseModel):
    """A Revert or Incident on a merged Depot PR."""

    model_config = ConfigDict(frozen=True)

    kind: Literal["revert", "incident"]
    source_url: str | None  # the revert, or the issue naming it; None if not on GitHub
    struck_at: datetime | None  # when Depot or Jeff marked it, not when it was undone
    detected: bool  # Depot found the revert itself; False: Jeff marked it by hand


class PullHistory(BaseModel):
    """One Depot PR over its life: identity, how it was classified, what became of it."""

    model_config = ConfigDict(frozen=True)

    repo: str
    number: int
    ticket: int | None
    branch: str
    run_id: str | None
    created_at: datetime
    updated_at: datetime
    merged_at: datetime | None
    merged_by: str | None
    closed_unmerged: bool
    tier: Tier | None  # None: the Bar has not classified it
    tier_marked: bool
    decision: DecisionRecord | None  # None: classified before decisions were recorded
    classified_sha: str | None  # also known for PRs that predate decisions
    strikes: tuple[Strike, ...] = ()
    escalated_at: datetime | None = None  # the last Escalation of the PR
    commits_after_escalation: int | None = None  # None: never escalated and not T2
    over_escalation: bool = False
    resolver_runs: int = 0
    resolved: bool = False
    # Commits on the PR after the Bar's verdict by anyone but Depot: Jeff changed it.
    # None: not read (no verdict, or the PR was not merged).
    human_commits_after_verdict: int | None = None


class PauseEvent(BaseModel):
    """One Pause of a repo: when it opened, which PRs struck, when Jeff cleared it."""

    model_config = ConfigDict(frozen=True)

    repo: str
    url: str
    opened_at: datetime
    closed_at: datetime | None
    strike_prs: tuple[int, ...]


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

    def has_ticket_label(self, repo: str) -> bool:
        """Whether `repo` has the label that marks a Ticket (`ready-for-agent`).

        Depot claims only labelled issues, so a repo without it yields nothing.
        """
        ...

    def verify_gate_config(self, repo: str) -> GateReport:
        """Check the repo's Gate: strict, pinned required check, admins bound, active."""
        ...

    def remote_url(self, repo: str, scope: Scope) -> str:
        """A git remote URL carrying a credential of `scope`, for plain git."""
        ...

    # --- Dispatch (ticket #27) ---

    def get_ticket(self, repo: str, number: int) -> TicketDetail:
        """Read a Ticket with its state, body hash and last non-Depot comment id.

        Raises:
            ForgeError: There is no such issue, or it could not be read.
        """
        ...

    def claim_ticket(self, repo: str, number: int, claim: Claim) -> None:
        """Claim a Ticket for one attempt, then re-read to confirm it is ours.

        Postcondition: on return, no other attempt holds the TicketDetail.

        Raises:
            AlreadyClaimedError: The TicketDetail was claimed first by someone else.
        """
        ...

    def find_open_pr(self, repo: str, number: int) -> PullRequest | None:
        """The open Depot PR for a Ticket, whatever attempt opened it."""
        ...

    def release_closed_reviews(self, repo: str) -> list[int]:
        """Put back in line every in-review Ticket whose Depot PR was closed unmerged.

        A closed PR leaves its Ticket in review, which the Selector and `depot run` treat
        as claimed. A Ticket with an open Depot PR, or whose newest Depot PR merged, is
        left alone.

        Returns:
            The numbers of the Tickets released.
        """
        ...

    def attempt_branch(self, number: int, run_id: str) -> str:
        """The branch name an attempt on a Ticket is pushed under."""
        ...

    def open_pr(
        self, repo: str, number: int, branch: str, title: str, body: str
    ) -> PullRequest:
        """Open a PR from `branch` and move the Ticket to review.

        The PR opens unclassified: no Tier, not an Escalation, nobody mentioned. It
        cannot enter the Merge lane (which takes only T0/T1), so it fails closed if the
        Bar never runs; `unclassified_prs` finds it again and `set_tier` classifies it.
        """
        ...

    def escalate_ticket(self, repo: str, number: int, reason: str) -> None:
        """Route a Ticket to Jeff with `reason`, ending the attempt on it."""

    # --- Gate soundness (ticket #25) ---

    def gate_status(self, pr: PullRequestRef, sha: str) -> GateStatus:
        """Where `pr` stands against the Gate with `sha` as its head.

        Only a green check run on exactly `sha`, from each required check's pinned
        app, with a fresh base, is PASSING. A skipped or neutral required check is
        FAILING here even though GitHub would count it as passing.
        """
        ...

    def update_branch(self, pr: PullRequestRef) -> str:
        """Merge the base into `pr`'s branch and return its new head SHA.

        Raises:
            BranchConflictError: the merge conflicts.
            HeadMovedError: the head moved while the update was being made.
        """
        ...

    def merge(self, pr: PullRequestRef, sha: str) -> None:
        """Merge `pr` now, only if its head is exactly `sha`.

        Postcondition: no other commit is ever merged by this call; if the head is not
        `sha`, or the pull request is not mergeable yet, the verb fails instead.

        Raises:
            HeadMovedError: the head is not `sha`.
            NotMergeableError: the head is `sha` but the forge will not merge it yet
                (required checks not green, base not fresh); ask again later.
        """
        ...

    # --- Bar (ticket #29) ---

    def read_diff(self, pr: PullRequestRef) -> PullRequestDiff:
        """The whole diff of `pr` against its base.

        Each file carries its binary, symlink, submodule and mode-change facts.

        Raises:
            ForgeError: The diff could not be read in full (too large, say).
        """
        ...

    def read_claim(self, repo: str, number: int) -> Claim | None:
        """The newest claim recorded on a Ticket, even after its attempt ended."""
        ...

    def unclassified_prs(self, repo: str) -> list[PullRequest]:
        """Open Depot PRs of `repo` that carry no Tier yet, oldest first.

        These are PRs opened, or left by a crash, before the Bar ran on them.
        """
        ...

    def read_tier(self, pr: PullRequestRef) -> Tier | None:
        """The Tier `pr` carries now, or None when it is unclassified."""
        ...

    def set_tier(
        self,
        pr: PullRequestRef,
        tier: Tier,
        why: str,
        *,
        escalation: bool = False,
        held: bool = False,
    ) -> None:
        """Stamp `pr` with `tier` and state `why` in its one why-comment.

        Postconditions: `pr` has exactly one Tier; the why-comment is edited in place,
        never duplicated; T2 carries `depot:needs-jeff` and the why-comment starts
        "Waiting for Jeff's review", with no @mention. Only a T2 stamped with
        `escalation=True` (something broke: see the glossary's Escalation vs review)
        @-mentions the owner, once however often it is re-stamped. T0/T1 do neither
        and wait for the Merge lane, unless `held=True` (observe mode,
        `auto_merge = false`): then the Tier label stays T0/T1, but the PR is stamped
        like a review-only T2 (`depot:needs-jeff`, "Waiting for Jeff's review", no
        @mention) and is not in `lane_queue`. A decision recorded by `record_decision`
        is kept, since it names what the Bar decided, not the current Tier.
        """
        ...

    # --- Merge lane (ticket #35) ---

    def lane_queue(self, repo: str) -> list[LanePR]:
        """The open T0/T1 PRs of `repo` whose Ticket is in review, oldest why-comment first.

        T2 never appears, nor does a T0/T1 held by observe mode (it carries
        `depot:needs-jeff`; removing that label releases it), nor a PR that is closed
        or merged. The one
        marked `merging` is the lane head.
        """
        ...

    def mark_merging(self, pr: PullRequestRef) -> None:
        """Mark `pr` as its repo's lane head; it stays marked until it merges or is T2."""
        ...

    def read_classification(self, pr: PullRequestRef) -> Classification | None:
        """The Tier, head and diff the Bar last stamped on `pr`, or None if unstamped."""
        ...

    def record_classification(
        self, pr: PullRequestRef, head_sha: str, diff_digest: str
    ) -> None:
        """Say the Tier on `pr` holds for `head_sha`, whose own diff hashes to `diff_digest`.

        Raises:
            ForgeError: `pr` has no why-comment to carry it.
        """
        ...

    # --- Assessor (ticket #30) ---

    def read_ticket_context(self, repo: str, number: int) -> TicketContext:
        """The Ticket, its newest Agent Brief and its parent, for the Assessor.

        Raises:
            ForgeError: There is no such issue, or it could not be read.
        """
        ...

    # --- Ticket facts (the Selector's inputs) ---

    def list_tickets(self, repo: str) -> list[Ticket]:
        """Every open ready Ticket in `repo`, with the facts ordering needs."""
        ...

    def count_running(self, repo: str) -> int:
        """How many Tickets in `repo` Depot is running right now."""
        ...

    # --- Run failure handling (ticket #28) ---

    def release_ticket(self, repo: str, number: int, reason: str) -> None:
        """End the attempt on a Ticket without escalating: it is unclaimed again.

        For a failure that is not the Ticket's fault (a Max limit hit, a broken image).
        """
        ...

    def notify_owner(self, repo: str, number: int, message: str) -> None:
        """Comment on a Ticket, mentioning the repo's owner: how Depot gets Jeff's eye.

        For news that is not an Escalation, such as a host that stopped claiming.
        """
        ...

    # --- The watch daemon (ticket #34) ---

    def running_tickets(self, repo: str) -> list[RunningTicket]:
        """Every Ticket in `repo` that is running, each with its live claim.

        A running Ticket whose claim cannot be read is left out: nothing can be said
        about whose it is.
        """
        ...

    def move_to_review(self, repo: str, number: int) -> None:
        """End a Ticket's attempt as in review, because its PR is already open."""
        ...

    # --- Revert counter (ticket #37) ---

    def find_reverts(self, repo: str, since: datetime) -> list[DetectedRevert]:
        """Depot PRs merged to the default branch that a change since `since` reverted.

        Finds both git reverts (`This reverts commit <sha>`) and Revert-button PRs
        (`Reverts owner/repo#N`), and keeps only Depot PRs. A hand mark is not a
        detection: it is already on the PR.
        """
        ...

    def mark_reverted(self, pr: PullRequestRef, revert_url: str) -> None:
        """Mark `pr` reverted: the Revert mark, and one comment linking the revert.

        Postcondition: marking twice leaves one mark and one comment, and the owner is
        @-mentioned once.
        """
        ...

    def revert_counts(self, repo: str, since: datetime) -> RepoCounts:
        """Per-Tier counts of Depot PRs merged since `since`, from GitHub alone.

        A PR counts as reverted when marked (by Depot or by Jeff) and as an incident
        when it, or an issue linking it, carries the Incident mark.
        """
        ...

    # --- Resolver (ticket #36) ---

    def resolve_count(self, pr: PullRequestRef) -> int:
        """How many Resolver runs `pr` has had, counted from the resolver comments."""
        ...

    def record_resolve(self, pr: PullRequestRef, run_id: str) -> None:
        """Say a Resolver run `run_id` started on `pr`: one resolver comment, never edited.

        Postcondition: `resolve_count` rises by exactly one, so a crash mid-run still
        counts and conflicts cannot loop.
        """
        ...

    def mark_resolved(self, pr: PullRequestRef) -> None:
        """Mark `pr` as having been resolved by Depot (the resolved/clean split reads it)."""
        ...

    def conflicting_siblings(self, pr: PullRequestRef) -> list[Sibling]:
        """The PRs merged into `pr`'s base since `pr` was opened, newest first."""

    # --- depot status (ticket #39) ---

    def escalations(self, repo: str) -> list[Escalation]:
        """Every open Escalation in `repo`: Tickets and pull requests routed to Jeff.

        Each carries the GitHub action that clears it.
        """
        ...

    # --- Pause tripwire (ticket #38) ---

    def pause_issue(self, repo: str) -> str | None:
        """The URL of `repo`'s open Pause issue, or None when it is not Paused.

        A repo is Paused exactly while this is not None; closing the issue clears it.
        """
        ...

    def unrecorded_strikes(self, repo: str, since: datetime) -> list[PullRequestRef]:
        """Struck auto-merged (T0/T1) Depot PRs since `since` that no Pause issue names.

        Open or closed, a Pause issue that names a PR has recorded its strike, so
        closing one clears the Pause without the same strike reopening it. A T2 PR is
        never a strike.
        """
        ...

    def record_strike(self, repo: str, pr: PullRequestRef, why: str) -> str:
        """Pause `repo` for the strike on `pr` and return the Pause issue's URL.

        Postconditions: a repo has at most one open Pause issue; a strike while one is
        open comments on it rather than opening another; recording `pr` twice leaves
        one record, so the strike is never unrecorded; the issue is an Escalation.
        """
        ...

    # --- depot export (ticket #48) ---

    def record_decision(self, pr: PullRequestRef, record: DecisionRecord) -> None:
        """Say what the Bar decided for `pr`, so `read_decision` and exports can read it.

        Postconditions: a second record replaces the first, never adds one, and a later
        `set_tier` leaves it (it names the Bar's decision, not the current Tier).

        Raises:
            ForgeError: `pr` has not been stamped with a Tier yet.
        """
        ...

    def read_decision(self, pr: PullRequestRef) -> DecisionRecord | None:
        """The decision last recorded on `pr`, or None if it has none."""
        ...

    def pull_history(
        self, repo: str, since: datetime, limit: int | None = None
    ) -> list[PullHistory]:
        """Every Depot PR of `repo` created, merged, closed or changed since `since`.

        Ordered by PR number. Facts GitHub cannot give are None, never guessed. With
        `limit`, only the most recently changed that many.
        """
        ...

    def pause_events(self, repo: str, since: datetime) -> list[PauseEvent]:
        """Pauses of `repo` opened, struck or closed since `since`, oldest first."""
        ...
