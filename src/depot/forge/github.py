"""`GitHubForge`: the only real Forge, an App-authenticated REST client.

It owns every GitHub encoding. The sandbox token is cut to `issues: read` and
`contents: read` on one repo; the host's write token is cached only while more than
ten minutes remain on it.
"""

import time
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

import httpx
import jwt

from depot.config import Credentials
from depot.forge.base import (
    TOKEN_MIN_REMAINING_SECONDS,
    AppNotInstalledError,
    BranchConflictError,
    ForgeError,
    GateReport,
    GateStatus,
    HeadMovedError,
    PullRequestRef,
    Scope,
    Ticket,
    Token,
)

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

ARM_MUTATION = """
mutation($id: ID!, $sha: GitObjectID!) {
  enablePullRequestAutoMerge(input: {
    pullRequestId: $id, mergeMethod: SQUASH, expectedHeadOid: $sha
  }) { pullRequest { number } }
}
"""

# Depot's own label encoding; none of it leaves this module.
READY_LABEL = "ready-for-agent"
STATE_LABEL_PREFIX = "depot:"
RUNNING_LABEL = "depot:running"
PROBLEM_STATEMENT = "## Problem Statement"
# One page per repo: 100 open ready Tickets, and 50 blockers or dependants of each.
PAGE = 100
RELATED_PAGE = 50

TICKETS_QUERY = """
query($owner: String!, $name: String!, $ready: [String!], $page: Int!, $related: Int!) {
  repository(owner: $owner, name: $name) {
    issues(first: $page, states: OPEN, labels: $ready) {
      nodes {
        number title body createdAt
        labels(first: 50) { nodes { name } }
        subIssues(first: 1) { totalCount }
        blockedBy(first: $related) { nodes { number state stateReason } }
        blocking(first: $related) { nodes { number state labels(first: 50) { nodes { name } } } }
        parent {
          number
          subIssues(first: $page) {
            nodes { number state stateReason labels(first: 50) { nodes { name } } }
          }
        }
      }
    }
  }
}
"""
RUNNING_QUERY = """
query($owner: String!, $name: String!, $running: [String!]) {
  repository(owner: $owner, name: $name) {
    issues(states: OPEN, labels: $running) { totalCount }
  }
}
"""


def _label_names(node: dict[str, Any]) -> list[str]:
    return [label["name"] for label in node["labels"]["nodes"]]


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
            {"ready": [READY_LABEL], "page": PAGE, "related": RELATED_PAGE},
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
        if pull["mergeable_state"] == "behind":
            return GateStatus.BEHIND
        required = self._required_checks(pr, pull["base"]["ref"], token)
        if not required:
            raise ForgeError(f"{pr.repo} has no required checks: the Gate is open")
        response = self._request(
            "GET",
            f"/repos/{pr.repo}/commits/{sha}/check-runs?filter=latest&per_page=100",
            token,
        )
        _ok(response, f"read the check runs of {sha} on {pr.repo}")
        runs: list[dict[str, Any]] = response.json()["check_runs"]
        results = [_check_result(check, runs) for check in required]
        if False in results:
            return GateStatus.FAILING
        if None in results:
            return GateStatus.PENDING
        return GateStatus.PASSING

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

    def arm_merge(self, pr: PullRequestRef, sha: str) -> None:
        """Arm auto-merge with `expectedHeadOid`; merge `sha` directly if already clean."""
        token = self.write_token(pr.repo).value
        pull = self._pull(pr, token)
        if pull["head"]["sha"] != sha:
            raise HeadMovedError(f"{pr.repo}#{pr.number} head is not {sha}")
        response = self._request(
            "POST",
            "/graphql",
            token,
            json={
                "query": ARM_MUTATION,
                "variables": {"id": pull["node_id"], "sha": sha},
            },
        )
        _ok(response, f"arm auto-merge on {pr.repo}#{pr.number}")
        errors = response.json().get("errors")
        if not errors:
            return
        message = "; ".join(e["message"] for e in errors)
        if "clean status" in message.lower():
            # Nothing blocks the PR, so there is nothing to wait for: merge now, still
            # pinned to `sha` (409 means the head moved).
            self._merge_now(pr, sha, token)
            return
        if self._pull(pr, token)["head"]["sha"] != sha:
            raise HeadMovedError(f"{pr.repo}#{pr.number} head moved from {sha}")
        raise ForgeError(f"GitHub refused to arm {pr.repo}#{pr.number}: {message}")

    def _merge_now(self, pr: PullRequestRef, sha: str, token: str) -> None:
        response = self._request(
            "PUT",
            f"/repos/{pr.repo}/pulls/{pr.number}/merge",
            token,
            json={"sha": sha, "merge_method": "squash"},
        )
        if response.status_code == httpx.codes.CONFLICT:
            raise HeadMovedError(f"{pr.repo}#{pr.number} head moved from {sha}")
        _ok(response, f"merge {pr.repo}#{pr.number}")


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
