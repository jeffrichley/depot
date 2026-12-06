"""`GitHubForge`: the only real Forge, an App-authenticated REST client.

It owns every GitHub encoding. The sandbox token is cut to `issues: read` and
`contents: read` on one repo; the host's write token is cached only while more than
ten minutes remain on it.
"""

import hashlib
import json
import re
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from itertools import islice
from typing import Any
from urllib.parse import quote

import httpx
import jwt

from depot.config import Credentials
from depot.forge.base import (
    TOKEN_MIN_REMAINING_SECONDS,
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
    Ticket,
    TicketContext,
    TicketDetail,
    TicketState,
    Tier,
    Token,
    ticket_of_branch,
)
from depot.forge.github_export import (
    CLASSIFIED,
    DECISION,
    WHY_MARK,
    GitHubExport,
    decode_decision,
    encode_decision,
)
from depot.forge.github_http import PAGE, paged
from depot.forge.github_pause import GitHubPause
from depot.forge.github_resolver import GitHubResolver
from depot.forge.github_reverts import GitHubReverts

API_URL = "https://api.github.com"
API_VERSION = "2022-11-28"
SANDBOX_PERMISSIONS = {"issues": "read", "contents": "read"}
# Clock skew allowance on the App JWT's `iat`, and its lifetime (GitHub's cap is 10 min).
JWT_BACKDATE_SECONDS = 60
JWT_LIFETIME_SECONDS = 540
# `update_branch` is asynchronous on GitHub: poll for the new head this many times.
UPDATE_POLLS = 30
UPDATE_POLL_SECONDS = 2.0
SUCCESS = "success"

# Depot's own label encoding; none of it leaves this module.
READY_LABEL = "ready-for-agent"
STATE_LABEL_PREFIX = "depot:"
RUNNING_LABEL = "depot:running"
PROBLEM_STATEMENT = "## Problem Statement"
# One page per repo: PAGE open ready Tickets. GitHub rejects a GraphQL query whose
# connection limits multiply past 500,000 nodes, so every nested connection is capped:
# each Ticket costs about 1,700 nodes (a hundred of them ~170,000), not 7,700.
NODE_LIMIT = 500_000
OWN_LABELS = 30  # labels read on the Ticket itself
OTHER_LABELS = 20  # labels read on a dependant or a sibling
BLOCKED_BY = 50  # blockers read per Ticket
BLOCKING = 25  # dependants read per Ticket
SIBLINGS = 50  # siblings read under the parent
CLOSED_SCAN = 300  # the most recently updated closed PRs `release_closed_reviews` reads
DIFF_READS = 3  # tries at a diff and head that agree before failing closed

TICKETS_QUERY = (
    """
query($owner: String!, $name: String!, $ready: [String!], $page: Int!) {
  repository(owner: $owner, name: $name) {
    issues(first: $page, states: OPEN, labels: $ready) {
      nodes {
        number title body createdAt
        labels(first: @OWN@) { nodes { name } }
        subIssues(first: 1) { totalCount }
        blockedBy(first: @BLOCKED_BY@) { nodes { number state stateReason } }
        blocking(first: @BLOCKING@) {
          nodes { number state labels(first: @OTHER@) { nodes { name } } }
        }
        parent {
          number
          subIssues(first: @SIBLINGS@) {
            nodes { number state stateReason labels(first: @OTHER@) { nodes { name } } }
          }
        }
      }
    }
  }
}
""".replace("@OWN@", str(OWN_LABELS))
    .replace("@OTHER@", str(OTHER_LABELS))
    .replace("@BLOCKED_BY@", str(BLOCKED_BY))
    .replace("@BLOCKING@", str(BLOCKING))
    .replace("@SIBLINGS@", str(SIBLINGS))
)
RUNNING_QUERY = """
query($owner: String!, $name: String!, $running: [String!]) {
  repository(owner: $owner, name: $name) {
    issues(states: OPEN, labels: $running) { totalCount }
  }
}
"""


def _label_names(node: dict[str, Any]) -> list[str]:
    return [label["name"] for label in node["labels"]["nodes"]]


def _label_names_rest(issue: dict[str, Any]) -> list[str]:
    """Label names on a REST issue payload."""
    return [label["name"] for label in issue["labels"]]


def _parent_has_work(parent: dict[str, Any] | None, number: int) -> bool:
    """A sibling under the parent merged (closed as completed) or is in flight."""
    if parent is None:
        return False
    return any(
        sibling["number"] != number
        and (
            (sibling["state"] == "CLOSED" and sibling["stateReason"] == "COMPLETED")
            or any(
                name.startswith(STATE_LABEL_PREFIX) for name in _label_names(sibling)
            )
        )
        for sibling in parent["subIssues"]["nodes"]
    )


def _ticket(node: dict[str, Any]) -> Ticket:
    names = _label_names(node)
    blocked_by = node["blockedBy"]
    return Ticket(
        number=node["number"],
        title=node["title"],
        created_at=datetime.fromisoformat(node["createdAt"]),
        is_bug="bug" in names,
        labels=tuple(n for n in names if not n.startswith(STATE_LABEL_PREFIX)),
        claimed=any(n.startswith(STATE_LABEL_PREFIX) for n in names),
        has_sub_issues=node["subIssues"]["totalCount"] > 0,
        has_problem_statement=PROBLEM_STATEMENT in (node["body"] or ""),
        blockers_completed=(
            None
            if blocked_by is None
            else tuple(
                b["state"] == "CLOSED" and b["stateReason"] == "COMPLETED"
                for b in blocked_by["nodes"]
            )
        ),
        parent_has_work=_parent_has_work(node["parent"], node["number"]),
        unblocks=sum(
            1
            for d in node["blocking"]["nodes"]
            if d["state"] == "OPEN" and READY_LABEL in _label_names(d)
        ),
    )


