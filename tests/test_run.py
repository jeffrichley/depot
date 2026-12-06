"""`depot run`: a Ticket to an open PR, through FakeForge and FakeRunner only.

Tests assert the facts Depot leaves behind (claims, PRs, escalations, what the Runner
was handed), never label strings or call order.
"""

from collections.abc import Callable
from datetime import datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner
from waystation import TimedOut

from depot.dispatch import addendum_sha, addendum_text
from depot.forge.base import TicketState
from dispatch_world import REPO, TICKET, World, make_world


@pytest.fixture
def world(cli: CliRunner, clock: Callable[[], datetime], tmp_path: Path) -> World:
    return make_world(cli, clock, tmp_path)


def test_a_ticket_becomes_a_pr_with_the_ticket_in_review(world: World) -> None:
    """A successful run opens one PR and moves the Ticket to review."""
    world.runner.script_success(commits=2)

    code, output = world.run()

    assert code == 0
    [pr] = world.forge.pull_requests()
    assert pr.url in output
    assert world.state() is TicketState.IN_REVIEW


def test_the_pr_is_pushed_under_the_ticket_and_run_branch(world: World) -> None:
    """The host pushes the run's series as depot/<n>-<run_id>, and the PR is that branch."""
    world.runner.script_success()

    world.run()

    [pr] = world.forge.pull_requests()
    [push] = world.runner.pushes
    assert push.branch == pr.branch == f"depot/5-{push.run_id}"


def test_the_bar_gives_the_pr_a_tier_before_the_run_ends(world: World) -> None:
    """A run with nothing to judge by (no files) ends with the PR escalated as T2."""
    world.runner.script_success()

    world.run()

    [pr] = world.forge.pull_requests()
    assert world.forge.pr_escalated(pr)


def test_the_claim_records_host_run_image_versions_and_ticket_facts(
    world: World,
) -> None:
    """The claim written at run start names everything the spec lists."""
    world.forge.add_issue(
        REPO, 5, title="Add the widget", body="Build a widget.", last_comment_id="77"
    )
    world.runner.script_success()

    world.run()

    claim = world.forge.claim_of(REPO, 5)
    assert claim is not None
    ticket = world.forge.get_ticket(REPO, 5)
    image = world.runner.image
    assert (claim.host, claim.run_id) == ("test-host", world.runner.pushes[0].run_id)
    assert (claim.image_tag, claim.image_id) == (image.tag, image.image_id)
    assert claim.claude_code_version == image.claude_code_version
    assert claim.plugin_version == image.plugin_version
    assert claim.body_hash == ticket.body_hash
    assert claim.last_comment_id == "77"


def test_the_prompt_is_the_implement_skill_then_the_addendum(world: World) -> None:
    """The agent is prompted with the qualified skill on the Ticket, then the addendum."""
    world.runner.script_success()

    world.run()

    prompt = world.runner.requests[0].prompt
    assert prompt.startswith(f"/mattpocock-skills:implement {TICKET}\n")
    assert addendum_text() in prompt
    assert "code-review" not in addendum_text()  # implement runs its own review


def test_the_repos_setup_command_is_handed_to_the_runner(world: World) -> None:
    """`setup` from depot.toml reaches the run, to be executed once the sandbox is up."""
    world.runner.script_success()

    world.run()

    assert world.runner.requests[0].setup == "uv sync"


def minted_by_value(world: World) -> dict[str, dict[str, str]]:
    return {t.value: dict(t.permissions) for t in world.forge.minted_tokens}


def test_the_sandbox_gets_only_the_read_only_token(world: World) -> None:
    """Every credential in the run's request is the read-only kind."""
    world.runner.script_success()

    world.run()

    request = world.runner.requests[0]
    minted = minted_by_value(world)
    fetch_token = request.fetch_url.split("@")[0].rsplit(":", 1)[1]
    for token in (request.sandbox_token.value, fetch_token):
        permissions = {k: v for k, v in minted[token].items() if k != "metadata"}
        assert permissions == {"issues": "read", "contents": "read"}


