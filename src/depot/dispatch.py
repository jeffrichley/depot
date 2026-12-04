"""One Ticket's run, end to end: guard, claim, run, check, push, open the PR.

A run whose agent exited non-zero, or whose series edits CI, escalates before any push.

Core logic only. It speaks to GitHub through the `Forge` and to waystation and host git
through the `Runner`, so both are faked in its tests. A PR opens unclassified (no Tier,
nobody mentioned), the Forge's `open_pr` postcondition; the Bar (`depot.bar`) then stamps
its Tier. If the Bar cannot run the PR stays unclassified, so it cannot merge, and the
daemon's next poll runs the Bar on it.
"""

import hashlib
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path

from waystation import (
    AgentExit,
    AgentExited,
    CommandFailed,
    Errored,
    HookRaised,
    OutcomeInvalid,
    OutcomeMissing,
    Refused,
    RunConflicted,
    RunFailed,
    RunResult,
    RunSucceeded,
    TimedOut,
)
from waystation.results import Failure

from depot.assessor import RunnerAssessor
from depot.bar import run_bar
from depot.config import HostConfig, RepoConfig, parse_repo_config
from depot.forge.base import (
    AlreadyClaimedError,
    Claim,
    Forge,
    ForgeError,
    PullRequest,
    PullRequestRef,
    Scope,
    TicketState,
    Tier,
)
from depot.hoststate import HostState, ImageBroken, LimitWait
from depot.limits import LimitHit, find_limit_hit
from depot.runner.base import (
    ImageBrokenError,
    ImplementOutcome,
    ImplementReport,
    ImplementRequest,
    Runner,
    RunnerError,
    RunStarted,
    SetupFailedError,
)

ADDENDUM = Path(__file__).with_name("addendum.md")
TITLE_PATTERN = re.compile(
    r"^(feat|fix|docs|style|refactor|perf|test|build|ci|chore|revert)"
    r"(\([\w./-]+\))?!?: \S.*$"
)
TITLE_MAX = 100
TAIL_MAX = 1500
# Paths Depot's App may not push, and how much patch fits in one escalation comment.
CI_PREFIX = ".github/workflows/"
PATCH_MAX = 50_000


class RunRefusedError(Exception):
    """Depot declined to run the Ticket; nothing was claimed and no run started."""


class Outcome(StrEnum):
    """How a `run_ticket` ended."""

    PR_OPENED = "pr_opened"
    ESCALATED = "escalated"
    # The claim was given back, not escalated: a Max limit hit or a broken image.
    RELEASED = "released"


@dataclass(frozen=True)
class RunReport:
    """What a run left behind: a PR to look at, or why the Ticket went to Jeff."""

    outcome: Outcome
    detail: str
    pr: PullRequest | None = None
    run_id: str | None = None
    tier: Tier | None = None  # the Bar's verdict on `pr`


def addendum_text() -> str:
    """The versioned AFK addendum appended to every implement prompt."""
    return ADDENDUM.read_text()


def addendum_sha() -> str:
    """A short hash of the addendum, recorded in every PR body."""
    return hashlib.sha256(ADDENDUM.read_bytes()).hexdigest()[:12]


def implement_prompt(repo: str, number: int) -> str:
    """The agent's prompt: the implement skill on the Ticket, then the addendum."""
    return f"/mattpocock-skills:implement {repo}#{number}\n\n{addendum_text()}"


def conventional_title(pr_title: str, ticket_title: str) -> str:
    """The agent's title when it is a valid Conventional Commit, else `feat: <Ticket>`."""
    title = pr_title.strip()
    if "\n" not in title and len(title) <= TITLE_MAX and TITLE_PATTERN.match(title):
        return title
    return f"feat: {ticket_title.strip()}"


def pr_body(
    number: int,
    report: ImplementReport,
    result: RunSucceeded[ImplementOutcome],
) -> str:
    """The templated PR body: closes, summary, leftovers, run facts, addendum SHA."""
    usage = result.agent.usage if result.agent else None
    cost = f"${usage.cost_usd:.2f}" if usage and usage.cost_usd is not None else "n/a"
    turns = str(usage.turns) if usage and usage.turns is not None else "n/a"
    leftovers = "\n".join(f"- `{path}`" for path in report.leftovers) or "None."
    return (
        f"Closes #{number}\n\n"
        f"## Summary\n\n{result.outcome.summary}\n\n"
        f"## Left uncommitted (not in this PR)\n\n{leftovers}\n\n"
        f"## Run\n\n"
        f"- run id: `{result.run_id}`\n"
        f"- cost: {cost}\n"
        f"- turns: {turns}\n"
        f"- time: {sum(result.elapsed.values()):.0f}s\n"
        f"- addendum: `{addendum_sha()}`\n"
    )


