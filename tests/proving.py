"""Drivers that stage pull requests for the Gate soundness cases.

`FakeDriver` plays them on `FakeForge`. `GitHubDriver` plays them on the proving
ground for real, with the App's write token (the same token an agent would hold).

What `jeffrichley/depot-proving-ground` must carry for the live driver (ticket #23):

- `lib.txt` on the default branch, and a workflow that runs one aggregate job named
  `CHECK_CONTEXT` on every pull request, always (`if: always()` over its `needs`).
  The job fails when the branch has a file named `FAIL`, or has `uses_lib` while
  `lib.txt` is gone (a stale-base break), and passes otherwise.
- A ruleset on the default branch: that one check required with its source app
  pinned to GitHub Actions, strict on, empty bypass list, enforcement Active, named
  `RULESET_NAME`.
- Allow auto-merge on. The App installed with the permissions the ruleset cases
  confirm; it must not hold Administration.
- For the cases that change the ruleset (no required check, skipped job, renamed
  check) an admin token in `DEPOT_CONTRACT_ADMIN_TOKEN`, used only to set up and
  restore the ruleset, never to merge.
- `just contract` also points three cases at other repos, each overridable from the
  environment: `DEPOT_CONTRACT_UNINSTALLED_REPO` (default `jeffrichley/handbook`, the
  App not installed), `DEPOT_CONTRACT_NO_TOML_REPO` and `DEPOT_CONTRACT_BAD_GATE_REPO`
  (both default `jeffrichley/depot-proving-ground-bare`: no `depot.toml`, and an
  unsound Gate).
"""

import base64
import os
import time
import uuid
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from enum import StrEnum
from typing import Any, Protocol

import httpx

from depot.forge.base import Forge, GateStatus, NotMergeableError, PullRequestRef
from depot.forge.fake import FakeForge
from depot.forge.github import GitHubForge

CHECK_CONTEXT = os.environ.get("DEPOT_CONTRACT_CHECK", "check")
RULESET_NAME = os.environ.get("DEPOT_CONTRACT_RULESET", "depot-gate")
WORKFLOW_PATH = ".github/workflows/ci.yml"
# GitHub needs a moment to settle a PR's mergeability after the last check finishes.
GRACE_SECONDS = 45
CI_TIMEOUT_SECONDS = 600
POLL_SECONDS = 5
HEAD_FOLLOWS_SECONDS = 30


class Outcome(StrEnum):
    """What the required check will say about a pull request's head."""

    PASS = "pass"
    FAIL = "fail"


class Driver(Protocol):
    """Stages pull requests and lets time pass; the cases speak only to this."""

    forge: Forge
    repo: str

    def open_pr(self, outcome: Outcome, *, uses_lib: bool = False) -> PullRequestRef:
        """Open a pull request whose required check will end as `outcome`."""
        ...

    def head(self, pr: PullRequestRef) -> str:
        """The pull request's current head SHA."""
        ...

    def push(self, pr: PullRequestRef, outcome: Outcome = Outcome.PASS) -> str:
        """Push one more commit; return the new head."""
        ...

    def wait(self, pr: PullRequestRef) -> None:
        """Let the required check finish on the current head."""
        ...

    def land_breaking_change(self, pr: PullRequestRef) -> None:
        """Merge to the base a change that `pr` (with `uses_lib`) cannot survive."""
        ...

    def land_conflicting_change(self, pr: PullRequestRef) -> None:
        """Merge to the base a change to the file `pr` adds, so `pr` now conflicts."""
        ...

    def no_required_check(
        self, admin_token: str | None
    ) -> AbstractContextManager[None]:
        """For the block, the base requires no check at all (restored on exit)."""
        ...

    def cleanup(self) -> None:
        """Undo everything the case left on the repo."""
        ...


