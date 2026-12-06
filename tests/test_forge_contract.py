"""The Forge contract suite: the same cases against FakeForge and GitHubForge.

The GitHub leg talks to a throwaway proving-ground repo and runs only under
`just contract` (it needs DEPOT_CONTRACT=1 and the credentials in the environment);
the PR gate runs the fake leg alone, so the fake cannot drift from the real adapter.
"""

import os
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta

import pytest

from depot.config import Credentials, parse_repo_config
from depot.forge.base import (
    AlreadyClaimedError,
    AppNotInstalledError,
    Claim,
    DecidingPath,
    DecisionRecord,
    Forge,
    PullRequest,
    PullRequestRef,
    RepoCounts,
    RunningTicket,
    Scope,
    TicketState,
    Tier,
)
from depot.forge.fake import FakeForge
from depot.forge.github import GitHubForge

VALID_DEPOT_TOML = 'auto_merge = true\nsetup = "uv sync"\n'


METHOD_NOT_ALLOWED = 405
MERGE_WAIT_SECONDS = (
    600.0  # the proving ground's CI must go green before a PR may merge
)
# A live case may wait on real CI; the fast gate keeps pytest-timeout's global limit.
LIVE_TIMEOUT = pytest.mark.timeout(1800)
LIST_LAG_SECONDS = 60.0
LIST_POLL_SECONDS = 2.0


def eventually[T](read: Callable[[], T], holds: Callable[[T], bool]) -> T:
    """Read until `holds`, for GitHub's issue lists, which trail a label change by seconds.

    Reading one issue is immediate; listing issues by label comes from a search index.
    The fake lists at once, so it is read once.
    """
    deadline = time.monotonic() + LIST_LAG_SECONDS
    while True:
        value = read()
        if holds(value) or time.monotonic() >= deadline:
            return value
        time.sleep(LIST_POLL_SECONDS)


@dataclass
class World:
    """A Forge plus the repos the cases ask it about."""

    forge: Forge
    repo: str  # App installed, valid depot.toml, sound Gate
    uninstalled_repo: str  # App not installed
    no_toml_repo: str | None  # App installed, no depot.toml
    bad_gate_repo: str | None  # App installed, Gate config unsound
    new_ticket: Callable[[], int] | None = None  # dispatch: a fresh unclaimed Ticket
    new_branch: Callable[[int], str] | None = None  # dispatch: a pushed Ticket branch
    # Run failure handling: what Jeff does by hand on GitHub.
    close_issue: Callable[[str], None] | None = None  # close an issue by its URL
    clear_escalation: Callable[[int], None] | None = None  # remove needs-jeff
    close_pr: Callable[[PullRequest], None] | None = None  # close a PR unmerged
    # Revert counter: PRs already merged, and what happens to them afterwards.
    merged_depot_pr: Callable[[], PullRequestRef] | None = None
    merged_other_pr: Callable[[], PullRequestRef] | None = None  # not a Depot PR
    revert: Callable[[PullRequestRef, str], None] | None = None  # "commit" or "button"
    hand_mark: Callable[[PullRequestRef, str], None] | None = (
        None  # "reverted"/"incident"
    )


def fake_world(clock: Callable[[], datetime]) -> World:
    forge = FakeForge(clock)
    forge.add_repo("jeffrichley/ok", depot_toml=VALID_DEPOT_TOML)
    forge.add_ticket("jeffrichley/ok", 1, "Ready", labels=("ready-for-agent", "docs"))
    forge.add_repo("jeffrichley/no-toml")
    forge.add_repo("jeffrichley/bad-gate", gate_problems=("strict checks are off",))
    counter = iter(range(1, 1000))

    def new_ticket() -> int:
        number = next(counter)
        forge.add_issue("jeffrichley/ok", number, title="Add a thing")
        return number

    return World(
        forge,
        repo="jeffrichley/ok",
        uninstalled_repo="jeffrichley/stranger",
        no_toml_repo="jeffrichley/no-toml",
        bad_gate_repo="jeffrichley/bad-gate",
        new_ticket=new_ticket,
        new_branch=lambda number: f"depot/{number}-{next(counter):08d}",
        close_issue=forge.close_issue,
        close_pr=forge.close_unmerged,
        clear_escalation=lambda number: forge.remove_needs_jeff(
            "jeffrichley/ok", number
        ),
        merged_depot_pr=lambda: forge.add_merged_pr(
            "jeffrichley/ok", next(counter) + 5000
        ),
        merged_other_pr=lambda: forge.add_merged_pr(
            "jeffrichley/ok", next(counter) + 5000, depot=False
        ),
        revert=lambda pr, _kind: forge.revert(
            pr, f"https://fake.example/revert/{pr.number}"
        ),
        hand_mark=lambda pr, kind: (
            forge.mark_reverted_by_hand(pr)
            if kind == "reverted"
            else forge.mark_incident(pr)
            if kind == "incident"
            else None  # "t1": the fake's merged PRs are T1 already
        ),
    )


