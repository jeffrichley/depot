"""`GitHubForge`: the only real Forge, an App-authenticated REST client.

It owns every GitHub encoding. The sandbox token is cut to `issues: read` and
`contents: read` on one repo; the host's write token is cached only while more than
ten minutes remain on it.
"""

import hashlib
import json
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import quote

import httpx
import jwt

from depot.config import Credentials
from depot.forge.base import (
    TOKEN_MIN_REMAINING_SECONDS,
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

API_URL = "https://api.github.com"
API_VERSION = "2022-11-28"
SANDBOX_PERMISSIONS = {"issues": "read", "contents": "read"}
# Clock skew allowance on the App JWT's `iat`, and its lifetime (GitHub's cap is 10 min).
JWT_BACKDATE_SECONDS = 60
JWT_LIFETIME_SECONDS = 540

# Dispatch encoding (ticket #27). Every Depot comment starts with COMMENT_MARK so it can
# be told from a person's; a claim comment also carries CLAIM_MARK and its run id, and a
# comment that ends an attempt carries END_MARK, so an old claim never blocks a retry.
COMMENT_MARK = "<!-- depot -->"
CLAIM_MARK = "<!-- depot:claim"
END_MARK = "<!-- depot:end -->"
LABEL_RUNNING = "depot:running"
LABEL_IN_REVIEW = "depot:in-review"
LABEL_NEEDS_JEFF = "depot:needs-jeff"
LABEL_T2 = "depot:t2"
PAGE = 100


class GitHubForge:
    """Forge over the GitHub REST API, authenticated as Depot's App."""

    def __init__(
        self,
        credentials: Credentials,
        clock: Callable[[], datetime],
        client: httpx.Client | None = None,
    ) -> None:
        """Wire the App identity, the injected clock and (for tests) a client."""
        self._credentials = credentials
        self._clock = clock
        self._client = client or httpx.Client(base_url=API_URL, timeout=30)
        self._write_tokens: dict[str, Token] = {}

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
        if response.status_code not in ok_statuses:
            _ok(response, action)
        return response

    def _comments(self, repo: str, number: int) -> list[dict[str, Any]]:
        comments: list[dict[str, Any]] = []
        page = 1
        while True:
            batch: list[dict[str, Any]] = self._call(
                "GET",
                repo,
                f"/issues/{number}/comments?per_page={PAGE}&page={page}",
                f"read the comments on {repo}#{number}",
            ).json()
            comments.extend(batch)
            if len(batch) < PAGE:
                return comments
            page += 1

    @staticmethod
    def _state(labels: list[str]) -> TicketState:
        if LABEL_NEEDS_JEFF in labels:
            return TicketState.NEEDS_JEFF
        if LABEL_IN_REVIEW in labels:
            return TicketState.IN_REVIEW
        if LABEL_RUNNING in labels:
            return TicketState.RUNNING
        return TicketState.UNCLAIMED

    def get_ticket(self, repo: str, number: int) -> Ticket:
        """Read the issue, its Depot state from labels, and its last human comment."""
        issue = self._call(
            "GET", repo, f"/issues/{number}", f"read {repo}#{number}"
        ).json()
        body = issue.get("body") or ""
        human = [
            c for c in self._comments(repo, number) if COMMENT_MARK not in c["body"]
        ]
        return Ticket(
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
            json={"labels": [LABEL_RUNNING]},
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

    def count_running(self, repos: tuple[str, ...]) -> int:
        """Sum the open issues labelled running, by search, across `repos`."""
        total = 0
        for repo in repos:
            query = quote(f'repo:{repo} is:issue is:open label:"{LABEL_RUNNING}"')
            response = self._request(
                "GET",
                f"/search/issues?q={query}&per_page=1",
                self.write_token(repo).value,
            )
            _ok(response, f"count running Tickets on {repo}")
            total += int(response.json()["total_count"])
        return total

    def find_open_pr(self, repo: str, number: int) -> PullRequest | None:
        """The open PR whose head branch is `depot/<n>-*`."""
        prefix = f"depot/{number}-"
        page = 1
        while True:
            batch: list[dict[str, Any]] = self._call(
                "GET",
                repo,
                f"/pulls?state=open&per_page={PAGE}&page={page}",
                f"list pull requests on {repo}",
            ).json()
            for pr in batch:
                if pr["head"]["ref"].startswith(prefix):
                    return _pull_request(repo, pr)
            if len(batch) < PAGE:
                return None
            page += 1

    def attempt_branch(self, number: int, run_id: str) -> str:
        """`depot/<n>-<run_id>`."""
        return f"depot/{number}-{run_id}"

    def _end_attempt(self, repo: str, number: int, label: str, comment: str) -> None:
        self._call(
            "DELETE",
            repo,
            f"/issues/{number}/labels/{quote(LABEL_RUNNING, safe='')}",
            f"unlabel {repo}#{number}",
            ok_statuses=(404,),
        )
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
        """Open the PR against the default branch; label it T2 and needs-jeff."""
        base = self._call("GET", repo, "", f"read {repo}").json()["default_branch"]
        data = self._call(
            "POST",
            repo,
            "/pulls",
            f"open a pull request on {repo}",
            json={"title": title, "head": branch, "base": base, "body": body},
        ).json()
        pr = _pull_request(repo, data)
        self._call(
            "POST",
            repo,
            f"/issues/{pr.number}/labels",
            f"label {repo}#{pr.number}",
            json={"labels": [LABEL_T2, LABEL_NEEDS_JEFF]},
        )
        self._call(
            "POST",
            repo,
            f"/issues/{pr.number}/comments",
            f"comment on {repo}#{pr.number}",
            json={
                "body": f"{COMMENT_MARK}\nThe Bar has not landed yet, so this PR "
                f"fails closed: T2, for @{repo.partition('/')[0]} to review."
            },
        )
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


def _ok(response: httpx.Response, action: str) -> None:
    if response.is_success:
        return
    raise ForgeError(
        f"GitHub refused to {action}: {response.status_code} {response.text[:200]}"
    )