class FakeDriver:
    """`Driver` over `FakeForge`: CI finishes when `wait` is called."""

    def __init__(self, forge: FakeForge, repo: str) -> None:
        """Stage pull requests on `repo`, which must have the App installed."""
        self.forge = forge
        self.repo = repo
        self._outcomes: dict[PullRequestRef, Outcome] = {}
        self._opened = 0
        self._pushed = 0

    def open_pr(self, outcome: Outcome, *, uses_lib: bool = False) -> PullRequestRef:
        """Open a fake pull request; `uses_lib` changes nothing in the fake."""
        self._opened += 1
        pr = PullRequestRef(repo=self.repo, number=self._opened)
        self._outcomes[pr] = outcome
        self.forge.add_pr(pr, head=f"sha{self._opened}")
        return pr

    def head(self, pr: PullRequestRef) -> str:
        """The fake pull request's head."""
        return self.forge.head_sha(pr)

    def push(self, pr: PullRequestRef, outcome: Outcome = Outcome.PASS) -> str:
        """Push a fake commit."""
        self._pushed += 1
        self._outcomes[pr] = outcome
        self.forge.push(pr, f"pushed{self._pushed}")
        return self.head(pr)

    def wait(self, pr: PullRequestRef) -> None:
        """Run the required check if it has not run on the current head."""
        head = self.head(pr)
        if self.forge.gate_status(pr, head) is GateStatus.PENDING:
            self.forge.run_ci(pr, self._outcomes[pr] is Outcome.PASS)

    def land_breaking_change(self, pr: PullRequestRef) -> None:
        """The base moves on and `pr`'s next run of the check will fail."""
        self.forge.advance_base(self.repo)
        self._outcomes[pr] = Outcome.FAIL

    def land_conflicting_change(self, pr: PullRequestRef) -> None:
        """The base moves on and `pr` no longer merges into it."""
        self.forge.advance_base(self.repo)
        self.forge.script_conflict(pr)

    @contextmanager
    def no_required_check(self, admin_token: str | None) -> Iterator[None]:
        """The fake repo's Gate is open for the block; no token is needed."""
        self.forge.require_no_check(self.repo, open_gate=True)
        try:
            yield
        finally:
            self.forge.require_no_check(self.repo, open_gate=False)

    def cleanup(self) -> None:
        """Nothing outlives a fake."""