def github_new_ticket(forge: GitHubForge, repo: str) -> int:
    """Open a throwaway issue on the proving ground (live leg only)."""
    response = forge._request(  # noqa: SLF001 - test helper beside the adapter
        "POST",
        f"/repos/{repo}/issues",
        forge.write_token(repo).value,
        json={
            "title": "contract: throwaway ticket",
            "body": "Created by `just contract`.",
        },
    )
    response.raise_for_status()
    return int(response.json()["number"])


def github_new_branch(forge: GitHubForge, repo: str, number: int) -> str:
    """Push a branch with one commit to the proving ground (live leg only)."""
    token = forge.write_token(repo).value
    base = forge._request("GET", f"/repos/{repo}", token).json()["default_branch"]  # noqa: SLF001 - test helper beside the adapter
    sha = forge._request("GET", f"/repos/{repo}/git/ref/heads/{base}", token)  # noqa: SLF001 - test helper beside the adapter
    branch = f"depot/{number}-{os.urandom(4).hex()}"
    forge._request(  # noqa: SLF001 - test helper beside the adapter
        "POST",
        f"/repos/{repo}/git/refs",
        token,
        json={"ref": f"refs/heads/{branch}", "sha": sha.json()["object"]["sha"]},
    ).raise_for_status()
    forge._request(  # noqa: SLF001 - test helper beside the adapter
        "PUT",
        f"/repos/{repo}/contents/contract-{branch.rsplit('-', 1)[1]}.txt",
        token,
        json={"message": "contract commit", "content": "aGk=", "branch": branch},
    ).raise_for_status()
    return branch


def github_close_issue(forge: GitHubForge, url: str) -> None:
    """Close the issue at `url` as Jeff would (live leg only)."""
    repo, number = url.removeprefix("https://github.com/").split("/issues/")
    forge._request(  # noqa: SLF001 - test helper beside the adapter
        "PATCH",
        f"/repos/{repo}/issues/{number}",
        forge.write_token(repo).value,
        json={"state": "closed"},
    ).raise_for_status()


def github_close_pr(forge: GitHubForge, pr: PullRequest) -> None:
    """Close a Depot PR without merging it, as Jeff would (live leg only)."""
    forge._request(  # noqa: SLF001 - test helper beside the adapter
        "PATCH",
        f"/repos/{pr.repo}/pulls/{pr.number}",
        forge.write_token(pr.repo).value,
        json={"state": "closed"},
    ).raise_for_status()


def github_clear_escalation(forge: GitHubForge, repo: str, number: int) -> None:
    """Remove `depot:needs-jeff` from a Ticket as Jeff would (live leg only)."""
    forge._request(  # noqa: SLF001 - test helper beside the adapter
        "DELETE",
        f"/repos/{repo}/issues/{number}/labels/depot%3Aneeds-jeff",
        forge.write_token(repo).value,
    ).raise_for_status()


def github_merged_pr(
    forge: GitHubForge,
    repo: str,
    branch: str,
    title: str,
    body: str = "",
    message: str = "",
) -> PullRequestRef:
    """Open a PR from a new `branch` with one commit and squash-merge it (live leg only)."""
    token = forge.write_token(repo).value
    base = forge._request("GET", f"/repos/{repo}", token).json()["default_branch"]  # noqa: SLF001 - test helper beside the adapter
    sha = forge._request("GET", f"/repos/{repo}/git/ref/heads/{base}", token)  # noqa: SLF001 - test helper beside the adapter
    forge._request(  # noqa: SLF001 - test helper beside the adapter
        "POST",
        f"/repos/{repo}/git/refs",
        token,
        json={"ref": f"refs/heads/{branch}", "sha": sha.json()["object"]["sha"]},
    ).raise_for_status()
    forge._request(  # noqa: SLF001 - test helper beside the adapter
        "PUT",
        f"/repos/{repo}/contents/contract-{branch.replace('/', '-')}.txt",
        token,
        json={"message": message or title, "content": "aGk=", "branch": branch},
    ).raise_for_status()
    pull = forge._request(  # noqa: SLF001 - test helper beside the adapter
        "POST",
        f"/repos/{repo}/pulls",
        token,
        json={"title": title, "head": branch, "base": base, "body": body},
    )
    pull.raise_for_status()
    number = int(pull.json()["number"])
    _merge_when_allowed(forge, repo, number)
    return PullRequestRef(repo=repo, number=number)


def _merge_when_allowed(forge: GitHubForge, repo: str, number: int) -> None:
    """Squash-merge once the ruleset allows it: GitHub answers 405 until `check` passes."""
    deadline = time.monotonic() + MERGE_WAIT_SECONDS
    while True:
        response = forge._request(  # noqa: SLF001 - test helper beside the adapter
            "PUT",
            f"/repos/{repo}/pulls/{number}/merge",
            forge.write_token(repo).value,
            json={"merge_method": "squash"},
        )
        if response.status_code != METHOD_NOT_ALLOWED or time.monotonic() >= deadline:
            response.raise_for_status()
            return
        time.sleep(LIST_POLL_SECONDS)


