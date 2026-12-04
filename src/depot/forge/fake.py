"""`FakeForge`: the Forge held as domain facts in memory, for every core test."""

import hashlib
from collections.abc import Callable
from datetime import datetime, timedelta

from depot.forge.base import (
    AlreadyClaimedError,
    AppNotInstalledError,
    Claim,
    ForgeError,
    GateReport,
    PullRequest,
    Scope,
    Ticket,
    TicketState,
    Token,
)

WRITE_PERMISSIONS = {
    "contents": "write",
    "pull_requests": "write",
    "issues": "write",
    "checks": "read",
    "metadata": "read",
}
SANDBOX_PERMISSIONS = {"issues": "read", "contents": "read"}


class FakeForge:
    """In-memory Forge. Facts are set with `add_repo`; a repo not added has no App."""

    def __init__(self, clock: Callable[[], datetime]) -> None:
        """Hold no repos yet; `clock` stamps token expiry."""
        self._clock = clock
        self._depot_tomls: dict[str, str | None] = {}
        self._gate_problems: dict[str, tuple[str, ...]] = {}
        self._minted = 0
        # Dispatch (ticket #27)
        self._tickets: dict[tuple[str, int], Ticket] = {}
        self._claims: dict[tuple[str, int], Claim] = {}
        self._prs: list[PullRequest] = []
        self._pr_escalated: set[int] = set()
        self._pr_titles: dict[int, str] = {}
        self._pr_bodies: dict[int, str] = {}
        self._ticket_escalations: dict[tuple[str, int], str] = {}
        self._claim_lost_to_other: set[tuple[str, int]] = set()
        self.minted_tokens: list[Token] = []

    def add_repo(
        self,
        repo: str,
        depot_toml: str | None = None,
        gate_problems: tuple[str, ...] = (),
    ) -> None:
        """Install the App on `repo` with the given `depot.toml` and Gate problems."""
        self._depot_tomls[repo] = depot_toml
        self._gate_problems[repo] = gate_problems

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
        return self._mint(repo, WRITE_PERMISSIONS)

    def sandbox_token(self, repo: str) -> Token:
        """Mint a read-only token for an installed repo."""
        return self._mint(repo, SANDBOX_PERMISSIONS)

    def read_depot_toml(self, repo: str) -> str | None:
        """Return the repo's `depot.toml` text, if it has one."""
        self._require_installed(repo)
        return self._depot_tomls[repo]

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

    def add_ticket(  # noqa: PLR0913 - one knob per fact a test may set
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
        self._tickets[(repo, number)] = Ticket(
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
        return pr

    def lose_next_claim(self, repo: str, number: int) -> None:
        """Make another host win the race for this Ticket's next claim."""
        self._claim_lost_to_other.add((repo, number))

    def _ticket(self, repo: str, number: int) -> Ticket:
        self._require_installed(repo)
        try:
            return self._tickets[(repo, number)]
        except KeyError:
            raise ForgeError(f"no issue {repo}#{number}") from None

    def _set_state(self, repo: str, number: int, state: TicketState) -> None:
        ticket = self._ticket(repo, number)
        self._tickets[(repo, number)] = ticket.model_copy(update={"state": state})

    def get_ticket(self, repo: str, number: int) -> Ticket:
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
        self._claims[key] = claim
        self._set_state(repo, number, TicketState.RUNNING)

    def count_running(self, repos: tuple[str, ...]) -> int:
        """Count the running Tickets on `repos`."""
        return sum(
            1
            for (repo, _), ticket in self._tickets.items()
            if repo in repos and ticket.state is TicketState.RUNNING
        )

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

    def attempt_branch(self, number: int, run_id: str) -> str:
        """`depot/<n>-<run_id>`."""
        return f"depot/{number}-{run_id}"

    def open_pr(
        self, repo: str, number: int, branch: str, title: str, body: str
    ) -> PullRequest:
        """Open a PR, move the Ticket to review and escalate the PR (fail closed)."""
        self._ticket(repo, number)
        pr = PullRequest(
            repo=repo,
            number=1000 + len(self._prs) + 1,
            url=f"https://fake.example/{repo}/pull/{1000 + len(self._prs) + 1}",
            branch=branch,
        )
        self._prs.append(pr)
        self._pr_titles[pr.number] = title
        self._pr_bodies[pr.number] = body
        self._pr_escalated.add(pr.number)
        self._set_state(repo, number, TicketState.IN_REVIEW)
        return pr

    def escalate_ticket(self, repo: str, number: int, reason: str) -> None:
        """Route the Ticket to Jeff."""
        self._set_state(repo, number, TicketState.NEEDS_JEFF)
        self._ticket_escalations[(repo, number)] = reason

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