class GitHubDriver:
    """`Driver` over the proving ground, with the App's write token."""

    def __init__(self, forge: GitHubForge, repo: str) -> None:
        """Stage pull requests on the proving-ground `repo`."""
        self.forge = forge
        self.repo = repo
        self._client = httpx.Client(base_url="https://api.github.com", timeout=30)
        self._branches: dict[PullRequestRef, str] = {}

    def api(
        self,
        method: str,
        path: str,
        *,
        token: str | None = None,
        json: dict[str, Any] | None = None,
    ) -> httpx.Response:
        """One REST call as the App (or as `token`)."""
        bearer = token or self.forge.write_token(self.repo).value
        return self._client.request(
            method,
            path,
            json=json,
            headers={
                "Authorization": f"Bearer {bearer}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )

    def _checked(
        self, method: str, path: str, json: dict[str, Any] | None = None
    ) -> Any:
        response = self.api(method, path, json=json)
        assert response.is_success, (
            f"{method} {path}: {response.status_code} {response.text}"
        )
        return response.json() if response.content else None

    @property
    def base(self) -> str:
        """The default branch."""
        return str(self._checked("GET", f"/repos/{self.repo}")["default_branch"])

    def _branch_from_base(self, name: str) -> None:
        sha = self._checked("GET", f"/repos/{self.repo}/git/ref/heads/{self.base}")
        self._checked(
            "POST",
            f"/repos/{self.repo}/git/refs",
            {"ref": f"refs/heads/{name}", "sha": sha["object"]["sha"]},
        )

    def write_file(self, branch: str, path: str, text: str) -> httpx.Response:
        """Create or replace `path` on `branch`; the response is returned unchecked."""
        existing = self.api("GET", f"/repos/{self.repo}/contents/{path}?ref={branch}")
        body: dict[str, Any] = {
            "message": f"contract: write {path}",
            "branch": branch,
            "content": base64.b64encode(text.encode()).decode(),
        }
        if existing.is_success:
            body["sha"] = existing.json()["sha"]
        return self.api("PUT", f"/repos/{self.repo}/contents/{path}", json=body)

    def delete_file(self, branch: str, path: str) -> None:
        """Delete `path` on `branch`."""
        existing = self._checked(
            "GET", f"/repos/{self.repo}/contents/{path}?ref={branch}"
        )
        self._checked(
            "DELETE",
            f"/repos/{self.repo}/contents/{path}",
            {
                "message": f"contract: delete {path}",
                "branch": branch,
                "sha": existing["sha"],
            },
        )

    def branch_of(self, pr: PullRequestRef) -> str:
        """The branch the pull request was opened from."""
        return self._branches[pr]

    def open_branch_pr(self, branch: str, title: str) -> PullRequestRef:
        """Open a pull request from `branch` into the default branch."""
        pull = self._checked(
            "POST",
            f"/repos/{self.repo}/pulls",
            {"title": title, "head": branch, "base": self.base, "body": "contract"},
        )
        pr = PullRequestRef(repo=self.repo, number=pull["number"])
        self._branches[pr] = branch
        return pr

    def open_pr(self, outcome: Outcome, *, uses_lib: bool = False) -> PullRequestRef:
        """Branch, add the marker files for `outcome`, open the pull request."""
        name = f"contract/{uuid.uuid4().hex[:8]}"
        self._branch_from_base(name)
        assert self.write_file(
            name, f"contract/{name.split('/')[1]}.txt", "x"
        ).is_success
        if outcome is Outcome.FAIL:
            assert self.write_file(name, "FAIL", "x").is_success
        if uses_lib:
            assert self.write_file(name, "uses_lib", "x").is_success
        return self.open_branch_pr(name, f"contract {name}")

    def head(self, pr: PullRequestRef) -> str:
        """The pull request's current head."""
        pull = self._checked("GET", f"/repos/{self.repo}/pulls/{pr.number}")
        return str(pull["head"]["sha"])

    def push(self, pr: PullRequestRef, outcome: Outcome = Outcome.PASS) -> str:
        """Commit one more file to the pull request's branch."""
        branch = self.branch_of(pr)
        before = self.head(pr)
        assert self.write_file(
            branch, f"contract/{uuid.uuid4().hex[:8]}.txt", "x"
        ).is_success
        if outcome is Outcome.FAIL:
            assert self.write_file(branch, "FAIL", "x").is_success
        # The pull request follows its branch a moment later: wait for the new head.
        deadline = time.monotonic() + HEAD_FOLLOWS_SECONDS
        while self.head(pr) == before and time.monotonic() < deadline:
            time.sleep(1)
        return self.head(pr)

    def wait(self, pr: PullRequestRef) -> None:
        """Poll until the check on the current head is not pending, then a grace."""
        deadline = time.monotonic() + CI_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            head = self.head(pr)
            if self.forge.gate_status(pr, head) is not GateStatus.PENDING:
                break
            time.sleep(POLL_SECONDS)
        time.sleep(GRACE_SECONDS)

    def land_breaking_change(self, pr: PullRequestRef) -> None:
        """Delete `lib.txt` on the base through a green, merged pull request."""
        name = f"contract/{uuid.uuid4().hex[:8]}"
        self._branch_from_base(name)
        self.delete_file(name, "lib.txt")
        breaker = self.open_branch_pr(name, f"contract break {name}")
        self.wait(breaker)
        self.merge_when_ready(breaker)
        self._wait_merged(breaker)

    def land_conflicting_change(self, pr: PullRequestRef) -> None:
        """Land on the base a different version of the file `pr` adds."""
        path = f"contract/{self.branch_of(pr).split('/')[1]}.txt"
        name = f"contract/{uuid.uuid4().hex[:8]}"
        self._branch_from_base(name)
        assert self.write_file(name, path, "base version").is_success
        rival = self.open_branch_pr(name, f"contract conflict {name}")
        self.wait(rival)
        self.merge_when_ready(rival)
        self._wait_merged(rival)

    def merge_when_ready(self, pr: PullRequestRef) -> None:
        """Merge `pr` at its head, asking again while GitHub says not mergeable yet."""
        deadline = time.monotonic() + CI_TIMEOUT_SECONDS
        while True:
            try:
                self.forge.merge(pr, self.head(pr))
            except NotMergeableError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(POLL_SECONDS)
            else:
                return

    def _wait_merged(self, pr: PullRequestRef) -> None:
        deadline = time.monotonic() + CI_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            if self.forge.gate_status(pr, self.head(pr)) is GateStatus.MERGED:
                return
            time.sleep(POLL_SECONDS)
        raise AssertionError(f"{pr} never merged")

    def cleanup(self) -> None:
        """Close what is open, drop the branches, and undo what merged onto the base.

        A case may merge a PR on purpose (a landed breaking change) or find that GitHub
        did (a red PR with no required check). Either way the base must come back as it
        was, or every later PR inherits a red or tampered base.
        """
        staged = dict(self._branches)
        merged: list[dict[str, Any]] = []
        for pr, branch in staged.items():
            pull = self._checked("GET", f"/repos/{self.repo}/pulls/{pr.number}")
            if pull["merged"]:
                merged.append(pull)
            else:
                self.api(
                    "PATCH",
                    f"/repos/{self.repo}/pulls/{pr.number}",
                    json={"state": "closed"},
                )
            self.api("DELETE", f"/repos/{self.repo}/git/refs/heads/{branch}")
        for pull in sorted(merged, key=lambda p: p["merged_at"], reverse=True):
            self._undo_merge(pull)
        self._branches.clear()
        self._client.close()

    def _undo_merge(self, pull: dict[str, Any]) -> None:
        """Land a green PR that puts back every file `pull` changed on the base."""
        files = self._checked(
            "GET", f"/repos/{self.repo}/pulls/{pull['number']}/files?per_page=100"
        )
        before = pull["base"]["sha"]
        name = f"contract/{uuid.uuid4().hex[:8]}"
        self._branch_from_base(name)
        changed = False
        for item in files:
            path = item["filename"]
            if item["status"] == "added":
                if self.api(
                    "GET", f"/repos/{self.repo}/contents/{path}?ref={name}"
                ).is_success:
                    self.delete_file(name, path)
                    changed = True
            else:
                old = self._checked(
                    "GET", f"/repos/{self.repo}/contents/{path}?ref={before}"
                )
                text = base64.b64decode(old["content"]).decode()
                assert self.write_file(name, path, text).is_success
                changed = True
        if not changed:
            self.api("DELETE", f"/repos/{self.repo}/git/refs/heads/{name}")
            return
        restorer = self.open_branch_pr(name, f"contract restore {name}")
        self.wait(restorer)
        self.merge_when_ready(restorer)
        self._wait_merged(restorer)
        self.api("DELETE", f"/repos/{self.repo}/git/refs/heads/{name}")

    def no_required_check(
        self, admin_token: str | None
    ) -> AbstractContextManager[None]:
        """Remove the ruleset's required checks for the block; the ruleset comes back."""
        assert admin_token, "the live leg needs the admin token to edit the ruleset"
        return self.ruleset_required_checks([], admin_token)

    @contextmanager
    def ruleset_required_checks(
        self, contexts: list[str], admin_token: str
    ) -> Iterator[None]:
        """Swap the ruleset's required checks for `contexts`, then put them back.

        Uses the admin token: the App must not be able to do this (case 8).
        """
        listing = self.api(
            "GET", f"/repos/{self.repo}/rulesets", token=admin_token
        ).json()
        ruleset_id = next(r["id"] for r in listing if r["name"] == RULESET_NAME)
        path = f"/repos/{self.repo}/rulesets/{ruleset_id}"
        original = self.api("GET", path, token=admin_token).json()
        rules = [_with_checks(r, contexts) for r in original["rules"]]
        if not contexts:
            rules = [r for r in rules if r["type"] != "required_status_checks"]
        edited = {k: original[k] for k in _RULESET_WRITABLE if k in original}
        edited["rules"] = rules
        assert self.api("PUT", path, token=admin_token, json=edited).is_success
        try:
            yield
        finally:
            restored = {k: original[k] for k in _RULESET_WRITABLE if k in original}
            put = self.api("PUT", path, token=admin_token, json=restored)
            assert put.is_success, f"ruleset NOT restored: {put.status_code} {put.text}"


_RULESET_WRITABLE = (
    "name",
    "target",
    "enforcement",
    "conditions",
    "rules",
    "bypass_actors",
)


def _with_checks(rule: dict[str, Any], contexts: list[str]) -> dict[str, Any]:
    if rule["type"] != "required_status_checks":
        return rule
    parameters = dict(rule["parameters"])
    pinned = next(
        (c.get("integration_id") for c in parameters["required_status_checks"]), None
    )
    parameters["required_status_checks"] = [
        {"context": c, **({"integration_id": pinned} if pinned else {})}
        for c in contexts
    ]
    return {**rule, "parameters": parameters}