def _tail(text: str) -> str:
    return text[-TAIL_MAX:].strip()


def describe_failure(failure: Failure) -> str:  # noqa: PLR0911 - one line per kind
    """One readable account of a failure, with output tails where it has them."""
    match failure:
        case TimedOut(bound=bound, limit=limit):
            return f"timed out: {bound} exceeded {limit:.0f}s"
        case AgentExited(exit_code=code, stdout_tail=out, stderr_tail=err):
            return (
                f"the agent exited {code}\n\nstdout tail:\n```\n{_tail(out)}\n```\n"
                f"stderr tail:\n```\n{_tail(err)}\n```"
            )
        case OutcomeMissing(stdout_tail=out):
            return f"the agent reported no outcome\n\n```\n{_tail(out)}\n```"
        case OutcomeInvalid(error=error):
            return f"the agent's outcome was invalid: {error}"
        case HookRaised(hook=hook, exception=exc):
            return f"the {hook} hook raised {type(exc).__name__}: {exc}"
        case CommandFailed(argv=argv, exit_code=code, stderr_tail=err):
            return f"{' '.join(argv)} exited {code}\n\n```\n{_tail(err)}\n```"
        case Refused(reason=reason, detail=detail):
            return f"waystation refused ({reason}): {detail}"
        case Errored(exception=exc):
            return f"unexpected error: {type(exc).__name__}: {exc}"
    return str(failure)  # pragma: no cover - the match above is exhaustive


def _repo_config(forge: Forge, repo: str) -> RepoConfig:
    text = forge.read_depot_toml(repo)
    if text is None:
        raise RunRefusedError(f"{repo} has no depot.toml on its default branch")
    return parse_repo_config(text, f"{repo} depot.toml")


def claiming_stopped(
    host_state: HostState, host_name: str, now: datetime
) -> str | None:
    """Why this host claims nothing right now, or None when it may.

    Two reasons: a Limit wait after a Max limit hit (until its reset), and the
    image-broken latch (until a `depot image build` passes its smoke check).
    """
    if (wait := host_state.limit_wait(now)) is not None:
        return f"claiming is on a Limit wait until {wait.until:%Y-%m-%d %H:%M} UTC: {wait.message}"
    if (broken := host_state.image_broken()) is not None:
        return (
            f"claiming is stopped on {host_name}: image broken ({broken.reason}); "
            "`depot image build` resumes it"
        )
    return None


def _guard(  # noqa: PLR0913 - what every refusal needs to look at
    host: HostConfig,
    forge: Forge,
    repo: str,
    number: int,
    *,
    force: bool,
    stopped: str | None,
) -> None:
    """Refuse before anything is claimed: the host, the repo, the Ticket's state, slots."""
    if stopped is not None:
        raise RunRefusedError(stopped)
    if repo not in host.repos:
        raise RunRefusedError(f"{repo} is not on the Watch list")
    ticket = forge.get_ticket(repo, number)
    if ticket.state is not TicketState.UNCLAIMED:
        raise RunRefusedError(f"{repo}#{number} is already {ticket.state.value}")
    if (pr := forge.find_open_pr(repo, number)) is not None:
        raise RunRefusedError(f"{repo}#{number} already has an open PR: {pr.url}")
    if (
        not force
        and sum(forge.count_running(r) for r in host.repos) >= host.max_concurrency
    ):
        raise RunRefusedError(
            f"all {host.max_concurrency} slots are running Tickets (use --force)"
        )