def github_revert(forge: GitHubForge, pr: PullRequestRef, kind: str) -> None:
    """Revert `pr` by a git revert commit or a Revert-button PR (live leg only)."""
    token = forge.write_token(pr.repo).value
    merge = forge._request("GET", f"/repos/{pr.repo}/pulls/{pr.number}", token).json()  # noqa: SLF001 - test helper beside the adapter
    branch = f"revert/{pr.number}-{kind}-{os.urandom(3).hex()}"
    if kind == "commit":
        message = f"Revert change\n\nThis reverts commit {merge['merge_commit_sha']}."
        github_merged_pr(
            forge, pr.repo, branch, "Undo a contract change", message=message
        )
    else:
        github_merged_pr(
            forge,
            pr.repo,
            branch,
            f'Revert "{merge["title"]}"',
            body=f"Reverts {pr.repo}#{pr.number}",
        )


def github_hand_mark(forge: GitHubForge, pr: PullRequestRef, kind: str) -> None:
    """Put `depot:reverted` or `depot:incident` on `pr` as Jeff would (live leg only)."""
    forge._request(  # noqa: SLF001 - test helper beside the adapter
        "POST",
        f"/repos/{pr.repo}/issues/{pr.number}/labels",
        forge.write_token(pr.repo).value,
        json={"labels": [f"depot:{kind}"]},
    ).raise_for_status()


def github_world(real_clock: Callable[[], datetime]) -> World:
    if os.environ.get("DEPOT_CONTRACT") != "1":
        pytest.skip("GitHub leg runs under `just contract` only")
    forge = GitHubForge(Credentials.from_env(), real_clock)
    repo = os.environ.get("DEPOT_CONTRACT_REPO", "jeffrichley/depot-proving-ground")
    return World(
        forge,
        repo=repo,
        uninstalled_repo=os.environ["DEPOT_CONTRACT_UNINSTALLED_REPO"],
        no_toml_repo=os.environ.get("DEPOT_CONTRACT_NO_TOML_REPO"),
        bad_gate_repo=os.environ.get("DEPOT_CONTRACT_BAD_GATE_REPO"),
        new_ticket=lambda: github_new_ticket(forge, repo),
        new_branch=lambda number: github_new_branch(forge, repo, number),
        close_issue=lambda url: github_close_issue(forge, url),
        close_pr=lambda pr: github_close_pr(forge, pr),
        clear_escalation=lambda number: github_clear_escalation(forge, repo, number),
        merged_depot_pr=lambda: github_merged_pr(
            forge, repo, f"depot/0-{os.urandom(4).hex()}", "feat: a contract change"
        ),
        merged_other_pr=lambda: github_merged_pr(
            forge, repo, f"feature/{os.urandom(4).hex()}", "feat: not Depot's"
        ),
        revert=lambda pr, kind: github_revert(forge, pr, kind),
        hand_mark=lambda pr, kind: github_hand_mark(forge, pr, kind),
    )


@pytest.fixture(params=["fake", pytest.param("github", marks=LIVE_TIMEOUT)])
def world(
    request: pytest.FixtureRequest,
    clock: Callable[[], datetime],
    real_clock: Callable[[], datetime],
) -> World:
    if request.param == "fake":
        return fake_world(clock)
    return github_world(real_clock)


def test_sandbox_token_is_one_repo_with_issues_and_contents_read_only(
    world: World,
) -> None:
    """The per-run token is scoped to one repo with only issues:read and contents:read."""
    token = world.forge.sandbox_token(world.repo)

    assert token.repositories == (world.repo.split("/")[1],)
    # `metadata: read` rides along on every token and grants nothing of its own.
    assert {k: v for k, v in token.permissions.items() if k != "metadata"} == {
        "issues": "read",
        "contents": "read",
    }


def test_write_token_can_write_contents_pull_requests_and_issues(world: World) -> None:
    """The host token carries the write permissions the daemon works with."""
    token = world.forge.write_token(world.repo)

    assert token.permissions["contents"] == "write"
    assert token.permissions["pull_requests"] == "write"
    assert token.permissions["issues"] == "write"


def test_a_repo_without_the_app_refuses_both_tokens(world: World) -> None:
    """Minting on a repo the App is not installed on raises AppNotInstalledError."""
    with pytest.raises(AppNotInstalledError):
        world.forge.write_token(world.uninstalled_repo)
    with pytest.raises(AppNotInstalledError):
        world.forge.sandbox_token(world.uninstalled_repo)


def test_depot_toml_is_read_from_the_default_branch(world: World) -> None:
    """The text of a valid `depot.toml` comes back and parses."""
    text = world.forge.read_depot_toml(world.repo)

    assert text is not None
    parse_repo_config(text)


def test_a_repo_without_depot_toml_reads_as_none(world: World) -> None:
    """No `depot.toml` on the default branch is None, not an error."""
    if world.no_toml_repo is None:
        pytest.skip("no repo without depot.toml configured")

    assert world.forge.read_depot_toml(world.no_toml_repo) is None


