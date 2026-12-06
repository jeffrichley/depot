"""`FakeForge`: the Forge held as domain facts in memory, for every core test."""

import hashlib
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from depot.forge.base import (
    AlreadyClaimedError,
    AppNotInstalledError,
    BranchConflictError,
    Claim,
    Classification,
    DecisionRecord,
    DetectedRevert,
    Escalation,
    EscalationKind,
    FileChange,
    ForgeError,
    GateReport,
    GateStatus,
    HeadMovedError,
    LanePR,
    NotMergeableError,
    PauseEvent,
    PullHistory,
    PullRequest,
    PullRequestDiff,
    PullRequestRef,
    RepoCounts,
    RunningTicket,
    Scope,
    Sibling,
    Strike,
    Ticket,
    TicketContext,
    TicketDetail,
    TicketState,
    Tier,
    TierCounts,
    Token,
    ticket_of_branch,
)

WRITE_PERMISSIONS = {
    "contents": "write",
    "pull_requests": "write",
    "issues": "write",
    "checks": "read",
    "metadata": "read",
    "workflows": "write",
}
SANDBOX_PERMISSIONS = {"issues": "read", "contents": "read"}


@dataclass
class _PullRequest:
    """One fake pull request: its head, its CI result, and whether it merged."""

    head: str
    conflicts: bool
    ci: bool | None = None  # None: the required check has not finished on this head
    behind: bool = False
    merged: bool = False
    updates: int = 0


@dataclass
class _Merged:
    """One merged pull request and what happened to it (ticket #37)."""

    tier: Tier
    depot: bool
    merged_at: datetime
    resolved: bool
    commits_after_escalation: bool
    conflicts: int = 0
    revert_url: str | None = None  # a revert Depot has not yet been told of
    reverted_at: datetime | None = None
    reverted: bool = False  # the Revert mark: Depot's or Jeff's
    incident: bool = False
    mark_comments: int = 0
    # What an export reads (ticket #48)
    ticket: int = 0
    created_at: datetime | None = None
    merged_by: str = "jeffrichley"
    marked_at: datetime | None = None  # when the Revert mark went on
    detected: bool = False  # Depot found the revert and marked it itself
    incident_at: datetime | None = None
    human_commits: int = 0  # commits by anyone but Depot after the Bar's verdict


@dataclass
class _Pause:
    """One fake Pause issue: open until Jeff closes it, with the PRs it names."""

    number: int
    repo: str
    is_open: bool = True
    strikes: list[PullRequestRef] = field(default_factory=list)
    opened_at: datetime | None = None
    closed_at: datetime | None = None