def run_ticket(  # noqa: PLR0913 - the injected pieces of one run
    *,
    host: HostConfig,
    forge: Forge,
    runner: Runner,
    repo: str,
    number: int,
    host_name: str,
    host_state: HostState,
    clock: Callable[[], datetime],
    force: bool = False,
) -> RunReport:
    """Take one Ticket to an open PR, or escalate it.

    Raises:
        RunRefusedError: Not run, and not touched: claiming stopped on this host (a
            Limit wait or a broken image), unwatched repo, Ticket already claimed or
            with an open PR, no free slot, nothing to run on, or someone else won the
            claim.
        ConfigError: The repo's `depot.toml` is invalid.
    """
    stopped = claiming_stopped(host_state, host_name, clock())
    _guard(host, forge, repo, number, force=force, stopped=stopped)
    config = _repo_config(forge, repo)
    gate = forge.verify_gate_config(repo)  # before any claim, as the daemon does
    if not gate.ok:
        raise RunRefusedError(
            f"{repo} Gate config is unsound: {'; '.join(gate.problems)}"
        )
    ticket = forge.get_ticket(repo, number)

    def on_start(started: RunStarted) -> None:
        forge.claim_ticket(
            repo,
            number,
            Claim(
                host=host_name,
                run_id=started.run_id,
                image_tag=started.image.tag,
                image_id=started.image.image_id,
                claude_code_version=started.image.claude_code_version,
                plugin_version=started.image.plugin_version,
                body_hash=ticket.body_hash,
                last_comment_id=ticket.last_comment_id,
            ),
        )

    request = ImplementRequest(
        repo=repo,
        number=number,
        prompt=implement_prompt(repo, number),
        setup=config.setup,
        sandbox_token=forge.sandbox_token(repo),
        fetch_url=forge.remote_url(repo, Scope.READ),
        image_pin=host.image_pin,
        agent_wall=host.agent_wall,
        agent_silence=host.agent_silence,
        on_start=on_start,
    )
    try:
        report = runner.implement(request)
    except RunnerError as error:
        raise RunRefusedError(str(error)) from error
    attempt = _Attempt(
        forge,
        runner,
        repo,
        number,
        ticket.title,
        config,
        host_name,
        host_state,
        clock,
        host,
    )
    return attempt.settle(report)