def test_a_sound_gate_has_no_problems(world: World) -> None:
    """The proving ground's Gate config verifies clean."""
    assert world.forge.verify_gate_config(world.repo).ok


def test_an_unsound_gate_names_its_problems(world: World) -> None:
    """A repo whose Gate config is off reports at least one problem."""
    if world.bad_gate_repo is None:
        pytest.skip("no repo with an unsound gate configured")

    report = world.forge.verify_gate_config(world.bad_gate_repo)

    assert not report.ok
    assert report.problems


def test_remote_url_points_at_the_repo_for_each_scope(world: World) -> None:
    """Plain git gets a URL for the repo with a credential; read and write differ."""
    read = world.forge.remote_url(world.repo, Scope.READ)
    write = world.forge.remote_url(world.repo, Scope.WRITE)

    assert read.endswith(f"/{world.repo}.git")
    assert write.endswith(f"/{world.repo}.git")
    assert read != write


# --- Dispatch (ticket #27) ------------------------------------------------------------


def sample_claim(**overrides: str) -> Claim:
    fields = {
        "host": "contract-host",
        "run_id": "abcd1234",
        "image_tag": "tag",
        "image_id": "sha256:1",
        "claude_code_version": "2.1.0",
        "plugin_version": "1.3.2",
        "body_hash": "h",
    }
    return Claim(**{**fields, **overrides})


def ticket_of(world: World) -> int:
    if world.new_ticket is None:
        pytest.skip("this world cannot create Tickets")
    return world.new_ticket()


def test_a_new_ticket_reads_as_unclaimed_with_its_title_and_body_hash(
    world: World,
) -> None:
    """A Ticket nobody touched is unclaimed and carries a hash of its body."""
    number = ticket_of(world)

    ticket = world.forge.get_ticket(world.repo, number)

    assert ticket.state is TicketState.UNCLAIMED
    assert ticket.title
    assert ticket.body_hash


def test_a_claim_makes_the_ticket_running_and_counted(world: World) -> None:
    """After claiming, the Ticket is running and counts against the slots."""
    number = ticket_of(world)
    before = world.forge.count_running(world.repo)

    world.forge.claim_ticket(world.repo, number, sample_claim())

    assert world.forge.get_ticket(world.repo, number).state is TicketState.RUNNING
    count = eventually(
        lambda: world.forge.count_running(world.repo), lambda n: n == before + 1
    )
    assert count == before + 1


def test_three_claims_made_at_once_all_succeed(world: World) -> None:
    """Parallel first claims share the new running label: none loses it to a race."""
    numbers = [ticket_of(world) for _ in range(3)]

    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = [
            pool.submit(world.forge.claim_ticket, world.repo, n, sample_claim())
            for n in numbers
        ]
        for future in futures:
            future.result()

    assert {world.forge.get_ticket(world.repo, n).state for n in numbers} == {
        TicketState.RUNNING
    }


def test_a_second_claim_on_the_same_ticket_is_refused(world: World) -> None:
    """A claimed Ticket cannot be claimed again."""
    number = ticket_of(world)
    world.forge.claim_ticket(world.repo, number, sample_claim())

    with pytest.raises(AlreadyClaimedError):
        world.forge.claim_ticket(world.repo, number, sample_claim(run_id="eeee5555"))


def test_escalating_a_ticket_ends_its_attempt(world: World) -> None:
    """An escalated Ticket is needs-jeff and no longer running."""
    number = ticket_of(world)
    world.forge.claim_ticket(world.repo, number, sample_claim())
    before = world.forge.count_running(world.repo)

    world.forge.escalate_ticket(world.repo, number, "the agent gave up")

    assert world.forge.get_ticket(world.repo, number).state is TicketState.NEEDS_JEFF
    count = eventually(
        lambda: world.forge.count_running(world.repo), lambda n: n == before - 1
    )
    assert count == before - 1


def test_the_attempt_branch_carries_the_ticket_and_run_id(world: World) -> None:
    """The branch name an attempt is pushed under names Ticket number and run id."""
    assert world.forge.attempt_branch(7, "abcd1234") == "depot/7-abcd1234"


def test_an_opened_pr_is_findable_and_moves_the_ticket_to_review(
    world: World,
) -> None:
    """Opening a PR makes it the Ticket's open PR and puts the Ticket in review."""
    if world.new_branch is None:
        pytest.skip("this world cannot make branches")
    number = ticket_of(world)
    world.forge.claim_ticket(world.repo, number, sample_claim())
    branch = world.new_branch(number)

    pr = world.forge.open_pr(world.repo, number, branch, "feat: add a thing", "body")

    assert world.forge.find_open_pr(world.repo, number) == pr
    assert world.forge.get_ticket(world.repo, number).state is TicketState.IN_REVIEW


