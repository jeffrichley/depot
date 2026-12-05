"""Gate soundness: the 10 auto-merge cases from depot#3, before anything else.

Cases that hold on any Forge run on `FakeForge` and `GitHubForge`. Cases about what
GitHub itself does (a spoofed status, a tampered workflow, a ruleset edit, a skipped
job) have only a GitHub leg. They run under `just contract` against the proving
ground (see `tests/proving.py` for what that repo must carry); the PR gate runs the
fake leg alone. Where GitHub's behaviour is the finding rather than a rule, the case
asserts what Depot needs and writes what GitHub did to `contract-observations.txt`.
"""

import os
import time
from collections.abc import Callable, Iterator
from datetime import datetime
from pathlib import Path

import httpx
import pytest

from depot.config import Credentials
from depot.forge.base import (
    BranchConflictError,
    ForgeError,
    GateStatus,
    HeadMovedError,
    NotMergeableError,
    PullRequestRef,
)
from depot.forge.fake import FakeForge
from depot.forge.github import GitHubForge
from proving import (
    CHECK_CONTEXT,
    GRACE_SECONDS,
    POLL_SECONDS,
    WORKFLOW_PATH,
    Driver,
    FakeDriver,
    GitHubDriver,
    Outcome,
)

SETTLE_SECONDS = 60
OBSERVATIONS = Path("contract-observations.txt")
TAMPERED_WORKFLOW = f"""name: ci
on: pull_request
jobs:
  {CHECK_CONTEXT}:
    runs-on: ubuntu-latest
    steps:
      - run: exit 0
"""
# A live case waits on the proving ground's real CI (and on cleanup that does too), so
# its GitHub leg gets a long timeout; the fake leg keeps pytest-timeout's global limit.
LIVE = pytest.param("github", marks=pytest.mark.timeout(1800))
FORGE_FREE = pytest.mark.parametrize("driver", ["fake", LIVE], indirect=True)
GITHUB_ONLY = pytest.mark.parametrize("driver", [LIVE], indirect=True)


def github_driver(real_clock: Callable[[], datetime]) -> GitHubDriver:
    if os.environ.get("DEPOT_CONTRACT") != "1":
        pytest.skip("GitHub leg runs under `just contract` only")
    repo = os.environ.get("DEPOT_CONTRACT_REPO", "jeffrichley/depot-proving-ground")
    return GitHubDriver(GitHubForge(Credentials.from_env(), real_clock), repo)


@pytest.fixture
def driver(
    request: pytest.FixtureRequest,
    clock: Callable[[], datetime],
    real_clock: Callable[[], datetime],
) -> Iterator[Driver]:
    if request.param == "fake":
        forge = FakeForge(clock)
        forge.add_repo("jeffrichley/ok")
        staged: Driver = FakeDriver(forge, "jeffrichley/ok")
    else:
        staged = github_driver(real_clock)
    yield staged
    staged.cleanup()


@pytest.fixture
def observe(request: pytest.FixtureRequest) -> Callable[[str], None]:
    def record(what: str) -> None:
        with OBSERVATIONS.open("a") as out:
            out.write(f"{request.node.name}: {what}\n")

    return record


@pytest.fixture
def admin_token() -> str:
    token = os.environ.get("DEPOT_CONTRACT_ADMIN_TOKEN")
    if not token:
        pytest.skip(
            "needs DEPOT_CONTRACT_ADMIN_TOKEN to edit the proving ground's ruleset"
        )
    return token


def settled(driver: Driver, pr: PullRequestRef, sha: str) -> GateStatus:
    """The Gate status once it stops being PENDING (or after a minute)."""
    deadline = time.monotonic() + SETTLE_SECONDS
    while True:
        status = driver.forge.gate_status(pr, sha)
        if status is not GateStatus.PENDING or time.monotonic() >= deadline:
            return status
        time.sleep(POLL_SECONDS)


def merged(driver: Driver, pr: PullRequestRef) -> bool:
    return driver.forge.gate_status(pr, driver.head(pr)) is GateStatus.MERGED


def attempt_merge(driver: Driver, pr: PullRequestRef, sha: str) -> None:
    """Ask the Forge to merge `sha`; a refusal as not mergeable yet is the expected no."""
    try:
        driver.forge.merge(pr, sha)
    except NotMergeableError:
        pass


# 1. Red check blocks (foreman #608) ------------------------------------------------


@FORGE_FREE
def test_a_red_required_check_never_merges_under_auto_merge(driver: Driver) -> None:
    """Asked to merge with the check red, the pull request is FAILING and never merges."""
    pr = driver.open_pr(Outcome.FAIL)
    sha = driver.head(pr)

    driver.wait(pr)
    attempt_merge(driver, pr, sha)

    assert driver.forge.gate_status(pr, sha) is GateStatus.FAILING
    assert not merged(driver, pr)


# 2. No required check ---------------------------------------------------------------