class FakeForge:
    """In-memory Forge. Facts are set with `add_repo`; a repo not added has no App."""

    def __init__(self, clock: Callable[[], datetime]) -> None:
        """Hold no repos yet; `clock` stamps token expiry."""
        self._clock = clock
        self._depot_tomls: dict[str, str | None] = {}
        self._gate_problems: dict[str, tuple[str, ...]] = {}
        self._ticket_label: dict[str, bool] = {}
        self._open_gates: set[str] = set()
        self._no_workflows: set[str] = set()
        self._minted = 0
        # Dispatch (ticket #27)
        self._issues: dict[tuple[str, int], TicketDetail] = {}
        self._claims: dict[tuple[str, int], Claim] = {}
        self._claimed_at: dict[tuple[str, int], datetime] = {}
        self._prs: list[PullRequest] = []
        self._closed_unmerged: set[tuple[str, int]] = set()  # (repo, Ticket)
        self._pr_escalated: set[int] = set()
        self._pr_mentioned: set[int] = set()
        self._mentions: list[tuple[str, str]] = []
        self._pr_titles: dict[int, str] = {}
        self._pr_bodies: dict[int, str] = {}
        self._ticket_escalations: dict[tuple[str, int], str] = {}
        self._claim_lost_to_other: set[tuple[str, int]] = set()
        self._label_failures: set[tuple[str, int]] = set()
        self.minted_tokens: list[Token] = []
        # Run failure handling (ticket #28)
        self._released: dict[tuple[str, int], str] = {}
        self._owner_notes: list[tuple[str, int, str]] = []
        self._issue_count = 0
        # Bar (ticket #29)
        self._next_diff: tuple[FileChange, ...] = ()
        self._diffs: dict[int, PullRequestDiff] = {}
        self._tiers: dict[int, Tier] = {}
        self._whys: dict[int, str] = {}
        self._merging: set[int] = set()  # the lane head
        self._lane: set[int] = set()  # T0/T1: waiting for, or in, the Merge lane
        self._fail_diff: bool = False
        self._edits_on_claim: dict[tuple[str, int], dict[str, str]] = {}
        # Merge lane (ticket #35)
        self._queued: dict[int, tuple[datetime, int]] = {}
        self._classified: dict[int, tuple[str, str]] = {}
        self._update_diffs: dict[PullRequestRef, tuple[FileChange, ...]] = {}
        # Assessor (ticket #30)
        self._contexts: dict[tuple[str, int], TicketContext] = {}

        # Resolver (ticket #36)
        self._resolves: dict[int, list[str]] = {}
        self._resolved: set[int] = set()
        self._siblings: dict[int, list[Sibling]] = {}

        # Revert counter (ticket #37)
        self._merged: dict[PullRequestRef, _Merged] = {}

        # Pause tripwire (ticket #38)
        self._pauses: list[_Pause] = []

        # depot export (ticket #48)
        self._decisions: dict[PullRequestRef, DecisionRecord] = {}
        self._pr_created: dict[int, datetime] = {}
        self._pr_merged_at: dict[int, datetime] = {}
        self._closed_unmerged_prs: list[PullRequest] = []

        self._pulls: dict[PullRequestRef, _PullRequest] = {}
        self._tickets: dict[str, list[Ticket]] = {}
        self._running: dict[str, int] = {}

    def add_repo(
        self,
        repo: str,
        depot_toml: str | None = None,
        gate_problems: tuple[str, ...] = (),
        ticket_label: bool = True,
    ) -> None:
        """Install the App on `repo` with the given `depot.toml` and Gate problems.

        `ticket_label=False` is a repo with no `ready-for-agent` label.
        """
        self._depot_tomls[repo] = depot_toml
        self._gate_problems[repo] = gate_problems
        self._ticket_label[repo] = ticket_label

    def _require_installed(self, repo: str) -> None:
        if repo not in self._depot_tomls:
            raise AppNotInstalledError(repo)

    def _mint(self, repo: str, permissions: dict[str, str]) -> Token:
        self._require_installed(repo)
        self._minted += 1
        token = Token(
            value=f"fake-token-{self._minted}",
            expires_at=self._clock() + timedelta(hours=1),
            repositories=(repo.split("/")[1],),
            permissions=permissions,
        )
        self.minted_tokens.append(token)
        return token

    def write_token(self, repo: str) -> Token:
        """Mint a write token for an installed repo."""
        granted = {
            k: v
            for k, v in WRITE_PERMISSIONS.items()
            if not (k == "workflows" and repo in self._no_workflows)
        }
        return self._mint(repo, granted)

    def sandbox_token(self, repo: str) -> Token:
        """Mint a read-only token for an installed repo."""
        return self._mint(repo, SANDBOX_PERMISSIONS)

    def read_depot_toml(self, repo: str) -> str | None:
        """Return the repo's `depot.toml` text, if it has one."""
        self._require_installed(repo)
        return self._depot_tomls[repo]

    def has_ticket_label(self, repo: str) -> bool:
        """Whether the repo has the Ticket label."""
        self._require_installed(repo)
        return self._ticket_label[repo]

    def verify_gate_config(self, repo: str) -> GateReport:
        """Report the Gate problems set for the repo."""
        self._require_installed(repo)
        return GateReport(problems=self._gate_problems[repo])

    def remote_url(self, repo: str, scope: Scope) -> str:
        """A fake remote URL carrying a fake credential of `scope`."""
        token = (
            self.write_token(repo) if scope is Scope.WRITE else self.sandbox_token(repo)
        )
        return f"https://x-access-token:{token.value}@fake.example/{repo}.git"

    # --- Dispatch (ticket #27) ---

    def add_issue(  # noqa: PLR0913 - one knob per fact a test may set
        self,
        repo: str,
        number: int,
        *,
        title: str = "A ticket",
        body: str = "Do the thing.",
        state: TicketState = TicketState.UNCLAIMED,
        last_comment_id: str | None = None,
    ) -> None:
        """Put a Ticket on `repo` in `state`."""
        self._issues[(repo, number)] = TicketDetail(
            repo=repo,
            number=number,
            title=title,
            body=body,
            state=state,
            body_hash=hashlib.sha256(body.encode()).hexdigest(),
            last_comment_id=last_comment_id,
        )

    def add_open_pr(self, repo: str, branch: str) -> PullRequest:
        """Put an open PR from `branch` on `repo`, as an earlier attempt left it."""
        pr = PullRequest(
            repo=repo,
            number=900 + len(self._prs),
            url=f"https://fake.example/{repo}/pull/{900 + len(self._prs)}",
            branch=branch,
        )
        self._prs.append(pr)
        self._pr_created[pr.number] = self._clock()
        return pr

    def lose_next_claim(self, repo: str, number: int) -> None:
        """Make another host win the race for this Ticket's next claim."""
        self._claim_lost_to_other.add((repo, number))

    def _ticket(self, repo: str, number: int) -> TicketDetail:
        self._require_installed(repo)
        try:
            return self._issues[(repo, number)]
        except KeyError:
            raise ForgeError(f"no issue {repo}#{number}") from None

    def _set_state(self, repo: str, number: int, state: TicketState) -> None:
        ticket = self._ticket(repo, number)
        self._issues[(repo, number)] = ticket.model_copy(update={"state": state})

    def get_ticket(self, repo: str, number: int) -> TicketDetail:
        """Read the Ticket as it stands."""
        return self._ticket(repo, number)

    def claim_ticket(self, repo: str, number: int, claim: Claim) -> None:
        """Claim an unclaimed Ticket, or refuse."""
        key = (repo, number)
        ticket = self._ticket(repo, number)
        if key in self._claim_lost_to_other:
            self._claim_lost_to_other.discard(key)
            self._set_state(repo, number, TicketState.RUNNING)
            raise AlreadyClaimedError(f"{repo}#{number} was claimed by another host")
        if ticket.state is not TicketState.UNCLAIMED:
            raise AlreadyClaimedError(f"{repo}#{number} is {ticket.state.value}")
        if key in self._label_failures:
            self._label_failures.discard(key)
            raise ForgeError(f"GitHub refused to label {repo}#{number}: 422")
        self._claims[key] = claim
        self._claimed_at[key] = self._clock()
        self._set_state(repo, number, TicketState.RUNNING)
        if edit := self._edits_on_claim.pop(key, None):
            current = self._ticket(repo, number)
            body = edit.get("body", current.body)
            self._issues[key] = current.model_copy(
                update={
                    "body": body,
                    "body_hash": hashlib.sha256(body.encode()).hexdigest(),
                    "last_comment_id": edit.get("last_comment_id"),
                }
            )

    def fail_claim_labelling(self, repo: str, number: int) -> None:
        """Make the next claim of this Ticket fail while labelling it, as GitHub can."""
        self._label_failures.add((repo, number))

    def find_open_pr(self, repo: str, number: int) -> PullRequest | None:
        """The open PR for the Ticket, if any."""
        prefix = f"depot/{number}-"
        return next(
            (
                pr
                for pr in self._prs
                if pr.repo == repo and pr.branch.startswith(prefix)
            ),
            None,
        )

    def close_unmerged(self, pr: PullRequest) -> None:
        """Jeff closes a Depot PR without merging it."""
        self._prs.remove(pr)
        self._closed_unmerged_prs.append(pr)
        ticket = ticket_of_branch(pr.branch)
        if ticket is not None:
            self._closed_unmerged.add((pr.repo, ticket))

    def release_closed_reviews(self, repo: str) -> list[int]:
        """Release each in-review Ticket whose PR was closed unmerged and has no open one."""
        self._require_installed(repo)
        released = []
        for closed_repo, number in sorted(self._closed_unmerged):
            if (
                closed_repo == repo
                and self._issue_state(repo, number) is TicketState.IN_REVIEW
                and self.find_open_pr(repo, number) is None
            ):
                self.release_ticket(repo, number, "its PR was closed unmerged")
                released.append(number)
        return released

    def attempt_branch(self, number: int, run_id: str) -> str:
        """`depot/<n>-<run_id>`."""
        return f"depot/{number}-{run_id}"

    def open_pr(
        self, repo: str, number: int, branch: str, title: str, body: str
    ) -> PullRequest:
        """Open an unclassified PR (no Tier, not escalated) and move the Ticket to review."""
        self._ticket(repo, number)
        pr = PullRequest(
            repo=repo,
            number=1000 + len(self._prs) + 1,
            url=f"https://fake.example/{repo}/pull/{1000 + len(self._prs) + 1}",
            branch=branch,
        )
        self._prs.append(pr)
        self._pr_created[pr.number] = self._clock()
        self._pr_titles[pr.number] = title
        self._pr_bodies[pr.number] = body
        self._diffs[pr.number] = PullRequestDiff(
            head_sha=f"head-{pr.number}", files=self._next_diff
        )
        self._pulls[PullRequestRef(repo=repo, number=pr.number)] = _PullRequest(
            head=f"head-{pr.number}", conflicts=False
        )
        self._set_state(repo, number, TicketState.IN_REVIEW)
        return pr

    def escalate_ticket(self, repo: str, number: int, reason: str) -> None:
        """Route the Ticket to Jeff."""
        self._set_state(repo, number, TicketState.NEEDS_JEFF)
        self._ticket_escalations[(repo, number)] = reason
        self._mentions.append((repo, f"ticket#{number}"))

    # --- What a test reads back ---

    def claim_of(self, repo: str, number: int) -> Claim | None:
        """The claim recorded for the Ticket, if any."""
        return self._claims.get((repo, number))

    def pull_requests(self) -> list[PullRequest]:
        """Every PR opened, in order."""
        return list(self._prs)

    def pr_title(self, pr: PullRequest) -> str:
        """The title the PR was opened with."""
        return self._pr_titles[pr.number]

    def pr_body(self, pr: PullRequest) -> str:
        """The body the PR was opened with."""
        return self._pr_bodies[pr.number]

    def pr_escalated(self, pr: PullRequest) -> bool:
        """True when the PR is routed to Jeff (T2 and needs-jeff)."""
        return pr.number in self._pr_escalated

    def escalation_reason(self, repo: str, number: int) -> str | None:
        """Why the Ticket was escalated, if it was."""
        return self._ticket_escalations.get((repo, number))

    # --- Bar (ticket #29) ---

    def script_diff(self, *files: FileChange) -> None:
        """Make the next PR opened carry these changed files."""
        self._next_diff = files

    def edit_ticket_after_claim(
        self, repo: str, number: int, *, body: str = "", comment_id: str = ""
    ) -> None:
        """Have the Ticket edited (a new body or comment) just after it is claimed."""
        edit = {k: v for k, v in (("body", body), ("last_comment_id", comment_id)) if v}
        self._edits_on_claim[(repo, number)] = edit

    def fail_diff_reads(self) -> None:
        """Make reading a PR's diff fail, as GitHub does for a diff too large."""
        self._fail_diff = True

    def heal_diff_reads(self) -> None:
        """Make reading a PR's diff work again."""
        self._fail_diff = False

    def read_diff(self, pr: PullRequestRef) -> PullRequestDiff:
        """The diff scripted for the PR, at the PR's current head."""
        if self._fail_diff:
            raise ForgeError(f"the diff of {pr.repo}#{pr.number} is too large")
        diff = self._diffs[pr.number]
        pull = self._pulls.get(pr)
        return diff if pull is None else diff.model_copy(update={"head_sha": pull.head})

    def read_claim(self, repo: str, number: int) -> Claim | None:
        """The claim recorded for the Ticket, if any."""
        return self._claims.get((repo, number))

    def unclassified_prs(self, repo: str) -> list[PullRequest]:
        """Open Depot PRs of `repo` with no Tier, in the order they opened."""
        self._require_installed(repo)
        return [
            pr
            for pr in self._prs
            if pr.repo == repo
            and pr.branch.startswith("depot/")
            and pr.number not in self._tiers
        ]

    def read_tier(self, pr: PullRequestRef) -> Tier | None:
        """The PR's Tier, or None while it is unclassified."""
        return self._tiers.get(pr.number)

    def set_tier(
        self,
        pr: PullRequestRef,
        tier: Tier,
        why: str,
        *,
        escalation: bool = False,
        held: bool = False,
    ) -> None:
        """Replace the PR's Tier, edit its one why-comment, set its needs-jeff."""
        self._tiers[pr.number] = tier
        self._whys[pr.number] = why
        if held and tier is not Tier.T2:
            self._pr_escalated.add(pr.number)
            self._lane.discard(pr.number)
            self._merging.discard(pr.number)
        elif tier is Tier.T2:
            if escalation and pr.number not in self._pr_mentioned:
                self._pr_mentioned.add(pr.number)  # a re-stamp does not mention again
                self._mentions.append((pr.repo, f"pr#{pr.number}"))
            self._pr_escalated.add(pr.number)
            self._lane.discard(pr.number)
            self._merging.discard(pr.number)
        else:
            self._pr_escalated.discard(pr.number)
            self._lane.add(pr.number)
            self._queued.setdefault(pr.number, (self._clock(), len(self._queued)))

    def tier_of(self, pr: PullRequest) -> Tier | None:
        """The one Tier the PR carries, or None while it is unclassified."""
        return self._tiers.get(pr.number)

    def why_of(self, pr: PullRequest) -> str:
        """The text of the PR's one why-comment."""
        return self._whys[pr.number]

    def why_comment_count(self, pr: PullRequest) -> int:
        """How many why-comments the PR has: edits never add one."""
        return 1 if pr.number in self._whys else 0

    def waits_for_merge_lane(self, pr: PullRequest) -> bool:
        """True when the PR is labelled to wait for the Merge lane."""
        return pr.number in self._lane

    # --- Merge lane (ticket #35) ---

    def lane_queue(self, repo: str) -> list[LanePR]:
        """Open T0/T1 PRs of `repo` with a Ticket in review, FIFO by why-comment time."""
        self._require_installed(repo)
        found: list[LanePR] = []
        for pr in self._prs:
            ref = PullRequestRef(repo=repo, number=pr.number)
            pull = self._pulls.get(ref)
            ticket = ticket_of_branch(pr.branch)
            if (
                pr.repo != repo
                or pr.number not in self._lane
                or pull is None
                or pull.merged
                or ticket is None
                or self._issue_state(repo, ticket) is not TicketState.IN_REVIEW
            ):
                continue
            found.append(
                LanePR(
                    ref=ref,
                    ticket=ticket,
                    queued_at=self._queued[pr.number][0],
                    merging=pr.number in self._merging,
                )
            )
        return sorted(found, key=lambda e: self._queued[e.ref.number])

    def mark_merging(self, pr: PullRequestRef) -> None:
        """Mark `pr` as the lane head."""
        self._merging.add(pr.number)

    def read_classification(self, pr: PullRequestRef) -> Classification | None:
        """The Tier with the head and diff hash last recorded for it."""
        known = self._classified.get(pr.number)
        if known is None or pr.number not in self._tiers:
            return None
        return Classification(
            tier=self._tiers[pr.number], head_sha=known[0], diff_digest=known[1]
        )

    def record_classification(
        self, pr: PullRequestRef, head_sha: str, diff_digest: str
    ) -> None:
        """Record the head and diff hash the Tier holds for."""
        if pr.number not in self._whys:
            raise ForgeError(f"{pr.repo}#{pr.number} has no why-comment")
        self._classified[pr.number] = (head_sha, diff_digest)

    def script_update_changes_diff(
        self, pr: PullRequestRef, *files: FileChange
    ) -> None:
        """Make the PR's own diff become `files` when its branch is next updated."""
        self._update_diffs[pr] = files

    def script_conflict(self, pr: PullRequestRef) -> None:
        """Make the PR conflict with its base, so update-branch raises."""
        self._pulls[pr].conflicts = True

    def times_updated(self, pr: PullRequestRef) -> int:
        """How many times the PR's branch was updated from its base."""
        return self._pulls[pr].updates

    def merged_prs(self, repo: str) -> list[int]:
        """The numbers of the PRs of `repo` that merged, in order."""
        return [
            ref.number
            for ref, pull in self._pulls.items()
            if ref.repo == repo and pull.merged
        ]

    def is_lane_head(self, pr: PullRequest) -> bool:
        """True when the PR carries the lane-head mark."""
        return pr.number in self._merging

    # --- Gate soundness (ticket #25) ---

    def add_pr(self, pr: PullRequestRef, head: str, conflicts: bool = False) -> None:
        """Open `pr` at `head`, its required check not yet finished."""
        self._require_installed(pr.repo)
        self._pulls[pr] = _PullRequest(head=head, conflicts=conflicts)

    def head_sha(self, pr: PullRequestRef) -> str:
        """The current head of `pr`."""
        return self._pulls[pr].head

    def withhold_workflows_permission(self, repo: str) -> None:
        """Make the App's token on `repo` lack the `workflows` permission."""
        self._no_workflows.add(repo)

    def require_no_check(self, repo: str, *, open_gate: bool) -> None:
        """Make `repo` carry no required check (or put it back): its Gate is open."""
        if open_gate:
            self._open_gates.add(repo)
        else:
            self._open_gates.discard(repo)

    def run_ci(self, pr: PullRequestRef, passed: bool) -> None:
        """Finish the required check on `pr`'s head."""
        self._pulls[pr].ci = passed

    def push(self, pr: PullRequestRef, head: str) -> None:
        """Push a new head; the required check starts over."""
        pull = self._pulls[pr]
        pull.head = head
        pull.ci = None

    def advance_base(self, repo: str) -> None:
        """The base branch of `repo` moves on: every open pull request is behind."""
        for ref, pull in self._pulls.items():
            if ref.repo == repo and not pull.merged:
                pull.behind = True

    def gate_status(self, pr: PullRequestRef, sha: str) -> GateStatus:
        """Merged, then head-moved, then behind, then the check's own result."""
        pull = self._pulls[pr]
        if pull.merged:
            return GateStatus.MERGED
        if pull.head != sha:
            return GateStatus.HEAD_MOVED
        if pr.repo in self._open_gates:
            raise ForgeError(f"{pr.repo} has no required checks: the Gate is open")
        if pull.behind:
            return GateStatus.BEHIND
        if pull.ci is None:
            return GateStatus.PENDING
        return GateStatus.PASSING if pull.ci else GateStatus.FAILING

    def update_branch(self, pr: PullRequestRef) -> str:
        """Merge the base in: a new head, no longer behind, the check starts over."""
        pull = self._pulls[pr]
        if pull.conflicts:
            raise BranchConflictError(f"{pr.repo}#{pr.number} conflicts with its base")
        if pull.behind:
            pull.updates += 1
            pull.head = f"{pull.head}+update{pull.updates}"
            pull.behind = False
            pull.ci = None
            if pr in self._update_diffs:
                old = self._diffs[pr.number]
                self._diffs[pr.number] = old.model_copy(
                    update={"files": self._update_diffs.pop(pr)}
                )
        return pull.head

    def merge(self, pr: PullRequestRef, sha: str) -> None:
        """Merge `sha` now: any other head fails, and so does one not green and fresh."""
        pull = self._pulls[pr]
        if pull.head != sha:
            raise HeadMovedError(
                f"{pr.repo}#{pr.number} head is {pull.head}, not {sha}"
            )
        if pull.merged or pull.ci is not True or pull.behind:
            raise NotMergeableError(f"{pr.repo}#{pr.number} is not mergeable yet")
        pull.merged = True
        self._pr_merged_at[pr.number] = self._clock()

    # --- Assessor (ticket #30) ---

    def set_ticket_context(
        self,
        repo: str,
        number: int,
        *,
        brief: str | None = None,
        parent_title: str | None = None,
        parent_body: str | None = None,
    ) -> None:
        """Give a Ticket an Agent Brief and a parent, as comments and sub-issues would."""
        ticket = self._ticket(repo, number)
        self._contexts[(repo, number)] = TicketContext(
            title=ticket.title,
            body=ticket.body,
            brief=brief,
            parent_title=parent_title,
            parent_body=parent_body,
        )

    def read_ticket_context(self, repo: str, number: int) -> TicketContext:
        """The Ticket with whatever brief and parent were set."""
        ticket = self._ticket(repo, number)
        known = self._contexts.get((repo, number))
        if known is not None:
            return known
        return TicketContext(title=ticket.title, body=ticket.body)

    # --- Ticket facts ---

    def add_ticket(  # noqa: PLR0913 - one keyword per fact a test may set
        self,
        repo: str,
        number: int,
        title: str = "A Ticket",
        *,
        created_at: datetime | None = None,
        bug: bool = False,
        labels: tuple[str, ...] = (),
        claimed: bool = False,
        sub_issues: bool = False,
        problem_statement: bool = False,
        blockers: tuple[bool, ...] | None = (),
        parent_has_work: bool = False,
        unblocks: int = 0,
    ) -> None:
        """Add an open ready Ticket to `repo` with the given facts."""
        self._require_installed(repo)
        self._tickets.setdefault(repo, []).append(
            Ticket(
                number=number,
                title=title,
                created_at=created_at or self._clock(),
                is_bug=bug,
                labels=labels,
                claimed=claimed,
                has_sub_issues=sub_issues,
                has_problem_statement=problem_statement,
                blockers_completed=blockers,
                parent_has_work=parent_has_work,
                unblocks=unblocks,
            )
        )

    def set_running(self, repo: str, count: int) -> None:
        """Say `count` Tickets in `repo` are running."""
        self._running[repo] = count

    def list_tickets(self, repo: str) -> list[Ticket]:
        """The Tickets added to `repo`."""
        self._require_installed(repo)
        return [
            ticket.model_copy(update={"claimed": True})
            if self._issue_state(repo, ticket.number)
            not in (None, TicketState.UNCLAIMED)
            else ticket
            for ticket in self._tickets.get(repo, [])
        ]

    def _issue_state(self, repo: str, number: int) -> TicketState | None:
        issue = self._issues.get((repo, number))
        return issue.state if issue else None

    def count_running(self, repo: str) -> int:
        """The count set with `set_running`, plus Tickets claimed for a `depot run`."""
        self._require_installed(repo)
        claimed = sum(
            1
            for (issue_repo, _), issue in self._issues.items()
            if issue_repo == repo and issue.state is TicketState.RUNNING
        )
        return self._running.get(repo, 0) + claimed

    # --- The watch daemon (ticket #34) ---

    def set_claim(self, repo: str, number: int, claim: Claim) -> None:
        """Record `claim` as the live claim on a running Ticket, as a past host left it."""
        self._claims[(repo, number)] = claim
        self._claimed_at[(repo, number)] = self._clock()

    def running_tickets(self, repo: str) -> list[RunningTicket]:
        """Running Tickets that have a claim on record."""
        self._require_installed(repo)
        return [
            RunningTicket(
                repo=repo,
                number=number,
                claim=self._claims[(repo, number)],
                since=self._claimed_at.get((repo, number)),
            )
            for (issue_repo, number), issue in self._issues.items()
            if issue_repo == repo
            and issue.state is TicketState.RUNNING
            and (repo, number) in self._claims
        ]

    def move_to_review(self, repo: str, number: int) -> None:
        """End the attempt as in review."""
        self._set_state(repo, number, TicketState.IN_REVIEW)

    # --- Run failure handling (ticket #28) ---

    def release_ticket(self, repo: str, number: int, reason: str) -> None:
        """Take the Ticket back to unclaimed, remembering why."""
        self._claims.pop((repo, number), None)
        self._set_state(repo, number, TicketState.UNCLAIMED)
        self._released[(repo, number)] = reason

    def notify_owner(self, repo: str, number: int, message: str) -> None:
        """Record the owner-mentioning comment."""
        self._owner_notes.append((repo, number, message))
        self._mentions.append((repo, f"ticket#{number}"))

    @staticmethod
    def _issue_url(number: int) -> str:
        return f"https://fake.example/jeffrichley/depot/issues/{number}"

    # What a test reads back or does as Jeff

    def release_reason(self, repo: str, number: int) -> str | None:
        """Why the Ticket was released, if it was."""
        return self._released.get((repo, number))

    def mentions(self, repo: str) -> list[str]:
        """Each time Depot @-mentioned the owner in `repo`: `ticket#N`, `pr#N` or `pause`."""
        return [what for r, what in self._mentions if r == repo]

    def owner_notes(self, repo: str, number: int) -> list[str]:
        """The owner-mentioning comments Depot wrote on the Ticket, in order."""
        return [m for r, n, m in self._owner_notes if (r, n) == (repo, number)]

    def close_issue(self, url: str) -> None:
        """Jeff closes an issue Depot opened."""
        for pause in self._pauses:
            if self._issue_url(pause.number) == url:
                pause.is_open = False
                pause.closed_at = self._clock()

    def release_hold(self, pr: PullRequestRef) -> None:
        """Jeff removes `depot:needs-jeff` from a PR held by observe mode: it joins the lane."""
        self._pr_escalated.discard(pr.number)
        self._lane.add(pr.number)
        self._queued.setdefault(pr.number, (self._clock(), len(self._queued)))

    def remove_needs_jeff(self, repo: str, number: int) -> None:
        """Jeff removes `depot:needs-jeff` from a Ticket: it is back in line."""
        self._set_state(repo, number, TicketState.UNCLAIMED)

    # --- Revert counter (ticket #37) ---

    def add_merged_pr(  # noqa: PLR0913 - one keyword per fact a test may set
        self,
        repo: str,
        number: int,
        *,
        tier: Tier = Tier.T1,
        depot: bool = True,
        merged_at: datetime | None = None,
        resolved: bool = False,
        commits_after_escalation: bool = False,
        conflicts: int | None = None,
        ticket: int | None = None,
        merged_by: str = "jeffrichley",
        created_at: datetime | None = None,
        human_commits: int = 0,
    ) -> PullRequestRef:
        """Put a merged PR on `repo`; `depot=False` is one Depot did not open.

        `conflicts` is the update-branch conflicts it hit; a resolved PR hit one unless
        said otherwise.
        """
        self._require_installed(repo)
        ref = PullRequestRef(repo=repo, number=number)
        self._merged[ref] = _Merged(
            tier,
            depot,
            merged_at or self._clock(),
            resolved,
            commits_after_escalation,
            int(resolved) if conflicts is None else conflicts,
            ticket=number if ticket is None else ticket,
            created_at=created_at,
            merged_by=merged_by,
            human_commits=human_commits,
        )
        return ref

    def revert(
        self, pr: PullRequestRef, url: str, *, at: datetime | None = None
    ) -> None:
        """A later change on the default branch reverts `pr` (a commit or a button PR)."""
        self._merged[pr].revert_url = url
        self._merged[pr].reverted_at = at or self._clock()

    def mark_reverted_by_hand(self, pr: PullRequestRef) -> None:
        """Jeff puts the Revert label on `pr`, for a fix-forward Depot cannot see."""
        self._merged[pr].reverted = True
        self._merged[pr].marked_at = self._clock()

    def mark_incident(self, pr: PullRequestRef) -> None:
        """Jeff marks `pr` an Incident, on the PR or on an issue linking it."""
        self._merged[pr].incident = True
        self._merged[pr].incident_at = self._clock()

    def is_marked_reverted(self, pr: PullRequestRef) -> bool:
        """True when `pr` carries the Revert mark."""
        return self._merged[pr].reverted

    def revert_comments(self, pr: PullRequestRef) -> int:
        """How many revert comments Depot wrote on `pr`."""
        return self._merged[pr].mark_comments

    def find_reverts(self, repo: str, since: datetime) -> list[DetectedRevert]:
        """Reverted Depot PRs of `repo` merged since `since`."""
        self._require_installed(repo)
        return [
            DetectedRevert(
                original=ref, revert_url=merged.revert_url, marked=merged.reverted
            )
            for ref, merged in self._merged.items()
            if ref.repo == repo
            and merged.depot
            and merged.revert_url is not None
            and merged.reverted_at is not None
            and merged.reverted_at >= since
        ]

    def mark_reverted(self, pr: PullRequestRef, revert_url: str) -> None:
        """Label `pr` reverted and comment once."""
        merged = self._merged[pr]
        if not merged.reverted:
            merged.revert_url = revert_url
            merged.reverted = True
            merged.detected = True
            merged.marked_at = self._clock()
            merged.mark_comments += 1

    def revert_counts(self, repo: str, since: datetime) -> RepoCounts:
        """Count the Depot PRs of `repo` merged since `since`, per Tier."""
        self._require_installed(repo)
        by_tier: dict[Tier, TierCounts] = {}
        for tier in Tier:
            mine = [
                m
                for ref, m in self._merged.items()
                if ref.repo == repo
                and m.depot
                and m.tier is tier
                and m.merged_at >= since
            ]
            struck = [m for m in mine if m.reverted or m.incident]
            by_tier[tier] = TierCounts(
                merged=len(mine),
                reverts=sum(m.reverted for m in mine),
                incidents=sum(m.incident for m in mine),
                over_escalation=sum(
                    tier is Tier.T2 and not m.commits_after_escalation for m in mine
                ),
                conflicts=sum(m.conflicts for m in mine),
                resolved_merged=sum(m.resolved for m in mine),
                resolved_struck=sum(m.resolved for m in struck),
                clean_merged=sum(not m.resolved for m in mine),
                clean_struck=sum(not m.resolved for m in struck),
            )
        return RepoCounts(
            repo=repo, window_days=(self._clock() - since).days, by_tier=by_tier
        )

    # --- Resolver (ticket #36) ---

    def resolve_count(self, pr: PullRequestRef) -> int:
        """How many Resolver runs were recorded on the PR."""
        return len(self._resolves.get(pr.number, []))

    def record_resolve(self, pr: PullRequestRef, run_id: str) -> None:
        """Add one resolver comment for `run_id`."""
        self._resolves.setdefault(pr.number, []).append(run_id)

    def mark_resolved(self, pr: PullRequestRef) -> None:
        """Mark the PR resolved."""
        self._resolved.add(pr.number)

    def conflicting_siblings(self, pr: PullRequestRef) -> list[Sibling]:
        """The siblings scripted for the PR."""
        return list(self._siblings.get(pr.number, []))

    def script_siblings(self, pr: PullRequestRef, *siblings: Sibling) -> None:
        """Say which merged PRs the conflict on `pr` comes from."""
        self._siblings[pr.number] = list(siblings)

    def land_resolution(
        self, pr: PullRequestRef, head: str, *files: FileChange
    ) -> None:
        """A Resolver's force-push lands on the PR: a new head, no conflict, a new diff.

        Without `files` the PR's own diff is unchanged. The required check starts over.
        """
        pull = self._pulls[pr]
        pull.head = head
        pull.conflicts = False
        pull.behind = False
        pull.ci = None
        if files:
            old = self._diffs[pr.number]
            self._diffs[pr.number] = old.model_copy(update={"files": files})

    def resolve_run_ids(self, pr: PullRequestRef) -> list[str]:
        """The run ids of the Resolver runs recorded on the PR, oldest first."""
        return list(self._resolves.get(pr.number, []))

    def is_marked_resolved(self, pr: PullRequestRef) -> bool:
        """True when the PR carries the resolved mark."""
        return pr.number in self._resolved

    # --- depot status (ticket #39) ---

    def escalations(self, repo: str) -> list[Escalation]:
        """Escalated Tickets and T2 pull requests of `repo`."""
        self._require_installed(repo)
        found = [
            Escalation(
                repo=repo,
                number=number,
                kind=EscalationKind.TICKET,
                title=self._issues[(repo, number)].title,
                url=f"https://fake.example/{repo}/issues/{number}",
                action="remove the needs-jeff label to put it back in line",
            )
            for (issue_repo, number), issue in self._issues.items()
            if issue_repo == repo and issue.state is TicketState.NEEDS_JEFF
        ]
        found.extend(
            Escalation(
                repo=repo,
                number=pr.number,
                kind=EscalationKind.PULL_REQUEST,
                title=self._pr_titles.get(pr.number, ""),
                url=pr.url,
                action="review it, then merge or close it",
            )
            for pr in self._prs
            if pr.repo == repo and pr.number in self._pr_escalated
        )
        return found

    # --- Pause tripwire (ticket #38) ---

    def _open_pause(self, repo: str) -> _Pause | None:
        return next((p for p in self._pauses if p.repo == repo and p.is_open), None)

    def pause_issue(self, repo: str) -> str | None:
        """The open Pause issue of `repo`, if any."""
        self._require_installed(repo)
        pause = self._open_pause(repo)
        return self._issue_url(pause.number) if pause else None

    def unrecorded_strikes(self, repo: str, since: datetime) -> list[PullRequestRef]:
        """Struck T0/T1 Depot PRs merged since `since` that no Pause issue names yet."""
        self._require_installed(repo)
        named = {pr for p in self._pauses for pr in p.strikes}
        return [
            ref
            for ref, m in self._merged.items()
            if ref.repo == repo
            and m.depot
            and m.tier is not Tier.T2
            and (m.reverted or m.incident)
            and m.merged_at >= since
            and ref not in named
        ]

    def record_strike(self, repo: str, pr: PullRequestRef, why: str) -> str:  # noqa: ARG002 - the why is GitHub's text
        """Open the repo's Pause issue, or add `pr` to the open one; once per PR."""
        self._require_installed(repo)
        pause = self._open_pause(repo)
        if pause is None:
            self._issue_count += 1
            pause = _Pause(self._issue_count, repo, opened_at=self._clock())
            self._pauses.append(pause)
            self._mentions.append((repo, "pause"))  # only the opening one mentions
        if pr not in pause.strikes:
            pause.strikes.append(pr)
        return self._issue_url(pause.number)

    # What a test reads back

    def pause_issues_opened(self, repo: str) -> int:
        """How many Pause issues were ever opened on `repo`."""
        return sum(p.repo == repo for p in self._pauses)

    def pause_strikes(self, repo: str) -> list[PullRequestRef]:
        """The PRs named on `repo`'s open Pause issue, in order."""
        pause = self._open_pause(repo)
        return list(pause.strikes) if pause else []

    # --- depot export (ticket #48) ---

    def record_decision(self, pr: PullRequestRef, record: DecisionRecord) -> None:
        """Hold the decision for `pr`, replacing an earlier one."""
        if pr.number not in self._whys and pr not in self._merged:
            raise ForgeError(f"{pr.repo}#{pr.number} has no why-comment")
        self._decisions[pr] = record

    def read_decision(self, pr: PullRequestRef) -> DecisionRecord | None:
        """The decision last recorded on `pr`."""
        return self._decisions.get(pr)

    def pull_history(
        self, repo: str, since: datetime, limit: int | None = None
    ) -> list[PullHistory]:
        """Depot PRs of `repo` touched since `since` (the newest `limit`), by number."""
        self._require_installed(repo)
        found = [
            h
            for h in (*self._merged_history(repo), *self._opened_history(repo))
            if h.updated_at >= since
        ]
        newest = sorted(found, key=lambda h: (h.updated_at, h.number), reverse=True)
        return sorted(newest[:limit], key=lambda h: h.number)

    def _merged_history(self, repo: str) -> list[PullHistory]:
        found: list[PullHistory] = []
        for ref, m in self._merged.items():
            if ref.repo != repo or not m.depot:
                continue
            created = m.created_at or m.merged_at
            touched = [created, m.merged_at, m.marked_at, m.incident_at]
            strikes: list[Strike] = []
            if m.reverted:
                strikes.append(
                    Strike(
                        kind="revert",
                        source_url=m.revert_url,
                        struck_at=m.marked_at,
                        detected=m.detected,
                    )
                )
            if m.incident:
                strikes.append(
                    Strike(
                        kind="incident",
                        source_url=None,
                        struck_at=m.incident_at,
                        detected=False,
                    )
                )
            decision = self._decisions.get(ref)
            is_t2 = m.tier is Tier.T2
            found.append(
                PullHistory(
                    repo=repo,
                    number=ref.number,
                    ticket=m.ticket,
                    branch=f"depot/{m.ticket}-fake{ref.number}",
                    run_id=f"fake{ref.number}",
                    created_at=created,
                    updated_at=max(t for t in touched if t is not None),
                    merged_at=m.merged_at,
                    merged_by=m.merged_by,
                    closed_unmerged=False,
                    tier=m.tier,
                    tier_marked=True,
                    decision=decision,
                    classified_sha=decision.classified_sha if decision else None,
                    strikes=tuple(strikes),
                    escalated_at=created if is_t2 else None,
                    commits_after_escalation=(
                        int(m.commits_after_escalation) if is_t2 else None
                    ),
                    over_escalation=is_t2 and not m.commits_after_escalation,
                    resolver_runs=m.conflicts,
                    resolved=m.resolved,
                    human_commits_after_verdict=(
                        m.human_commits if decision and decision.verdict_tier else None
                    ),
                )
            )
        return found

    def _opened_history(self, repo: str) -> list[PullHistory]:
        found: list[PullHistory] = []
        every = [(pr, True) for pr in self._prs] + [
            (pr, False) for pr in self._closed_unmerged_prs
        ]
        for pr, is_open in every:
            ref = PullRequestRef(repo=repo, number=pr.number)
            if pr.repo != repo or not pr.branch.startswith("depot/"):
                continue
            created = self._pr_created[pr.number]
            merged_at = self._pr_merged_at.get(pr.number)
            tier = self._tiers.get(pr.number)
            decision = self._decisions.get(ref)
            ticket = ticket_of_branch(pr.branch)
            found.append(
                PullHistory(
                    repo=repo,
                    number=pr.number,
                    ticket=ticket,
                    branch=pr.branch,
                    run_id=pr.branch.partition("-")[2] or None,
                    created_at=created,
                    updated_at=merged_at or created,
                    merged_at=merged_at,
                    merged_by="depot[bot]" if merged_at else None,
                    closed_unmerged=not is_open,
                    tier=tier,
                    tier_marked=pr.number in self._tiers,
                    decision=decision,
                    classified_sha=(
                        decision.classified_sha
                        if decision
                        else (
                            self._classified[pr.number][0]
                            if pr.number in self._classified
                            else None
                        )
                    ),
                    escalated_at=created if tier is Tier.T2 else None,
                    commits_after_escalation=0 if tier is Tier.T2 else None,
                    over_escalation=bool(merged_at and tier is Tier.T2),
                    resolver_runs=len(self._resolves.get(pr.number, [])),
                    resolved=pr.number in self._resolved,
                )
            )
        return found

    def pause_events(self, repo: str, since: datetime) -> list[PauseEvent]:
        """Pauses of `repo` opened or closed since `since`, oldest first."""
        self._require_installed(repo)
        events = [
            PauseEvent(
                repo=repo,
                url=self._issue_url(p.number),
                opened_at=p.opened_at or self._clock(),
                closed_at=p.closed_at,
                strike_prs=tuple(sorted(pr.number for pr in p.strikes)),
            )
            for p in self._pauses
            if p.repo == repo
            and max(t for t in (p.opened_at, p.closed_at) if t is not None) >= since
        ]
        return sorted(events, key=lambda e: (e.opened_at, e.url))