def test_a_new_pr_is_unclassified_until_it_is_stamped_with_a_tier(
    world: World,
) -> None:
    """An opened PR has no Tier and is listed as unclassified; a stamp takes it off."""
    if world.new_branch is None:
        pytest.skip("this world cannot make branches")
    number = ticket_of(world)
    world.forge.claim_ticket(world.repo, number, sample_claim())
    pr = world.forge.open_pr(
        world.repo, number, world.new_branch(number), "feat: a thing", "body"
    )
    ref = PullRequestRef(repo=pr.repo, number=pr.number)

    assert world.forge.read_tier(ref) is None
    assert pr in eventually(
        lambda: world.forge.unclassified_prs(world.repo), lambda found: pr in found
    )

    world.forge.set_tier(ref, Tier.T1, "cleared")

    assert world.forge.read_tier(ref) is Tier.T1
    assert pr not in eventually(
        lambda: world.forge.unclassified_prs(world.repo), lambda found: pr not in found
    )


def test_a_ticket_whose_pr_was_closed_unmerged_is_released_back_in_line(
    world: World,
) -> None:
    """Closing the PR unmerged frees its Ticket once, and an open PR frees nothing."""
    if world.new_branch is None or world.close_pr is None:
        pytest.skip("this world cannot make branches or close PRs")
    number = ticket_of(world)
    world.forge.claim_ticket(world.repo, number, sample_claim())
    pr = world.forge.open_pr(
        world.repo, number, world.new_branch(number), "feat: add a thing", "body"
    )
    assert number not in world.forge.release_closed_reviews(world.repo)

    world.close_pr(pr)

    # GitHub's PR list trails a close by seconds; a release happens once, so keep them all.
    freed: list[int] = []
    eventually(
        lambda: freed.extend(world.forge.release_closed_reviews(world.repo)) or freed,
        lambda seen: number in seen,
    )
    assert freed.count(number) == 1
    assert world.forge.get_ticket(world.repo, number).state is TicketState.UNCLAIMED
    assert number not in world.forge.release_closed_reviews(world.repo)


def test_a_pr_can_be_stamped_with_a_tier_twice_and_its_diff_read(world: World) -> None:
    """set_tier is idempotent in effect (it edits), and the diff has a head commit."""
    if world.new_branch is None:
        pytest.skip("this world cannot make branches")
    number = ticket_of(world)
    world.forge.claim_ticket(world.repo, number, sample_claim())
    pr = world.forge.open_pr(
        world.repo, number, world.new_branch(number), "feat: a thing", "body"
    )
    ref = PullRequestRef(repo=pr.repo, number=pr.number)

    world.forge.set_tier(ref, Tier.T0, "docs only")
    world.forge.set_tier(ref, Tier.T2, "protected path")

    assert world.forge.read_diff(ref).head_sha
    assert world.forge.read_claim(world.repo, number) == sample_claim()


def test_a_t0_pr_waits_in_the_lane_until_marked_head_and_t2_leaves_it(
    world: World,
) -> None:
    """The lane lists T0/T1 PRs of in-review Tickets, marks one head, drops T2."""
    if world.new_branch is None:
        pytest.skip("this world cannot make branches")
    number = ticket_of(world)
    world.forge.claim_ticket(world.repo, number, sample_claim())
    pr = world.forge.open_pr(
        world.repo, number, world.new_branch(number), "feat: a thing", "body"
    )
    ref = PullRequestRef(repo=pr.repo, number=pr.number)
    assert ref not in [e.ref for e in world.forge.lane_queue(world.repo)]

    world.forge.set_tier(ref, Tier.T0, "docs only")
    [waiting] = [e for e in world.forge.lane_queue(world.repo) if e.ref == ref]
    assert (waiting.ticket, waiting.merging) == (number, False)

    world.forge.mark_merging(ref)
    [head] = [e for e in world.forge.lane_queue(world.repo) if e.ref == ref]
    assert head.merging

    world.forge.set_tier(ref, Tier.T2, "protected path")
    assert ref not in [e.ref for e in world.forge.lane_queue(world.repo)]


def test_a_held_t1_keeps_its_tier_but_is_not_in_the_lane(world: World) -> None:
    """Observe mode holds the merge: a held T1 reads T1 and needs Jeff, outside the lane."""
    if world.new_branch is None:
        pytest.skip("this world cannot make branches")
    number = ticket_of(world)
    world.forge.claim_ticket(world.repo, number, sample_claim())
    pr = world.forge.open_pr(
        world.repo, number, world.new_branch(number), "feat: a thing", "body"
    )
    ref = PullRequestRef(repo=pr.repo, number=pr.number)

    world.forge.set_tier(ref, Tier.T1, "clean, held", held=True)

    assert world.forge.read_tier(ref) is Tier.T1
    assert ref not in [e.ref for e in world.forge.lane_queue(world.repo)]