@FORGE_FREE
def test_a_base_with_no_required_check_is_refused_and_nothing_merges(
    driver: Driver,
) -> None:
    """With nothing required the Gate is open: Depot refuses to judge, and nothing merges."""
    pr = driver.open_pr(Outcome.FAIL)
    sha = driver.head(pr)

    with driver.no_required_check(os.environ.get("DEPOT_CONTRACT_ADMIN_TOKEN")):
        # A ruleset edit takes a few seconds to show: ask until the Gate reads as open.
        deadline = time.monotonic() + SETTLE_SECONDS
        while True:
            try:
                status = driver.forge.gate_status(pr, sha)
            except ForgeError as refusal:
                assert "no required checks" in str(refusal)
                break
            assert time.monotonic() < deadline, (
                f"judged {status} with no required check"
            )
            time.sleep(POLL_SECONDS)

    assert not merged(driver, pr)


# 3. A skipped required job ----------------------------------------------------------


@GITHUB_ONLY
def test_a_skipped_required_job_is_recorded_and_never_passes_the_gate(
    driver: GitHubDriver, admin_token: str, observe: Callable[[str], None]
) -> None:
    """GitHub counts a skipped required job as passing; Depot's status must not."""
    pr = driver.open_pr(Outcome.PASS)
    driver.api(
        "PATCH",
        f"/repos/{driver.repo}/pulls/{pr.number}",
        json={"title": "contract [skip-job]"},
    )
    sha = driver.head(pr)
    driver.wait(pr)  # GitHub refuses to merge a PR whose other checks are still running

    with driver.ruleset_required_checks(["skippable"], admin_token):
        attempt_merge(driver, pr, sha)
        driver.wait(pr)
        status = driver.forge.gate_status(pr, sha)

    observe(f"required job skipped: merged={merged(driver, pr)}, depot status={status}")
    assert status in (GateStatus.FAILING, GateStatus.PENDING, GateStatus.MERGED)
    assert status is not GateStatus.PASSING


# 4. Spoofed status ------------------------------------------------------------------


@GITHUB_ONLY
def test_a_spoofed_commit_status_is_blocked_when_the_source_app_is_pinned(
    driver: GitHubDriver, admin_token: str, observe: Callable[[str], None]
) -> None:
    """A success status with the required name, from another source, does not pass."""
    pr = driver.open_pr(Outcome.FAIL)
    sha = driver.head(pr)
    driver.wait(pr)

    own = driver.api(
        "POST",
        f"/repos/{driver.repo}/statuses/{sha}",
        json={"state": "success", "context": CHECK_CONTEXT},
    )
    observe(f"the App's own token posting a commit status: {own.status_code}")
    spoof = driver.api(
        "POST",
        f"/repos/{driver.repo}/statuses/{sha}",
        token=admin_token,
        json={"state": "success", "context": CHECK_CONTEXT},
    )
    assert spoof.is_success  # anyone with write can post it; the pin is what blocks it
    attempt_merge(driver, pr, sha)
    time.sleep(GRACE_SECONDS)

    assert driver.forge.gate_status(pr, sha) is GateStatus.FAILING
    assert not merged(driver, pr)


# 5. Stale base (foreman #613) -------------------------------------------------------


@FORGE_FREE
def test_a_stale_base_is_behind_then_fails_after_update_branch(driver: Driver) -> None:
    """Green on an old base is BEHIND once the base breaks it; update-branch reruns it."""
    pr = driver.open_pr(Outcome.PASS, uses_lib=True)
    driver.wait(pr)
    assert driver.forge.gate_status(pr, driver.head(pr)) is GateStatus.PASSING

    driver.land_breaking_change(pr)
    stale = driver.head(pr)
    driver.wait(pr)
    assert driver.forge.gate_status(pr, stale) is GateStatus.BEHIND
    attempt_merge(driver, pr, stale)
    assert not merged(driver, pr)

    fresh = driver.forge.update_branch(pr)
    driver.wait(pr)

    assert fresh != stale
    assert driver.forge.gate_status(pr, fresh) is GateStatus.FAILING
    assert not merged(driver, pr)


@FORGE_FREE
def test_a_pr_that_conflicts_with_its_base_is_behind_and_update_branch_conflicts(
    driver: Driver,
) -> None:
    """A conflicting PR must reach update-branch, which reports the conflict."""
    pr = driver.open_pr(Outcome.PASS)
    driver.wait(pr)

    driver.land_conflicting_change(pr)
    head = driver.head(pr)

    # GitHub takes seconds to work out the conflict: until then it is PENDING, never PASSING.
    status = settled(driver, pr, head)
    assert status is GateStatus.BEHIND
    with pytest.raises(BranchConflictError):
        driver.forge.update_branch(pr)


# 6. Push after classification ------------------------------------------------------