def test_the_host_pushes_with_the_write_token(world: World) -> None:
    """The write credential is used by the host's push."""
    world.runner.script_success()

    world.run()

    [push] = world.runner.pushes
    token = push.url.split("@")[0].rsplit(":", 1)[1]
    assert minted_by_value(world)[token]["contents"] == "write"


def test_a_second_run_on_a_claimed_ticket_refuses(world: World) -> None:
    """Running a Ticket twice runs it once: the second finds it claimed."""
    world.runner.script_success()
    world.run()

    code, output = world.run()

    assert code == 1
    assert "refused" in output
    assert len(world.runner.requests) == 1


def test_a_ticket_with_an_open_depot_pr_refuses(world: World) -> None:
    """An open `depot/5-*` PR blocks a rerun even if the Ticket reads unclaimed."""
    world.forge.add_open_pr(REPO, "depot/5-oldrun01")

    code, output = world.run()

    assert code == 1
    assert "open PR" in output
    assert world.runner.requests == []


def test_losing_the_claim_race_refuses_and_leaves_the_ticket_alone(
    world: World,
) -> None:
    """If another host wins the claim, no PR is opened and no escalation is made."""
    world.runner.script_success()
    world.forge.lose_next_claim(REPO, 5)

    code, _ = world.run()

    assert code == 1
    assert world.forge.pull_requests() == []
    assert world.forge.escalation_reason(REPO, 5) is None


def test_a_full_house_refuses_and_force_skips_only_that_check(world: World) -> None:
    """With every slot running, a run refuses; --force runs it anyway."""
    world.forge.add_issue(REPO, 1, state=TicketState.RUNNING)
    world.forge.add_issue(REPO, 2, state=TicketState.RUNNING)

    code, _ = world.run()
    assert code == 1
    assert world.runner.requests == []

    world.runner.script_success()
    code, _ = world.run("--force")
    assert code == 0


def test_force_does_not_skip_the_claimed_guard(world: World) -> None:
    """--force skips the slot check only."""
    world.forge.add_issue(REPO, 5, state=TicketState.RUNNING)

    code, _ = world.run("--force")

    assert code == 1
    assert world.runner.requests == []


def test_a_repo_off_the_watch_list_is_refused(world: World) -> None:
    """Depot never touches a repo that is not on the Watch list."""
    world.forge.add_repo("jeffrichley/other", depot_toml="")
    world.forge.add_issue("jeffrichley/other", 1)

    code, _ = world.run(ticket="jeffrichley/other#1")

    assert code == 1
    assert world.runner.requests == []


def test_a_repo_without_depot_toml_is_refused(world: World) -> None:
    """No depot.toml on the default branch means work Depot cannot gate: refused."""
    world.forge.add_repo(REPO)  # installed, no depot.toml
    world.forge.add_issue(REPO, 5)

    code, _ = world.run()

    assert code == 1
    assert world.runner.requests == []


def test_a_repo_with_an_unsound_gate_is_refused_before_any_claim(
    world: World,
) -> None:
    """`depot run` verifies the Gate like the daemon does, so nothing is claimed."""
    world.forge.add_repo(
        REPO, depot_toml='setup = "uv sync"\n', gate_problems=("strict is off",)
    )
    world.forge.add_issue(REPO, 5)

    code, output = world.run()

    assert code == 1
    assert "strict is off" in output
    assert world.runner.requests == []
    assert world.forge.get_ticket(REPO, 5).state is TicketState.UNCLAIMED


def test_an_invalid_depot_toml_exits_two(world: World) -> None:
    """An invalid config is exit 2, the convention for config errors."""
    world.forge.add_repo(REPO, depot_toml="bogus_key = 1\n")
    world.forge.add_issue(REPO, 5)

    code, _ = world.run()

    assert code == 2
    assert world.runner.requests == []


def test_a_malformed_ticket_argument_exits_two(world: World) -> None:
    """The argument must be owner/repo#number."""
    code, _ = world.run(ticket="not-a-ticket")

    assert code == 2