# Dispatch encoding (ticket #27). Every Depot comment starts with COMMENT_MARK so it can
# be told from a person's; a claim comment also carries CLAIM_MARK and its run id, and a
# comment that ends an attempt carries END_MARK, so an old claim never blocks a retry.
COMMENT_MARK = "<!-- depot -->"
CLAIM_JSON = re.compile(r"```json\n(.*?)\n```", re.DOTALL)
CLAIM_MARK = "<!-- depot:claim"
END_MARK = "<!-- depot:end -->"
LABEL_IN_REVIEW = "depot:in-review"
LABEL_NEEDS_JEFF = "depot:needs-jeff"
# Bar encoding (ticket #29): one Tier label per PR, and one why-comment found by its mark.
LABEL_MERGING = "depot:merging"
# Merge lane encoding (ticket #35): the head and diff hash a Tier holds for, in the
# why-comment, so a restart reads them back; and `depot:merging` marks the lane head.
BRIEF_HEADING = "## Agent Brief"
HTTP_OK = 200
TIER_LABELS = {tier: f"depot:{tier.value}" for tier in Tier}


REVIEW_LINE = "Waiting for Jeff's review.\n\n"


def _t2_line(repo: str, escalation: bool) -> str:
    """A T2 why-comment's first line: a mention only when something broke."""
    if escalation:
        return f"@{repo.partition('/')[0]} this PR needs you.\n\n"
    return REVIEW_LINE