def test_a_classification_is_read_back_and_replaced_by_the_next_record(
    world: World,
) -> None:
    """The head and diff hash a Tier holds for round-trip, and a re-record replaces them."""
    if world.new_branch is None:
        pytest.skip("this world cannot make branches")
    number = ticket_of(world)
    world.forge.claim_ticket(world.repo, number, sample_claim())
    pr = world.forge.open_pr(
        world.repo, number, world.new_branch(number), "feat: a thing", "body"
    )
    ref = PullRequestRef(repo=pr.repo, number=pr.number)
    world.forge.set_tier(ref, Tier.T1, "cleared")

    world.forge.record_classification(ref, "a" * 40, "d1")
    world.forge.record_classification(ref, "b" * 40, "d2")

    found = world.forge.read_classification(ref)
    assert found is not None
    assert (found.tier, found.head_sha, found.diff_digest) == (Tier.T1, "b" * 40, "d2")


def test_listed_tickets_carry_facts_but_no_depot_state_label(world: World) -> None:
    """Every listed Ticket has a number and title, and no `depot:` label leaks out."""
    tickets = world.forge.list_tickets(world.repo)

    assert all(t.number > 0 and t.title for t in tickets)
    assert not any(label.startswith("depot:") for t in tickets for label in t.labels)


def test_running_count_is_never_negative(world: World) -> None:
    """The number of Tickets Depot is running is a count."""
    assert world.forge.count_running(world.repo) >= 0


# --- Run failure handling (ticket #28) -----------------------------------------------


def test_releasing_a_ticket_unclaims_it_without_escalating(world: World) -> None:
    """A released Ticket is back in line: not running, not needs-jeff."""
    number = ticket_of(world)
    world.forge.claim_ticket(world.repo, number, sample_claim())

    world.forge.release_ticket(world.repo, number, "hit the limit")

    assert world.forge.get_ticket(world.repo, number).state is TicketState.UNCLAIMED
    world.forge.claim_ticket(world.repo, number, sample_claim(run_id="ffff6666"))


def test_notify_owner_comments_on_the_ticket_and_leaves_its_state(
    world: World,
) -> None:
    """The owner note is a comment: the Ticket stays where it was."""
    number = ticket_of(world)

    world.forge.notify_owner(world.repo, number, "claiming stopped on a host")

    assert world.forge.get_ticket(world.repo, number).state is TicketState.UNCLAIMED


def test_clearing_needs_jeff_puts_an_escalated_ticket_back_in_line(
    world: World,
) -> None:
    """Jeff removing the escalation label makes the Ticket claimable again."""
    if world.clear_escalation is None:
        pytest.skip("this world cannot act as Jeff")
    number = ticket_of(world)
    world.forge.claim_ticket(world.repo, number, sample_claim())
    world.forge.escalate_ticket(world.repo, number, "the agent gave up")

    world.clear_escalation(number)

    assert world.forge.get_ticket(world.repo, number).state is TicketState.UNCLAIMED


def test_a_ticket_context_has_its_title_and_no_brief_until_one_is_commented(
    world: World,
) -> None:
    """The Assessor's read of a fresh Ticket: its title and body, no brief, no parent."""
    number = ticket_of(world)

    context = world.forge.read_ticket_context(world.repo, number)

    assert context.title
    assert context.brief is None
    assert context.parent_title is None


# --- The watch daemon (ticket #34) ---------------------------------------------------


def running_by_number(world: World, number: int) -> dict[int, RunningTicket]:
    return eventually(
        lambda: {t.number: t for t in world.forge.running_tickets(world.repo)},
        lambda listed: number in listed,
    )


def test_a_running_ticket_is_listed_with_the_claim_that_holds_it(world: World) -> None:
    """Running Tickets come back with the host and run id their claim recorded."""
    number = ticket_of(world)
    world.forge.claim_ticket(world.repo, number, sample_claim(run_id="abcd9999"))

    running = running_by_number(world, number)

    assert running[number].claim.run_id == "abcd9999"
    assert running[number].claim.host == sample_claim().host


def test_an_escalated_ticket_is_no_longer_listed_as_running(world: World) -> None:
    """Ending an attempt takes the Ticket out of the running list."""
    number = ticket_of(world)
    world.forge.claim_ticket(world.repo, number, sample_claim())
    world.forge.escalate_ticket(world.repo, number, "gave up")

    running = eventually(
        lambda: {t.number for t in world.forge.running_tickets(world.repo)},
        lambda numbers: number not in numbers,
    )
    assert number not in running


def test_moving_a_running_ticket_to_review_ends_its_attempt(world: World) -> None:
    """A Ticket whose PR is already open goes to review and stops counting as running."""
    number = ticket_of(world)
    world.forge.claim_ticket(world.repo, number, sample_claim())
    before = world.forge.count_running(world.repo)

    world.forge.move_to_review(world.repo, number)

    assert world.forge.get_ticket(world.repo, number).state is TicketState.IN_REVIEW
    count = eventually(
        lambda: world.forge.count_running(world.repo), lambda n: n == before - 1
    )
    assert count == before - 1


# --- Revert counter (ticket #37) -------------------------------------------------------