def test_no_image_means_nothing_is_claimed(world: World) -> None:
    """When the Runner cannot start at all, the Ticket stays unclaimed."""
    world.runner.script_unavailable("no depot-sandbox image on this host")

    code, output = world.run()

    assert code == 1
    assert "no depot-sandbox image" in output
    assert world.state() is TicketState.UNCLAIMED


def test_uncommitted_leftovers_are_listed_in_the_pr_body(world: World) -> None:
    """Paths the agent left uncommitted are listed, never part of the PR."""
    world.runner.script_success(leftovers=("uv.lock", "pkg/__pycache__/a.pyc"))

    world.run()

    [pr] = world.forge.pull_requests()
    body = world.forge.pr_body(pr)
    assert "uv.lock" in body
    assert "pkg/__pycache__/a.pyc" in body


def test_the_pr_body_follows_the_template(world: World) -> None:
    """Closes line, summary, run id, cost, turns, time and the addendum SHA."""
    world.runner.script_success(
        summary="Added the widget.", cost_usd=0.25, turns=7, elapsed=90.0
    )

    world.run()

    [pr] = world.forge.pull_requests()
    body = world.forge.pr_body(pr)
    assert body.startswith("Closes #5\n")
    assert "Added the widget." in body
    assert f"`{world.runner.pushes[0].run_id}`" in body
    assert "$0.25" in body
    assert "7" in body
    assert "90s" in body
    assert addendum_sha() in body


@pytest.mark.parametrize(
    ("agent_title", "expected"),
    [
        ("fix: handle the empty case", "fix: handle the empty case"),
        ("refactor(core)!: drop the shim", "refactor(core)!: drop the shim"),
        ("Added the widget", "feat: Add the widget"),
        ("feat:no space", "feat: Add the widget"),
        ("feat: two\nlines", "feat: Add the widget"),
        ("", "feat: Add the widget"),
    ],
)
def test_the_pr_title_is_the_agents_if_conventional_else_the_tickets(
    world: World, agent_title: str, expected: str
) -> None:
    """A valid Conventional Commit title is kept; anything else falls back."""
    world.runner.script_success(pr_title=agent_title)

    world.run()

    [pr] = world.forge.pull_requests()
    assert world.forge.pr_title(pr) == expected


def test_a_run_with_zero_commits_escalates_with_the_summary_and_opens_no_pr(
    world: World,
) -> None:
    """Nothing shipped: the Ticket goes to Jeff with the agent's summary."""
    world.runner.script_success(commits=0, summary="done upstream")

    code, _ = world.run()

    assert code == 1
    assert world.forge.pull_requests() == []
    assert world.state() is TicketState.NEEDS_JEFF
    assert "done upstream" in (world.forge.escalation_reason(REPO, 5) or "")
    assert world.runner.pushes == []


def test_a_failed_run_escalates_naming_the_stage_and_output_tail(
    world: World,
) -> None:
    """A failure escalates the Ticket with where it failed and what the agent said."""
    world.runner.script_failure("agent")

    code, _ = world.run()

    reason = world.forge.escalation_reason(REPO, 5) or ""
    assert code == 1
    assert world.state() is TicketState.NEEDS_JEFF
    assert "agent" in reason
    assert "err tail" in reason
    assert world.forge.pull_requests() == []


def test_a_timeout_escalates_naming_the_bound(world: World) -> None:
    """A timed-out run is escalated with the bound that ran out."""
    world.runner.script_failure(
        "agent", TimedOut(bound="agent_wall", limit=2700, elapsed=2701)
    )

    world.run()

    assert "agent_wall" in (world.forge.escalation_reason(REPO, 5) or "")


def test_a_failing_setup_escalates_and_opens_no_pr(world: World) -> None:
    """A setup command that fails in the sandbox escalates the Ticket."""
    world.runner.script_setup_failure()

    world.run()

    assert world.state() is TicketState.NEEDS_JEFF
    assert "setup" in (world.forge.escalation_reason(REPO, 5) or "")
    assert world.forge.pull_requests() == []