@dataclass(frozen=True)
class _Attempt:
    """The pieces `run_ticket` hands to the code that settles a finished run."""

    forge: Forge
    runner: Runner
    repo: str
    number: int
    ticket_title: str
    config: RepoConfig  # from the default branch, never the PR's branch
    host_name: str
    host_state: HostState
    clock: Callable[[], datetime]
    host: HostConfig  # the Assessor's model, image pin and timeouts

    def escalate(self, reason: str, run_id: str) -> RunReport:
        self.forge.escalate_ticket(self.repo, self.number, reason)
        return RunReport(Outcome.ESCALATED, reason, run_id=run_id)

    def release(self, reason: str, run_id: str) -> RunReport:
        """Give the claim back without escalating: the Ticket is in line again."""
        self.forge.release_ticket(self.repo, self.number, reason)
        return RunReport(Outcome.RELEASED, reason, run_id=run_id)

    def push(self, run_id: str) -> None:
        branch = self.forge.attempt_branch(self.number, run_id)
        url = self.forge.remote_url(self.repo, Scope.WRITE)
        self.runner.push(self.repo, run_id, url, branch)

    def settle(self, report: ImplementReport) -> RunReport:
        """Turn a finished run into a PR, an escalation, or a refusal."""
        result: RunResult[ImplementOutcome] = report.result
        run_id = result.run_id
        match result:
            case RunFailed():
                return self._failed(result, report.limit_message)
            case RunConflicted(preserved=preserved):
                return self.escalate(
                    "the run's landing conflicted, which should be impossible (a "
                    f"Depot bug); its work is preserved: {self._preserve(result)}",
                    run_id,
                )
            case RunSucceeded(agent=AgentExit(exit_code=code) as agent) if code != 0:
                return self.escalate(self._abnormal_exit(result, agent), run_id)
            case RunSucceeded(series=series, preserved=preserved) if (
                series is None or series.commits == 0 or preserved is None
            ):
                return self.escalate(
                    f"the agent made no commits. Its summary: {result.outcome.summary}",
                    run_id,
                )
            case RunSucceeded():
                return self._open_pr(report, result)
        raise AssertionError("unreachable")  # pragma: no cover

    def _abnormal_exit(
        self, result: RunSucceeded[ImplementOutcome], agent: AgentExit
    ) -> str:
        """Why a run whose agent did not exit 0 is no success, with its summary.

        Waystation returns the Outcome of an agent it stopped after the Outcome came in
        (exit -1, `hanging`), as when the CLI waits on a background task. The Outcome is
        still the agent's own word, and may say the work is unfinished.
        """
        how = " (stopped by waystation after it reported)" if agent.hanging else ""
        kept = (
            f"; its work is on {result.preserved} in the host clone"
            if (result.preserved)
            else ""
        )
        return (
            f"the agent exited {agent.exit_code}{how}, so the run is not a success and "
            f"opens no PR{kept}. Its summary: {result.outcome.summary}"
        )

    def _limit_hit(self, failure: Failure, seen: str | None) -> LimitHit | None:
        """A limit hit the output hook saw, else one in the agent's failure tails."""
        if seen is None and not isinstance(failure, AgentExited | OutcomeMissing):
            return None
        return find_limit_hit(seen or describe_failure(failure), self.clock())

    def _failed(self, result: RunFailed, limit_message: str | None) -> RunReport:
        run_id, failure = result.run_id, result.failure
        if (hit := self._limit_hit(failure, limit_message)) is not None:
            self.host_state.start_limit_wait(LimitWait(hit.resumes_at, hit.message))
            return self.release(
                f"hit the Claude Max limit ({hit.kind}), so Depot waits until "
                f"{hit.resumes_at:%Y-%m-%d %H:%M} UTC before claiming again",
                run_id,
            )
        if isinstance(failure, HookRaised):
            match failure.exception:
                case AlreadyClaimedError() as lost:
                    raise RunRefusedError(str(lost)) from lost
                case ImageBrokenError() as broken:
                    self.host_state.set_image_broken(
                        ImageBroken(str(broken), self.clock())
                    )
                    report = self.release(
                        f"the sandbox image is broken on {self.host_name} ({broken}); "
                        "Depot stopped claiming there until it is rebuilt",
                        run_id,
                    )
                    self.forge.notify_owner(
                        self.repo,
                        self.number,
                        f"Depot stopped claiming on `{self.host_name}` because the "
                        f"sandbox image is broken:\n\n{broken}\n\n"
                        "`depot image build` resumes claiming.",
                    )
                    return report
                case ForgeError() as refused:
                    # The claim could not be written (labelling failed): Depot's own
                    # trouble, not the Ticket's, so it goes back in line.
                    return self.release(
                        f"the claim could not be recorded: {refused}", run_id
                    )
                case SetupFailedError() as failed:
                    return self.escalate(f"setup failed: {failed}", run_id)
        reason = f"the run failed at stage {result.stage}: {describe_failure(failure)}"
        return self.escalate(reason, run_id)

    def _preserve(self, result: RunConflicted[ImplementOutcome]) -> str:
        """Push a conflicted run's series so it is not lost; say where it is."""
        if result.preserved is None:
            return "no branch (the series was empty)"
        try:
            self.push(result.run_id)
        except RunnerError as error:
            return f"{result.preserved} in the host clone (pushing it failed: {error})"
        return f"`{self.forge.attempt_branch(self.number, result.run_id)}`"

    def _ci_escalation(self, result: RunSucceeded[ImplementOutcome]) -> str | None:
        """The reason to escalate instead of pushing, when the series edits CI.

        Depot's App has no `workflows` permission, on purpose: an agent must not edit CI
        to make itself pass. So such a series is never pushed; Jeff gets the files and
        the patch to apply by hand.
        """
        base = result.base_sha
        if base is None:
            return "the run has no base commit, so its series cannot be checked for CI edits"
        changes = self.runner.series_changes(self.repo, result.run_id, base)
        ci = [p for p in changes.paths if p.startswith(CI_PREFIX)]
        if not ci:
            return None
        patch = changes.patch
        cut = ""
        if len(patch) > PATCH_MAX:
            patch, cut = patch[:PATCH_MAX], "\n(truncated)"
        files = ", ".join(f"`{p}`" for p in ci)
        return (
            f"This change touches CI ({files}), which Depot's App may not push; apply "
            f"the patch by hand. The full series is on `{result.preserved}` in the "
            f"host clone.\n\n<details><summary>patch</summary>\n\n~~~~~diff\n{patch}"
            f"{cut}\n~~~~~\n\n</details>"
        )

    def _open_pr(
        self, report: ImplementReport, result: RunSucceeded[ImplementOutcome]
    ) -> RunReport:
        branch = self.forge.attempt_branch(self.number, result.run_id)
        try:
            if (reason := self._ci_escalation(result)) is not None:
                return self.escalate(reason, result.run_id)
            self.push(result.run_id)
            pr = self.forge.open_pr(
                self.repo,
                self.number,
                branch,
                conventional_title(result.outcome.pr_title, self.ticket_title),
                pr_body(self.number, report, result),
            )
        except (RunnerError, ForgeError) as error:
            return self.escalate(
                f"the run succeeded but opening its PR failed: {error}. Its work is "
                f"on {result.preserved} in the host clone.",
                result.run_id,
            )
        return RunReport(
            Outcome.PR_OPENED, pr.url, pr=pr, run_id=result.run_id, tier=self._bar(pr)
        )

    def _bar(self, pr: PullRequest) -> Tier | None:
        """Sort the PR; if the Bar cannot run it stays unclassified, so unmergeable."""
        try:
            ref = PullRequestRef(repo=pr.repo, number=pr.number)
            assessor = RunnerAssessor(self.forge, self.runner, self.host, self.number)
            return run_bar(self.forge, ref, self.number, self.config, assessor).tier
        except ForgeError:
            return None