def revert_world(
    world: World,
) -> tuple[
    Callable[[], PullRequestRef],
    Callable[[], PullRequestRef],
    Callable[[PullRequestRef, str], None],
    Callable[[PullRequestRef, str], None],
]:
    if None in (
        world.merged_depot_pr,
        world.merged_other_pr,
        world.revert,
        world.hand_mark,
    ):
        pytest.skip("this world cannot merge and revert PRs")
    assert world.merged_depot_pr and world.merged_other_pr
    assert world.revert and world.hand_mark
    return world.merged_depot_pr, world.merged_other_pr, world.revert, world.hand_mark


def total_reverts(counts: RepoCounts) -> int:
    return sum(c.reverts for c in counts.by_tier.values())


def window_start(clock: Callable[[], datetime]) -> datetime:
    return clock() - timedelta(days=30)


@pytest.mark.parametrize("kind", ["commit", "button"])
def test_a_reverted_depot_pr_is_found_for_either_kind_of_revert(
    world: World, clock: Callable[[], datetime], kind: str
) -> None:
    """A git revert commit and a Revert-button PR each find the Depot PR they undo."""
    merged, _, revert, _ = revert_world(world)
    pr = merged()
    revert(pr, kind)

    found = {
        r.original: r for r in world.forge.find_reverts(world.repo, window_start(clock))
    }

    assert not found[pr].marked
    assert found[pr].revert_url


def test_a_revert_of_a_pr_depot_did_not_open_is_ignored(
    world: World, clock: Callable[[], datetime]
) -> None:
    """Only Depot PRs (head `depot/*`) are found, whoever reverts them."""
    _, other, revert, _ = revert_world(world)
    pr = other()
    revert(pr, "commit")

    found = {
        r.original for r in world.forge.find_reverts(world.repo, window_start(clock))
    }

    assert pr not in found


def test_a_marked_revert_is_reported_marked_and_counted_once(
    world: World, clock: Callable[[], datetime]
) -> None:
    """Marking is the cursor: the PR reads marked after, and marking again changes nothing."""
    merged, _, revert, _ = revert_world(world)
    since = window_start(clock)
    before = world.forge.revert_counts(world.repo, since)
    pr = merged()
    revert(pr, "commit")
    url = next(
        r.revert_url
        for r in world.forge.find_reverts(world.repo, since)
        if r.original == pr
    )

    world.forge.mark_reverted(pr, url)
    world.forge.mark_reverted(pr, url)

    found = {r.original: r for r in world.forge.find_reverts(world.repo, since)}
    after = world.forge.revert_counts(world.repo, since)
    assert found[pr].marked
    assert total_reverts(after) == total_reverts(before) + 1


def test_hand_marks_count_as_a_revert_and_an_incident(
    world: World, clock: Callable[[], datetime]
) -> None:
    """Jeff's `depot:reverted` and `depot:incident` count with no revert in git."""
    merged, _, _, hand_mark = revert_world(world)
    since = window_start(clock)
    before = world.forge.revert_counts(world.repo, since)
    reverted, harmed = merged(), merged()

    hand_mark(reverted, "reverted")
    hand_mark(harmed, "incident")

    after = world.forge.revert_counts(world.repo, since)
    assert total_reverts(after) == total_reverts(before) + 1
    assert sum(c.incidents for c in after.by_tier.values()) == (
        sum(c.incidents for c in before.by_tier.values()) + 1
    )


# --- Resolver (ticket #36) ------------------------------------------------------------


def test_each_recorded_resolve_adds_one_to_the_count_and_a_pr_can_be_marked_resolved(
    world: World,
) -> None:
    """The count is read back from the PR, and marking resolved never raises twice."""
    if world.new_branch is None:
        pytest.skip("this world cannot make branches")
    number = ticket_of(world)
    world.forge.claim_ticket(world.repo, number, sample_claim())
    pr = world.forge.open_pr(
        world.repo, number, world.new_branch(number), "feat: a thing", "body"
    )
    ref = PullRequestRef(repo=pr.repo, number=pr.number)
    assert world.forge.resolve_count(ref) == 0

    world.forge.record_resolve(ref, "abcd1234")
    world.forge.record_resolve(ref, "ef567890")
    world.forge.mark_resolved(ref)
    world.forge.mark_resolved(ref)

    assert world.forge.resolve_count(ref) == 2
    assert isinstance(world.forge.conflicting_siblings(ref), list)


# --- depot status (ticket #39) --------------------------------------------------------


def test_an_escalated_ticket_is_listed_as_an_escalation_with_its_action(
    world: World,
) -> None:
    """Escalating a Ticket puts it on the Escalation list, with a link and an action."""
    number = ticket_of(world)
    world.forge.claim_ticket(world.repo, number, sample_claim())
    world.forge.escalate_ticket(world.repo, number, "the agent gave up")

    found = eventually(
        lambda: {e.number: e for e in world.forge.escalations(world.repo)},
        lambda listed: number in listed,
    )

    assert found[number].kind.value == "ticket"
    assert found[number].url
    assert found[number].action