def test_a_conflicted_run_pushes_the_preserved_work_and_escalates(
    world: World,
) -> None:
    """A conflict (a Depot bug) never loses work: the series is pushed and linked."""
    world.runner.script_conflict()

    world.run()

    [push] = world.runner.pushes
    assert world.state() is TicketState.NEEDS_JEFF
    assert push.branch in (world.forge.escalation_reason(REPO, 5) or "")
    assert world.forge.pull_requests() == []


def test_an_agent_that_exits_non_zero_after_a_commit_escalates_naming_the_exit_code(
    world: World,
) -> None:
    """Exit -1 (killed after reporting) is not success: no push, no PR, the summary kept."""
    world.runner.script_success(
        commits=1,
        summary="the pandas run was still going when I stopped",
        agent_exit_code=-1,
    )

    code, _ = world.run()

    reason = world.forge.escalation_reason(REPO, 5) or ""
    assert code == 1
    assert world.state() is TicketState.NEEDS_JEFF
    assert "-1" in reason
    assert "still going when I stopped" in reason
    assert world.forge.pull_requests() == []
    assert world.runner.pushes == []


def test_a_push_github_refuses_for_workflows_escalates_with_the_files_and_patch(
    world: World,
) -> None:
    """The App lacks `workflows`: the old fallback hands Jeff the files and the patch."""
    world.runner.script_push_refused_for_workflows()
    world.runner.script_success(
        changed=("src/app.py", ".github/workflows/ci.yml", ".github/workflows/x/y.yaml")
    )

    code, _ = world.run()

    reason = world.forge.escalation_reason(REPO, 5) or ""
    assert code == 1
    assert world.state() is TicketState.NEEDS_JEFF
    assert ".github/workflows/ci.yml" in reason
    assert ".github/workflows/x/y.yaml" in reason
    assert "+++ b/.github/workflows/ci.yml" in reason
    assert "git push failed" not in reason
    assert world.forge.pull_requests() == []
    assert world.runner.pushes == []
    assert (
        world.runner.assess_requests == []
    )  # nothing was pushed, so nothing to review


def test_a_series_outside_ci_still_opens_its_pr(world: World) -> None:
    """Paths that merely resemble workflow files do not trigger the CI escalation."""
    world.runner.script_success(changed=("docs/.github/workflows.md", "src/a.py"))

    world.run()

    assert len(world.forge.pull_requests()) == 1


def test_a_patch_too_big_for_a_comment_is_cut_and_attached_whole_as_a_file(
    world: World,
) -> None:
    """A huge patch is cut in the comment; the full patch is saved and its path named."""
    world.runner.script_push_refused_for_workflows()
    world.runner.script_success(
        changed=(".github/workflows/ci.yml",), patch_lines=20_000
    )

    world.run()

    reason = world.forge.escalation_reason(REPO, 5) or ""
    assert len(reason) < 70_000
    assert "waystation/run00001" in reason
    assert "/host/patches/run00001.patch" in reason
    saved = world.runner.saved_patches["run00001"]
    assert "+line 19999" in saved
    assert "+line 19999" not in reason


def test_the_pr_body_run_section_names_the_transcript(world: World) -> None:
    """Jeff can find the agent's full transcript from the PR."""
    world.run()

    [pr] = world.forge.pull_requests()
    run_id = world.runner.pushes[0].run_id
    assert world.runner.transcript_path(REPO, run_id) in world.forge.pr_body(pr)


def test_an_escalation_names_the_transcript(world: World) -> None:
    """A failed run's escalation says where the agent's transcript is."""
    world.runner.script_failure("agent")

    world.run()

    reason = world.forge.escalation_reason(REPO, 5) or ""
    claim = world.forge.read_claim(REPO, 5)
    assert claim is not None
    run_id = claim.run_id
    assert world.runner.transcript_path(REPO, run_id) in reason