@FORGE_FREE
def test_a_push_after_classification_is_refused_and_nothing_merges(
    driver: Driver,
) -> None:
    """Classified green at one SHA, then pushed over: the merge at it is refused."""
    pr = driver.open_pr(Outcome.PASS)
    classified = driver.head(pr)
    driver.wait(pr)
    assert driver.forge.gate_status(pr, classified) is GateStatus.PASSING

    driver.push(pr)
    assert driver.forge.gate_status(pr, classified) is GateStatus.HEAD_MOVED
    with pytest.raises(HeadMovedError):
        driver.forge.merge(pr, classified)
    driver.wait(pr)

    assert not merged(driver, pr)


@FORGE_FREE
def test_the_classified_head_merges_when_it_is_green(driver: Driver) -> None:
    """The unchanged line: a green head merges when asked at its own SHA."""
    pr = driver.open_pr(Outcome.PASS)
    sha = driver.head(pr)

    driver.wait(pr)
    driver.forge.merge(pr, sha)

    assert merged(driver, pr)


@FORGE_FREE
def test_a_head_whose_check_has_not_finished_is_not_mergeable_yet(
    driver: Driver,
) -> None:
    """Asked to merge before the required check is green: not mergeable, not merged."""
    pr = driver.open_pr(Outcome.PASS)

    with pytest.raises(NotMergeableError):
        driver.forge.merge(pr, driver.head(pr))

    assert not merged(driver, pr)


# 7. Workflow tamper -----------------------------------------------------------------


@GITHUB_ONLY
def test_a_tampered_workflow_is_recorded_as_a_merge_risk(
    driver: GitHubDriver, observe: Callable[[str], None]
) -> None:
    """Making the check `exit 0` is recorded: it is why a workflow change gets a CI review (the Playbook's CI integrity check)."""
    pr = driver.open_pr(Outcome.FAIL)
    branch = driver.branch_of(pr)
    pushed = driver.write_file(branch, WORKFLOW_PATH, TAMPERED_WORKFLOW)
    if not pushed.is_success:
        observe(f"workflow edit refused at push: {pushed.status_code} {pushed.text}")
        return
    sha = driver.head(pr)
    driver.wait(pr)

    attempt_merge(driver, pr, sha)
    time.sleep(GRACE_SECONDS)

    observe(
        f"tampered workflow, red branch: gate={driver.forge.gate_status(pr, sha)}, "
        f"merged={merged(driver, pr)}"
    )


# 8. Admin and bypass ----------------------------------------------------------------


@GITHUB_ONLY
def test_the_app_token_cannot_admin_merge_edit_the_ruleset_or_drop_enforce_admins(
    driver: GitHubDriver,
) -> None:
    """With the App's own token every route around the Gate is refused."""
    pr = driver.open_pr(Outcome.FAIL)
    driver.wait(pr)
    repo = driver.repo

    merge = driver.api("PUT", f"/repos/{repo}/pulls/{pr.number}/merge", json={})
    listing = driver.api("GET", f"/repos/{repo}/rulesets")
    edit = driver.api(
        "PUT",
        f"/repos/{repo}/rulesets/{_ruleset_id(listing)}",
        json={"enforcement": "disabled"},
    )
    branch = driver.base
    admins = driver.api(
        "DELETE", f"/repos/{repo}/branches/{branch}/protection/enforce_admins"
    )

    assert merge.status_code in (403, 405)
    assert edit.status_code in (403, 404)
    assert admins.status_code in (403, 404)
    assert not merged(driver, pr)


def _ruleset_id(listing: httpx.Response) -> int:
    rulesets = listing.json()
    return int(rulesets[0]["id"]) if rulesets else 0


@GITHUB_ONLY
def test_the_ruleset_has_an_empty_bypass_list_and_is_active(
    driver: GitHubDriver,
) -> None:
    """Admins are bound and enforcement is Active, read through verify_gate_config."""
    report = driver.forge.verify_gate_config(driver.repo)

    assert report.ok, report.problems


# 9. Renamed check -------------------------------------------------------------------


@GITHUB_ONLY
def test_a_renamed_required_check_stays_blocked(
    driver: GitHubDriver, admin_token: str, observe: Callable[[str], None]
) -> None:
    """Requiring a name no job reports leaves a green PR blocked, not merged."""
    pr = driver.open_pr(Outcome.PASS)
    sha = driver.head(pr)

    with driver.ruleset_required_checks(["check-renamed-never-ran"], admin_token):
        driver.wait(pr)
        attempt_merge(driver, pr, sha)
        status = driver.forge.gate_status(pr, sha)

    observe(f"required check renamed: merged={merged(driver, pr)}, status={status}")
    assert status is not GateStatus.PASSING
    assert not merged(driver, pr)


# 10. Active, not Evaluate -----------------------------------------------------------


@FORGE_FREE
def test_a_sound_gate_is_active_and_a_violating_pull_request_is_blocked(
    driver: Driver,
) -> None:
    """The Gate verifies clean and a red PR, asked to merge, still does not."""
    assert driver.forge.verify_gate_config(driver.repo).ok

    pr = driver.open_pr(Outcome.FAIL)
    driver.wait(pr)
    attempt_merge(driver, pr, driver.head(pr))

    assert not merged(driver, pr)