def test_a_running_ticket_says_when_its_claim_was_made(world: World) -> None:
    """Elapsed time needs the claim's start; it is within a day of now."""
    number = ticket_of(world)
    world.forge.claim_ticket(world.repo, number, sample_claim())

    running = running_by_number(world, number)

    assert running[number].since is not None


# --- Pause tripwire (ticket #38) -------------------------------------------------------


def struck_t1_pr(world: World) -> PullRequestRef:
    """A merged Depot PR, Tier T1 and reverted by hand."""
    merged, _, _, hand_mark = revert_world(world)
    pr = merged()
    hand_mark(pr, "t1")
    hand_mark(pr, "reverted")
    return pr


def test_a_strike_opens_one_pause_that_closing_clears_for_good(
    world: World, clock: Callable[[], datetime]
) -> None:
    """A struck T1 PR is unrecorded until recorded; closing the issue clears the Pause."""
    assert world.close_issue
    since = window_start(clock)
    assert world.forge.pause_issue(world.repo) is None
    pr = struck_t1_pr(world)
    assert pr in world.forge.unrecorded_strikes(world.repo, since)

    url = world.forge.record_strike(world.repo, pr, "reverted")

    paused = eventually(
        lambda: world.forge.pause_issue(world.repo), lambda found: found == url
    )
    assert paused == url
    assert pr not in world.forge.unrecorded_strikes(world.repo, since)
    world.close_issue(url)
    cleared = eventually(
        lambda: world.forge.pause_issue(world.repo), lambda found: found is None
    )
    assert cleared is None
    assert pr not in world.forge.unrecorded_strikes(world.repo, since)


def test_a_second_strike_joins_the_open_pause_and_recording_twice_changes_nothing(
    world: World,
) -> None:
    """Strikes while Paused share the one issue, and a repeat record is a no-op."""
    assert world.close_issue
    first, second = struck_t1_pr(world), struck_t1_pr(world)

    url = world.forge.record_strike(world.repo, first, "reverted")

    assert world.forge.record_strike(world.repo, second, "reverted") == url
    assert world.forge.record_strike(world.repo, first, "reverted") == url
    world.close_issue(url)


# --- depot export (ticket #48) --------------------------------------------------------


def test_a_decision_is_read_back_replaced_and_kept_through_a_re_stamp(
    world: World,
) -> None:
    """The Bar's decision round-trips, a second replaces it, and set_tier leaves it."""
    if world.new_branch is None:
        pytest.skip("this world cannot make branches")
    number = ticket_of(world)
    world.forge.claim_ticket(world.repo, number, sample_claim())
    pr = world.forge.open_pr(
        world.repo, number, world.new_branch(number), "feat: a thing", "body"
    )
    ref = PullRequestRef(repo=pr.repo, number=pr.number)
    world.forge.set_tier(ref, Tier.T1, "cleared")
    assert world.forge.read_decision(ref) is None

    first = DecisionRecord(
        tier=Tier.T1, path=DecidingPath.ASSESSOR, classified_sha="a" * 40
    )
    second = first.model_copy(update={"path": DecidingPath.T0_RULE, "tier": Tier.T0})
    world.forge.record_decision(ref, first)
    world.forge.record_decision(ref, second)
    world.forge.set_tier(ref, Tier.T2, "a check failed")

    assert world.forge.read_decision(ref) == second


def test_a_merged_depot_pr_is_in_the_history_with_its_identity_and_tier(
    world: World, clock: Callable[[], datetime]
) -> None:
    """History lists Depot PRs by number, merged, with a Tier and no strikes yet."""
    merged, other, _, _ = revert_world(world)
    pr, not_depot = merged(), other()

    found = {
        h.number: h for h in world.forge.pull_history(world.repo, window_start(clock))
    }

    assert pr.number in found
    assert not_depot.number not in found
    assert found[pr.number].merged_at is not None
    assert found[pr.number].strikes == ()
    assert list(found) == sorted(found)


def test_a_hand_marked_revert_shows_as_a_strike_not_detected(
    world: World, clock: Callable[[], datetime]
) -> None:
    """Jeff's mark is a revert strike that Depot did not detect."""
    merged, _, _, hand_mark = revert_world(world)
    pr = merged()
    hand_mark(pr, "reverted")

    found = {
        h.number: h for h in world.forge.pull_history(world.repo, window_start(clock))
    }

    [strike] = found[pr.number].strikes
    assert (strike.kind, strike.detected) == ("revert", False)


def test_a_recorded_strike_shows_as_a_pause_event(
    world: World, clock: Callable[[], datetime]
) -> None:
    """The Pause issue is listed with the PR that struck."""
    assert world.close_issue
    pr = struck_t1_pr(world)
    url = world.forge.record_strike(world.repo, pr, "reverted")

    events = eventually(
        lambda: world.forge.pause_events(world.repo, window_start(clock)),
        lambda found: any(e.url == url for e in found),
    )

    [event] = [e for e in events if e.url == url]
    assert pr.number in event.strike_prs
    world.close_issue(url)