class GitHubForge:
    """Forge over the GitHub REST API, authenticated as Depot's App."""

    def __init__(
        self,
        credentials: Credentials,
        clock: Callable[[], datetime],
        client: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        """Wire the App identity, the injected clock and (for tests) a client."""
        self._credentials = credentials
        self._clock = clock
        self._sleep = sleep
        self._client = client or httpx.Client(base_url=API_URL, timeout=30)
        self._write_tokens: dict[str, Token] = {}
        self._reverts = GitHubReverts(self._call, clock)
        self._resolver = GitHubResolver(self._call)
        self._pause = GitHubPause(self._call, self._reverts)
        self._export = GitHubExport(self._call, self._reverts)

    # --- HTTP ---------------------------------------------------------------------

    def _request(
        self,
        method: str,
        path: str,
        bearer: str,
        *,
        accept: str = "application/vnd.github+json",
        json: dict[str, Any] | None = None,
    ) -> httpx.Response:
        return self._client.request(
            method,
            path,
            json=json,
            headers={
                "Authorization": f"Bearer {bearer}",
                "Accept": accept,
                "X-GitHub-Api-Version": API_VERSION,
            },
        )

    def _app_jwt(self) -> str:
        now = int(self._clock().timestamp())
        payload = {
            "iat": now - JWT_BACKDATE_SECONDS,
            "exp": now + JWT_LIFETIME_SECONDS,
            "iss": self._credentials.app_id,
        }
        return jwt.encode(payload, self._credentials.private_key, algorithm="RS256")

    def _installation_id(self, repo: str) -> int:
        response = self._request("GET", f"/repos/{repo}/installation", self._app_jwt())
        if response.status_code == httpx.codes.NOT_FOUND:
            raise AppNotInstalledError(repo)
        _ok(response, f"find the App's installation on {repo}")
        return int(response.json()["id"])

    def _mint(self, repo: str, permissions: dict[str, str] | None) -> Token:
        installation = self._installation_id(repo)
        body: dict[str, Any] = {"repositories": [repo.split("/")[1]]}
        if permissions is not None:
            body["permissions"] = permissions
        response = self._request(
            "POST",
            f"/app/installations/{installation}/access_tokens",
            self._app_jwt(),
            json=body,
        )
        _ok(response, f"mint an installation token for {repo}")
        data = response.json()
        return Token(
            value=data["token"],
            expires_at=datetime.fromisoformat(data["expires_at"]),
            repositories=tuple(r["name"] for r in data.get("repositories", [])),
            permissions=data["permissions"],
        )

    # --- Tokens -------------------------------------------------------------------

    def write_token(self, repo: str) -> Token:
        """Mint the host token for `repo`, reusing it while >10 min remain."""
        cached = self._write_tokens.get(repo)
        if cached is not None:
            remaining = cached.expires_at - self._clock()
            if remaining > timedelta(seconds=TOKEN_MIN_REMAINING_SECONDS):
                return cached
        token = self._mint(repo, None)
        self._write_tokens[repo] = token
        return token

    def sandbox_token(self, repo: str) -> Token:
        """Mint a fresh per-run token with `issues: read` and `contents: read`."""
        return self._mint(repo, SANDBOX_PERMISSIONS)

    # --- Repo facts ---------------------------------------------------------------

    def read_depot_toml(self, repo: str) -> str | None:
        """Fetch `depot.toml` from the default branch (no ref means the default)."""
        token = self.write_token(repo).value
        response = self._request(
            "GET",
            f"/repos/{repo}/contents/depot.toml",
            token,
            accept="application/vnd.github.raw+json",
        )
        if response.status_code == httpx.codes.NOT_FOUND:
            return None
        _ok(response, f"read depot.toml on {repo}")
        return response.text

    def has_ticket_label(self, repo: str) -> bool:
        """Whether the repo has a `ready-for-agent` label; a 404 means it has not."""
        token = self.write_token(repo).value
        response = self._request(
            "GET", f"/repos/{repo}/labels/{quote(READY_LABEL, safe='')}", token
        )
        if response.status_code == httpx.codes.NOT_FOUND:
            return False
        _ok(response, f"read the {READY_LABEL} label of {repo}")
        return True

    def verify_gate_config(self, repo: str) -> GateReport:
        """Check the default branch's rulesets for a sound Gate.

        Sound means: a required-status-checks rule that is strict and pins each
        check's source app, from rulesets that are active with an empty bypass list.
        """
        token = self.write_token(repo).value
        repo_response = self._request("GET", f"/repos/{repo}", token)
        _ok(repo_response, f"read {repo}")
        branch = repo_response.json()["default_branch"]
        rules_response = self._request(
            "GET", f"/repos/{repo}/rules/branches/{branch}", token
        )
        _ok(rules_response, f"read the rules on {repo}@{branch}")
        rules: list[dict[str, Any]] = rules_response.json()

        problems: list[str] = []
        checks = [r for r in rules if r["type"] == "required_status_checks"]
        if not checks:
            problems.append(f"no active required status checks rule on {branch}")
        for rule in checks:
            params = rule.get("parameters", {})
            if not params.get("strict_required_status_checks_policy"):
                problems.append("required checks are not strict (base can be stale)")
            required = params.get("required_status_checks", [])
            if not required:
                problems.append("the required status checks rule lists no checks")
            if len(required) > 1:
                problems.append(
                    "the Gate wants one always-running aggregate required check, "
                    f"not {len(required)}"
                )
            problems.extend(
                f"required check {check['context']!r} does not pin its source app"
                for check in required
                if check.get("integration_id") is None
            )
        for ruleset_id in sorted({r["ruleset_id"] for r in rules}):
            detail = self._request("GET", f"/repos/{repo}/rulesets/{ruleset_id}", token)
            _ok(detail, f"read ruleset {ruleset_id} on {repo}")
            ruleset = detail.json()
            if ruleset["enforcement"] != "active":
                problems.append(f"ruleset {ruleset['name']!r} is not active")
            if ruleset.get("bypass_actors"):
                problems.append(f"ruleset {ruleset['name']!r} has bypass actors")
        return GateReport(problems=tuple(problems))

    # --- Ticket facts ---------------------------------------------------------------

    def _graphql(
        self, repo: str, query: str, variables: dict[str, Any]
    ) -> dict[str, Any]:
        owner, name = repo.split("/")
        response = self._request(
            "POST",
            "/graphql",
            self.write_token(repo).value,
            json={
                "query": query,
                "variables": {"owner": owner, "name": name} | variables,
            },
        )
        _ok(response, f"query {repo}")
        body = response.json()
        if body.get("errors") and not body.get("data"):
            raise ForgeError(f"GitHub could not query {repo}: {body['errors']}")
        repository: dict[str, Any] = body["data"]["repository"]
        return repository

    def list_tickets(self, repo: str) -> list[Ticket]:
        """Open `ready-for-agent` issues with the facts the Selector orders by."""
        data = self._graphql(
            repo,
            TICKETS_QUERY,
            {"ready": [READY_LABEL], "page": PAGE},
        )
        return [_ticket(node) for node in data["issues"]["nodes"]]

    def count_running(self, repo: str) -> int:
        """Open issues carrying the running label."""
        data = self._graphql(repo, RUNNING_QUERY, {"running": [RUNNING_LABEL]})
        return int(data["issues"]["totalCount"])

    def remote_url(self, repo: str, scope: Scope) -> str:
        """An HTTPS remote carrying the sandbox token (READ) or write token (WRITE)."""
        token = (
            self.write_token(repo) if scope is Scope.WRITE else self.sandbox_token(repo)
        )
        return f"https://x-access-token:{token.value}@github.com/{repo}.git"

    # --- Dispatch (ticket #27) ----------------------------------------------------

    def _call(  # noqa: PLR0913 - one request: where, what, why, and what is fine
        self,
        method: str,
        repo: str,
        path: str,
        action: str,
        *,
        json: dict[str, Any] | None = None,
        ok_statuses: tuple[int, ...] = (),
    ) -> httpx.Response:
        response = self._request(
            method, f"/repos/{repo}{path}", self.write_token(repo).value, json=json
        )
        if (
            response.status_code == httpx.codes.UNPROCESSABLE_ENTITY
            and json is not None
            and method == "POST"
            and path.endswith("/labels")
            and "/issues/" in path
        ):
            # Adding a label the repo lacks makes GitHub create it, and parallel adds
            # of the same new label race: the loser gets a 422. Make the labels exist,
            # then add once more.
            for name in json["labels"]:
                self._create_label(repo, name)
            response = self._request(
                method, f"/repos/{repo}{path}", self.write_token(repo).value, json=json
            )
        if response.status_code not in ok_statuses:
            _ok(response, action)
        return response

    def _create_label(self, repo: str, name: str) -> None:
        """Make sure label `name` exists on `repo`; already existing is success."""
        response = self._request(
            "POST",
            f"/repos/{repo}/labels",
            self.write_token(repo).value,
            json={"name": name},
        )
        if response.status_code == httpx.codes.UNPROCESSABLE_ENTITY and any(
            error.get("code") == "already_exists"
            for error in response.json().get("errors", [])
        ):
            return
        _ok(response, f"create the label {name} on {repo}")

    def _comments(self, repo: str, number: int) -> list[dict[str, Any]]:
        return list(
            paged(
                self._call,
                repo,
                f"/issues/{number}/comments",
                f"read the comments on {repo}#{number}",
            )
        )

    @staticmethod
    def _state(labels: list[str]) -> TicketState:
        if LABEL_NEEDS_JEFF in labels:
            return TicketState.NEEDS_JEFF
        if LABEL_IN_REVIEW in labels:
            return TicketState.IN_REVIEW
        if RUNNING_LABEL in labels:
            return TicketState.RUNNING
        return TicketState.UNCLAIMED

    def get_ticket(self, repo: str, number: int) -> TicketDetail:
        """Read the issue, its Depot state from labels, and its last human comment."""
        issue = self._call(
            "GET", repo, f"/issues/{number}", f"read {repo}#{number}"
        ).json()
        body = issue.get("body") or ""
        human = [
            c for c in self._comments(repo, number) if COMMENT_MARK not in c["body"]
        ]
        return TicketDetail(
            repo=repo,
            number=number,
            title=issue["title"],
            body=body,
            state=self._state([label["name"] for label in issue["labels"]]),
            body_hash=hashlib.sha256(body.encode()).hexdigest(),
            last_comment_id=str(human[-1]["id"]) if human else None,
        )

    def _live_claims(self, repo: str, number: int) -> list[dict[str, Any]]:
        """Claim comments since the last comment that ended an attempt, oldest first."""
        live: list[dict[str, Any]] = []
        for comment in self._comments(repo, number):
            if END_MARK in comment["body"]:
                live = []
            elif CLAIM_MARK in comment["body"]:
                live.append(comment)
        return live

    def claim_ticket(self, repo: str, number: int, claim: Claim) -> None:
        """Label and comment, then re-read: the oldest live claim comment wins."""
        ticket = self.get_ticket(repo, number)
        if ticket.state is not TicketState.UNCLAIMED:
            raise AlreadyClaimedError(f"{repo}#{number} is {ticket.state.value}")
        mine = self._call(
            "POST",
            repo,
            f"/issues/{number}/comments",
            f"post the claim comment on {repo}#{number}",
            json={"body": _claim_comment(claim)},
        ).json()
        self._call(
            "POST",
            repo,
            f"/issues/{number}/labels",
            f"label {repo}#{number}",
            json={"labels": [RUNNING_LABEL]},
        )
        claims = self._live_claims(repo, number)
        if not claims or claims[0]["id"] != mine["id"]:
            self._call(
                "DELETE",
                repo,
                f"/issues/comments/{mine['id']}",
                "withdraw a lost claim",
                ok_statuses=(404,),
            )
            raise AlreadyClaimedError(f"{repo}#{number} was claimed by another host")

    def find_open_pr(self, repo: str, number: int) -> PullRequest | None:
        """The open PR whose head branch is `depot/<n>-*`."""
        prefix = f"depot/{number}-"
        for pr in paged(
            self._call, repo, "/pulls?state=open", f"list pull requests on {repo}"
        ):
            if pr["head"]["ref"].startswith(prefix):
                return _pull_request(repo, pr)
        return None

    def release_closed_reviews(self, repo: str) -> list[int]:
        """Drop `depot:in-review` from Tickets whose newest Depot PR closed unmerged."""
        waiting = {
            int(issue["number"])
            for issue in paged(
                self._call,
                repo,
                f"/issues?state=open&labels={quote(LABEL_IN_REVIEW, safe='')}",
                f"list the in-review Tickets on {repo}",
            )
            if "pull_request" not in issue
        }
        waiting = {n for n in waiting if self.find_open_pr(repo, n) is None}
        released: list[int] = []
        if not waiting:
            return released
        closed = paged(
            self._call,
            repo,
            "/pulls?state=closed&sort=updated&direction=desc",
            f"list the closed PRs of {repo}",
        )
        for pull in islice(closed, CLOSED_SCAN):
            number = ticket_of_branch(pull["head"]["ref"])
            if number not in waiting:
                continue
            waiting.discard(number)  # the newest PR of a Ticket decides
            if pull.get("merged_at"):
                continue  # merged: `Closes #n` closes the Ticket
            if not self._is_in_review(repo, number):
                continue  # the list lags a label change; the issue itself is current
            self._unreview(repo, number)
            released.append(number)
        return released

    def _is_in_review(self, repo: str, number: int) -> bool:
        """Whether the issue itself still carries the in-review label right now.

        GitHub's issue lists read from a search index that trails a label change by
        seconds; reading the issue is immediate.
        """
        issue = self._call(
            "GET", repo, f"/issues/{number}", f"read {repo}#{number}"
        ).json()
        return LABEL_IN_REVIEW in _label_names_rest(issue)

    def _unreview(self, repo: str, number: int) -> None:
        self._call(
            "DELETE",
            repo,
            f"/issues/{number}/labels/{quote(LABEL_IN_REVIEW, safe='')}",
            f"unlabel {repo}#{number}",
            ok_statuses=(404,),
        )
        self._call(
            "POST",
            repo,
            f"/issues/{number}/comments",
            f"comment on {repo}#{number}",
            json={
                "body": f"{COMMENT_MARK}\n{END_MARK}\nIts PR was closed without "
                "merging, so this Ticket is back in line."
            },
        )

    def attempt_branch(self, number: int, run_id: str) -> str:
        """`depot/<n>-<run_id>`."""
        return f"depot/{number}-{run_id}"

    def _end_attempt(
        self, repo: str, number: int, label: str | None, comment: str
    ) -> None:
        self._call(
            "DELETE",
            repo,
            f"/issues/{number}/labels/{quote(RUNNING_LABEL, safe='')}",
            f"unlabel {repo}#{number}",
            ok_statuses=(404,),
        )
        if label is not None:
            self._call(
                "POST",
                repo,
                f"/issues/{number}/labels",
                f"label {repo}#{number}",
                json={"labels": [label]},
            )
        self._call(
            "POST",
            repo,
            f"/issues/{number}/comments",
            f"comment on {repo}#{number}",
            json={"body": f"{COMMENT_MARK}\n{END_MARK}\n{comment}"},
        )

    def open_pr(
        self, repo: str, number: int, branch: str, title: str, body: str
    ) -> PullRequest:
        """Open the PR against the default branch, unclassified: no Tier label."""
        base = self._call("GET", repo, "", f"read {repo}").json()["default_branch"]
        data = self._call(
            "POST",
            repo,
            "/pulls",
            f"open a pull request on {repo}",
            json={"title": title, "head": branch, "base": base, "body": body},
        ).json()
        pr = _pull_request(repo, data)
        self._end_attempt(repo, number, LABEL_IN_REVIEW, f"PR opened: {pr.url}")
        return pr

    def escalate_ticket(self, repo: str, number: int, reason: str) -> None:
        """Swap running for needs-jeff and say why, mentioning the owner."""
        self._end_attempt(
            repo,
            number,
            LABEL_NEEDS_JEFF,
            f"@{repo.partition('/')[0]} needs you:\n\n{reason}",
        )

    # --- The watch daemon (ticket #34) ---------------------------------------------

    def running_tickets(self, repo: str) -> list[RunningTicket]:
        """Open issues labelled running, each with its oldest live claim comment."""
        found: list[RunningTicket] = []
        for issue in paged(
            self._call,
            repo,
            f"/issues?state=open&labels={quote(RUNNING_LABEL, safe='')}",
            f"list the running Tickets on {repo}",
        ):
            if "pull_request" in issue:
                continue
            won = self._winning_claim(repo, int(issue["number"]))
            if won is not None:
                found.append(
                    RunningTicket(
                        repo=repo,
                        number=int(issue["number"]),
                        claim=won[0],
                        since=won[1],
                    )
                )
        return found

    def _winning_claim(
        self, repo: str, number: int
    ) -> tuple[Claim, datetime | None] | None:
        """The oldest live claim and when its comment was made."""
        for comment in self._live_claims(repo, number)[:1]:
            matched = CLAIM_JSON.search(comment["body"])
            if matched is None:
                return None
            try:
                claim = Claim.model_validate_json(matched.group(1))
            except ValueError:
                return None
            made = comment.get("created_at")
            return claim, datetime.fromisoformat(made) if made else None
        return None

    def move_to_review(self, repo: str, number: int) -> None:
        """Swap running for in-review and say the PR was already open."""
        self._end_attempt(
            repo,
            number,
            LABEL_IN_REVIEW,
            "Depot restarted while this Ticket was running; its PR is already open, "
            "so it is in review.",
        )

    # --- Run failure handling (ticket #28) -----------------------------------------

    def release_ticket(self, repo: str, number: int, reason: str) -> None:
        """Drop the running label and say why; no needs-jeff, so it is back in line."""
        self._end_attempt(repo, number, None, reason)

    def notify_owner(self, repo: str, number: int, message: str) -> None:
        """Comment on the Ticket, mentioning the repo's owner."""
        self._call(
            "POST",
            repo,
            f"/issues/{number}/comments",
            f"comment on {repo}#{number}",
            json={"body": f"{COMMENT_MARK}\n@{repo.partition('/')[0]} {message}"},
        )

    # --- depot status (ticket #39) --------------------------------------------------

    def escalations(self, repo: str) -> list[Escalation]:
        """Open issues and PRs labelled needs-jeff."""
        found: list[Escalation] = []
        for issue in paged(
            self._call,
            repo,
            f"/issues?state=open&labels={quote(LABEL_NEEDS_JEFF, safe='')}",
            f"list the Escalations on {repo}",
        ):
            is_pr = "pull_request" in issue
            found.append(
                Escalation(
                    repo=repo,
                    number=int(issue["number"]),
                    kind=(
                        EscalationKind.PULL_REQUEST if is_pr else EscalationKind.TICKET
                    ),
                    title=str(issue["title"]),
                    url=str(issue["html_url"]),
                    action=(
                        "review the PR, then merge or close it"
                        if is_pr
                        else f"remove the `{LABEL_NEEDS_JEFF}` label to put "
                        "it back in line"
                    ),
                )
            )
        return found

    # --- Bar (ticket #29) -----------------------------------------------------------

    def read_diff(self, pr: PullRequestRef) -> PullRequestDiff:
        """Read the PR's raw git diff, which alone states modes, symlinks, submodules.

        GitHub refuses a diff over 20000 lines or 300 files; that is a ForgeError, so
        the PR stays unclassified and unmergeable.
        """
        token = self.write_token(pr.repo).value
        for _ in range(DIFF_READS):
            head = self._pull(pr, token)["head"]["sha"]
            response = self._request(
                "GET",
                f"/repos/{pr.repo}/pulls/{pr.number}",
                token,
                accept="application/vnd.github.diff",
            )
            _ok(response, f"read the diff of {pr.repo}#{pr.number}")
            # The diff is of whatever head GitHub had when it answered: the pair is only
            # trusted when the head is still the one read before it.
            if self._pull(pr, token)["head"]["sha"] == head:
                return PullRequestDiff(
                    head_sha=head, files=parse_git_diff(response.text)
                )
        raise HeadMovedError(
            f"{pr.repo}#{pr.number} kept moving while its diff was read"
        )

    def read_claim(self, repo: str, number: int) -> Claim | None:
        """The newest claim comment's JSON, whether or not its attempt has ended."""
        for comment in reversed(self._comments(repo, number)):
            if CLAIM_MARK in comment["body"]:
                match = re.search(r"```json\n(.*?)\n```", comment["body"], re.DOTALL)
                if match is not None:
                    return Claim.model_validate_json(match.group(1))
        return None

    # --- Assessor (ticket #30) ---

    def read_ticket_context(self, repo: str, number: int) -> TicketContext:
        """The issue, its newest `## Agent Brief` comment and its parent issue."""
        issue = self._call(
            "GET", repo, f"/issues/{number}", f"read {repo}#{number}"
        ).json()
        briefs = [
            c["body"]
            for c in self._comments(repo, number)
            if COMMENT_MARK not in c["body"]
            and c["body"].lstrip().startswith(BRIEF_HEADING)
        ]
        parent = self._call(
            "GET",
            repo,
            f"/issues/{number}/parent",
            f"read the parent of {repo}#{number}",
            ok_statuses=(404,),
        )
        found = parent.json() if parent.status_code == HTTP_OK else None
        return TicketContext(
            title=issue["title"],
            body=issue.get("body") or "",
            brief=briefs[-1] if briefs else None,
            parent_title=found["title"] if found else None,
            parent_body=(found.get("body") or "") if found else None,
        )

    def unclassified_prs(self, repo: str) -> list[PullRequest]:
        """Open `depot/*` PRs that carry none of the Tier labels, oldest first."""
        tiers = set(TIER_LABELS.values())
        return [
            _pull_request(repo, data)
            for data in paged(
                self._call, repo, "/pulls?state=open", f"list pull requests on {repo}"
            )
            if ticket_of_branch(data["head"]["ref"]) is not None
            and not {label["name"] for label in data["labels"]} & tiers
        ]

    def read_tier(self, pr: PullRequestRef) -> Tier | None:
        """The PR's Tier label, or None when it has none."""
        labels = {
            label["name"]
            for label in self._call(
                "GET",
                pr.repo,
                f"/issues/{pr.number}/labels",
                f"read {pr.repo}#{pr.number}",
            ).json()
        }
        found = [t for t, name in TIER_LABELS.items() if name in labels]
        return max(found, key=lambda t: t.rank, default=None)

    def set_tier(
        self,
        pr: PullRequestRef,
        tier: Tier,
        why: str,
        *,
        escalation: bool = False,
        held: bool = False,
    ) -> None:
        """Make `tier` the PR's only Tier label, then write or edit its why-comment.

        A T2 says "Waiting for Jeff's review"; one stamped as an `escalation` instead
        @-mentions the owner, since something broke. A T0/T1 `held` by observe mode
        keeps its Tier label but is stamped like a review-only T2.
        """
        waits = tier is Tier.T2 or held
        wanted = {TIER_LABELS[tier]}
        every = {*TIER_LABELS.values(), LABEL_NEEDS_JEFF}
        if waits:
            wanted.add(LABEL_NEEDS_JEFF)
            every.add(LABEL_MERGING)  # leaves the lane; T0/T1 keep a head's mark
        # Add before removing: a crash in between must never leave a classified PR
        # with no Tier label, which would read as unclassified and could be lowered.
        self._call(
            "POST",
            pr.repo,
            f"/issues/{pr.number}/labels",
            f"label {pr.repo}#{pr.number}",
            json={"labels": sorted(wanted)},
        )
        for label in sorted(every - wanted):
            self._call(
                "DELETE",
                pr.repo,
                f"/issues/{pr.number}/labels/{quote(label, safe='')}",
                f"unlabel {pr.repo}#{pr.number}",
                ok_statuses=(404,),
            )
        first = _t2_line(pr.repo, escalation and tier is Tier.T2) if waits else ""
        body = f"{COMMENT_MARK}\n{WHY_MARK}\n{first}{why}"
        existing = next(
            (c for c in self._comments(pr.repo, pr.number) if WHY_MARK in c["body"]),
            None,
        )
        # The decision marker names what the Bar decided, not the current Tier, so a
        # later re-stamp (lane, Resolver) keeps it.
        kept = DECISION.search(existing["body"]) if existing else None
        if kept is not None:
            body = f"{body}\n{kept.group(0)}"
        if existing is None:
            self._call(
                "POST",
                pr.repo,
                f"/issues/{pr.number}/comments",
                f"comment on {pr.repo}#{pr.number}",
                json={"body": body},
            )
        else:
            self._call(
                "PATCH",
                pr.repo,
                f"/issues/comments/{existing['id']}",
                f"edit the why-comment on {pr.repo}#{pr.number}",
                json={"body": body},
            )

    # --- Merge lane (ticket #35) ---------------------------------------------------

    def _why_comment(self, pr: PullRequestRef) -> dict[str, Any] | None:
        return next(
            (c for c in self._comments(pr.repo, pr.number) if WHY_MARK in c["body"]),
            None,
        )

    def lane_queue(self, repo: str) -> list[LanePR]:
        """Open `depot/*` PRs labelled t0 or t1 whose Ticket is in review, FIFO.

        A T0/T1 also labelled `depot:needs-jeff` is held by observe mode: not queued.
        """
        tiers = {TIER_LABELS[Tier.T0], TIER_LABELS[Tier.T1]}
        queue: list[LanePR] = []
        for data in paged(
            self._call, repo, "/pulls?state=open", f"list pull requests on {repo}"
        ):
            labels = {label["name"] for label in data["labels"]}
            number = ticket_of_branch(data["head"]["ref"])
            if not labels & tiers or LABEL_NEEDS_JEFF in labels or number is None:
                continue
            ref = PullRequestRef(repo=repo, number=int(data["number"]))
            why = self._why_comment(ref)
            if why is None or (
                self.get_ticket(repo, number).state is not TicketState.IN_REVIEW
            ):
                continue
            queue.append(
                LanePR(
                    ref=ref,
                    ticket=number,
                    queued_at=datetime.fromisoformat(why["created_at"]),
                    merging=LABEL_MERGING in labels,
                )
            )
        return sorted(queue, key=lambda e: (e.queued_at, e.ref.number))

    def mark_merging(self, pr: PullRequestRef) -> None:
        """Label `pr` `depot:merging`."""
        self._call(
            "POST",
            pr.repo,
            f"/issues/{pr.number}/labels",
            f"label {pr.repo}#{pr.number}",
            json={"labels": [LABEL_MERGING]},
        )

    def read_classification(self, pr: PullRequestRef) -> Classification | None:
        """The Tier from the PR's label, the head and diff hash from the why-comment."""
        labels = {
            label["name"]
            for label in self._call(
                "GET",
                pr.repo,
                f"/issues/{pr.number}/labels",
                f"read {pr.repo}#{pr.number}",
            ).json()
        }
        tier = next((t for t, name in TIER_LABELS.items() if name in labels), None)
        why = self._why_comment(pr)
        found = CLASSIFIED.search(why["body"]) if why else None
        if tier is None or found is None:
            return None
        return Classification(
            tier=tier, head_sha=found.group(1), diff_digest=found.group(2)
        )

    def record_classification(
        self, pr: PullRequestRef, head_sha: str, diff_digest: str
    ) -> None:
        """Write the head and diff hash into the why-comment, replacing an old pair."""
        why = self._why_comment(pr)
        if why is None:
            raise ForgeError(f"{pr.repo}#{pr.number} has no why-comment to stamp")
        mark = f"<!-- depot:classified sha={head_sha} diff={diff_digest} -->"
        body = CLASSIFIED.sub("", why["body"]).rstrip()
        self._call(
            "PATCH",
            pr.repo,
            f"/issues/comments/{why['id']}",
            f"stamp the why-comment on {pr.repo}#{pr.number}",
            json={"body": f"{body}\n{mark}"},
        )

    # --- depot export (ticket #48): the encoding is in `github_export` ------------

    def record_decision(self, pr: PullRequestRef, record: DecisionRecord) -> None:
        """Write the decision marker into the why-comment, replacing an old one."""
        why = self._why_comment(pr)
        if why is None:
            raise ForgeError(f"{pr.repo}#{pr.number} has no why-comment to stamp")
        body = DECISION.sub("", why["body"]).rstrip()
        self._call(
            "PATCH",
            pr.repo,
            f"/issues/comments/{why['id']}",
            f"stamp the why-comment on {pr.repo}#{pr.number}",
            json={"body": f"{body}\n{encode_decision(record)}"},
        )

    def read_decision(self, pr: PullRequestRef) -> DecisionRecord | None:
        """The decision marker in the PR's why-comment, if it has a valid one."""
        why = self._why_comment(pr)
        return decode_decision(why["body"]) if why else None

    def pull_history(
        self, repo: str, since: datetime, limit: int | None = None
    ) -> list[PullHistory]:
        """Depot PRs of `repo` updated since `since`, with how each was classified."""
        return self._export.pull_history(repo, since, limit)

    def pause_events(self, repo: str, since: datetime) -> list[PauseEvent]:
        """Pause issues of `repo` updated since `since`."""
        return self._pause.pause_events(repo, since)

    # --- Gate soundness (ticket #25) ---------------------------------------------

    def _pull(self, pr: PullRequestRef, token: str) -> dict[str, Any]:
        response = self._request("GET", f"/repos/{pr.repo}/pulls/{pr.number}", token)
        _ok(response, f"read {pr.repo}#{pr.number}")
        pull: dict[str, Any] = response.json()
        return pull

    def _required_checks(
        self, pr: PullRequestRef, base: str, token: str
    ) -> list[dict[str, Any]]:
        response = self._request(
            "GET", f"/repos/{pr.repo}/rules/branches/{base}", token
        )
        _ok(response, f"read the rules on {pr.repo}@{base}")
        return [
            check
            for rule in response.json()
            if rule["type"] == "required_status_checks"
            for check in rule.get("parameters", {}).get("required_status_checks", [])
        ]

    def gate_status(self, pr: PullRequestRef, sha: str) -> GateStatus:
        """Judge `pr` at `sha` from the pull, the required checks and their runs."""
        token = self.write_token(pr.repo).value
        pull = self._pull(pr, token)
        if pull["merged"]:
            return GateStatus.MERGED
        if pull["head"]["sha"] != sha:
            return GateStatus.HEAD_MOVED
        # `dirty` is a conflict with the base. Calling it BEHIND sends the lane to
        # update-branch, which raises the conflict the Resolver handles; as PASSING,
        # the merge would fail on every poll.
        if pull["mergeable_state"] in ("behind", "dirty"):
            return GateStatus.BEHIND
        if pull["mergeable_state"] == "unknown":
            # GitHub works out mergeability after a base change, for seconds; PASSING
            # now could hide a conflict, so the lane asks again.
            return GateStatus.PENDING
        required = self._required_checks(pr, pull["base"]["ref"], token)
        if not required:
            raise ForgeError(f"{pr.repo} has no required checks: the Gate is open")
        response = self._request(
            "GET",
            f"/repos/{pr.repo}/commits/{sha}/check-runs?filter=latest&per_page={PAGE}",
            token,
        )
        _ok(response, f"read the check runs of {sha} on {pr.repo}")
        runs: list[dict[str, Any]] = response.json()["check_runs"]
        results = [_check_result(check, runs) for check in required]
        if False in results:
            return GateStatus.FAILING
        return GateStatus.PENDING if None in results else GateStatus.PASSING

    def update_branch(self, pr: PullRequestRef) -> str:
        """Ask GitHub to merge the base in, then wait for the new head to appear."""
        token = self.write_token(pr.repo).value
        old = self._pull(pr, token)["head"]["sha"]
        response = self._request(
            "PUT",
            f"/repos/{pr.repo}/pulls/{pr.number}/update-branch",
            token,
            json={"expected_head_sha": old},
        )
        if response.status_code == httpx.codes.UNPROCESSABLE_ENTITY:
            message = response.json().get("message", "")
            if "conflict" in message.lower():
                raise BranchConflictError(f"{pr.repo}#{pr.number}: {message}")
            raise HeadMovedError(f"{pr.repo}#{pr.number}: {message}")
        _ok(response, f"update the branch of {pr.repo}#{pr.number}")
        for _ in range(UPDATE_POLLS):
            head: str = self._pull(pr, token)["head"]["sha"]
            if head != old:
                return head
            self._sleep(UPDATE_POLL_SECONDS)
        raise ForgeError(f"{pr.repo}#{pr.number} head did not change after the update")

    def merge(self, pr: PullRequestRef, sha: str) -> None:
        """Squash-merge `pr` now, pinned to `sha`: GitHub refuses any other head."""
        token = self.write_token(pr.repo).value
        response = self._request(
            "PUT",
            f"/repos/{pr.repo}/pulls/{pr.number}/merge",
            token,
            json={"sha": sha, "merge_method": "squash"},
        )
        if response.status_code == httpx.codes.CONFLICT:
            raise HeadMovedError(f"{pr.repo}#{pr.number} head moved from {sha}")
        if response.status_code == httpx.codes.METHOD_NOT_ALLOWED:
            message = response.json().get("message", "")
            raise NotMergeableError(
                f"{pr.repo}#{pr.number} is not mergeable: {message}"
            )
        _ok(response, f"merge {pr.repo}#{pr.number}")

    # --- Revert counter (ticket #37): the encoding is in `github_reverts` ---------

    def find_reverts(self, repo: str, since: datetime) -> list[DetectedRevert]:
        """Depot PRs reverted by a git revert or a Revert-button PR since `since`."""
        return self._reverts.find_reverts(repo, since)

    def mark_reverted(self, pr: PullRequestRef, revert_url: str) -> None:
        """Label `pr` reverted and comment once, mentioning the owner."""
        self._reverts.mark_reverted(pr, revert_url)

    def revert_counts(self, repo: str, since: datetime) -> RepoCounts:
        """Per-Tier counts of Depot PRs merged since `since`."""
        return self._reverts.revert_counts(repo, since)

    # --- Resolver (ticket #36): the encoding is in `github_resolver` -------------

    def resolve_count(self, pr: PullRequestRef) -> int:
        """Resolver runs recorded on `pr`, counted from its resolver comments."""
        return self._resolver.resolve_count(pr)

    def record_resolve(self, pr: PullRequestRef, run_id: str) -> None:
        """Write one resolver comment for `run_id`."""
        self._resolver.record_resolve(pr, run_id)

    def mark_resolved(self, pr: PullRequestRef) -> None:
        """Label `pr` `depot:resolved`."""
        self._resolver.mark_resolved(pr)

    def conflicting_siblings(self, pr: PullRequestRef) -> list[Sibling]:
        """PRs merged into `pr`'s base since it was opened, newest first."""
        return self._resolver.conflicting_siblings(pr)

    # --- Pause tripwire (ticket #38): the encoding is in `github_pause` ------------

    def pause_issue(self, repo: str) -> str | None:
        """The open Pause issue of `repo`, if any."""
        return self._pause.pause_issue(repo)

    def unrecorded_strikes(self, repo: str, since: datetime) -> list[PullRequestRef]:
        """Struck T0/T1 Depot PRs that no Pause issue names yet."""
        return self._pause.unrecorded_strikes(repo, since)

    def record_strike(self, repo: str, pr: PullRequestRef, why: str) -> str:
        """Open the Pause issue or comment on the open one."""
        return self._pause.record_strike(repo, pr, why)


_MODE = re.compile(r"^(?:old mode|new mode|new file mode|deleted file mode) (\d+)$")
_INDEX_MODE = re.compile(r"^index \S+\.\.\S+ (\d+)$")
SYMLINK_MODE, SUBMODULE_MODE = "120000", "160000"


def _unquote(path: str) -> str:
    return path[1:-1] if path.startswith('"') and path.endswith('"') else path


def _header_path(header: str) -> str:
    """The path in `a/P b/P`, which is only unambiguous when both sides match."""
    rest = _unquote(header.removeprefix("diff --git "))
    return rest[2 : 2 + (len(rest) - 4) // 2]


def _file_change(block: list[str]) -> FileChange:
    path, previous = _header_path(block[0]), None
    modes: set[str] = set()
    mode_lines: list[str] = []
    binary = False
    hunks: list[str] = []
    in_hunk = False
    for line in block[1:]:
        if in_hunk:
            hunks.append(line)
        elif line.startswith("@@"):
            in_hunk = True
            hunks.append(line)
        elif line.startswith("rename from "):
            previous = _unquote(line.removeprefix("rename from "))
        elif line.startswith("rename to "):
            path = _unquote(line.removeprefix("rename to "))
        elif line.startswith(("Binary files ", "GIT binary patch")):
            binary = True
        elif matched := _MODE.match(line):
            modes.add(matched.group(1))
            if line.startswith(("old mode", "new mode")):
                mode_lines.append(line)
        elif matched := _INDEX_MODE.match(line):
            modes.add(matched.group(1))
    return FileChange(
        path=path,
        previous_path=previous,
        additions=sum(1 for h in hunks if h.startswith("+")),
        deletions=sum(1 for h in hunks if h.startswith("-")),
        patch="\n".join(hunks),
        binary=binary,
        symlink=SYMLINK_MODE in modes,
        submodule=SUBMODULE_MODE in modes,
        mode_changed=bool(mode_lines),
    )


def parse_git_diff(text: str) -> tuple[FileChange, ...]:
    """Split a raw `git diff` into one FileChange per file."""
    blocks: list[list[str]] = []
    for line in text.splitlines():
        if line.startswith("diff --git "):
            blocks.append([line])
        elif blocks:
            blocks[-1].append(line)
    return tuple(_file_change(block) for block in blocks)


def _claim_comment(claim: Claim) -> str:
    details = json.dumps(claim.model_dump(mode="json"), indent=2)
    return (
        f"{COMMENT_MARK}\n{CLAIM_MARK} run={claim.run_id} -->\n"
        f"Claimed by `{claim.host}`, run `{claim.run_id}`, image "
        f"`{claim.image_tag}`.\n\n```json\n{details}\n```"
    )


def _pull_request(repo: str, data: dict[str, Any]) -> PullRequest:
    return PullRequest(
        repo=repo,
        number=int(data["number"]),
        url=str(data["html_url"]),
        branch=str(data["head"]["ref"]),
    )


def _check_result(check: dict[str, Any], runs: list[dict[str, Any]]) -> bool | None:
    """True if the required check passed, False if it did not, None if unfinished.

    A run counts only if it carries the check's name and, when the rule pins a source
    app, comes from that app. Only `success` passes: GitHub also accepts `skipped` and
    `neutral`, which the Gate does not.
    """
    pinned = check.get("integration_id")
    mine = [
        run
        for run in runs
        if run["name"] == check["context"]
        and (pinned is None or run["app"]["id"] == pinned)
    ]
    if not mine or any(run["status"] != "completed" for run in mine):
        return None
    return all(run["conclusion"] == SUCCESS for run in mine)


def _ok(response: httpx.Response, action: str) -> None:
    if response.is_success:
        return
    raise ForgeError(
        f"GitHub refused to {action}: {response.status_code} {response.text[:200]}"
    )
