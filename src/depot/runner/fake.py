"""`FakeRunner`: scripted run results for every core test, no Docker or git."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime

from waystation import (
    AgentExit,
    AgentExited,
    AgentUsage,
    RunConflicted,
    RunFailed,
    RunSucceeded,
    Series,
    Stage,
)
from waystation.results import Conflict, Failure, HookRaised, IntegrationReport

from depot.forge.base import FileChange, PullRequestDiff
from depot.image import Image
from depot.runner.base import (
    AssessReport,
    AssessRequest,
    ImageBrokenError,
    ImplementOutcome,
    ImplementReport,
    ImplementRequest,
    Reaped,
    ResolveOutcome,
    ResolveReport,
    ResolveRequest,
    RunnerError,
    RunStarted,
    SeriesChanges,
    SetupFailedError,
    WorkflowsRefusedError,
)
from depot.verdict import Verdict

# Waystation's exit code for an agent it stopped after the Outcome came in.
HANGING_EXIT = -1

FAKE_IMAGE = Image(
    tag="fakeimage123",
    image_id="sha256:fake",
    created="2026-12-03T00:00:00Z",
    claude_code_version="2.1.0",
    plugin_version="1.3.2",
)


@dataclass(frozen=True)
class Push:
    """A push the runner was asked to make."""

    repo: str
    run_id: str
    url: str
    branch: str
    keep: bool = False  # the host ref stays, as for a series still to be reviewed


@dataclass(frozen=True)
class ForcePush:
    """A force-push the runner was asked to make."""

    repo: str
    run_id: str
    url: str
    branch: str
    expect_sha: str


@dataclass
class _ScriptedResolve:
    """One scripted Resolver run: its result, and what its force-push does."""

    build: Callable[[str], ResolveReport]
    head: str
    lands: Callable[[], None] | None


@dataclass
class FakeRunner:
    """Plays back the next scripted result; records what it was asked."""

    image: Image = FAKE_IMAGE
    requests: list[ImplementRequest] = field(default_factory=list)
    pushes: list[Push] = field(default_factory=list)
    reaped: list[str] = field(default_factory=list)
    _script: list[Callable[[str], ImplementReport]] = field(default_factory=list)
    assess_requests: list[AssessRequest] = field(default_factory=list)
    _assess_script: list[Callable[[AssessRequest], AssessReport]] = field(
        default_factory=list
    )
    resolve_requests: list[ResolveRequest] = field(default_factory=list)
    resolve_run_ids: list[str] = field(default_factory=list)
    force_pushes: list[ForcePush] = field(default_factory=list)
    _resolve_script: list[_ScriptedResolve] = field(default_factory=list)
    _resolve_heads: dict[str, _ScriptedResolve] = field(default_factory=dict)
    _resolve_unavailable: str | None = None
    _changes: dict[str, SeriesChanges] = field(default_factory=dict)
    saved_patches: dict[str, str] = field(default_factory=dict)  # run id -> patch
    deleted_branches: list[str] = field(default_factory=list)
    dropped_series: list[str] = field(default_factory=list)  # run ids
    _pushed: dict[str, str] = field(default_factory=dict)  # branch -> run id
    _refuse_workflows: bool = False
    _delete_failure: str | None = None
    _unavailable: str | None = None
    _assess_unavailable: str | None = None
    _runs: int = 0
    prunes: list[datetime] = field(default_factory=list)
    _prune_failure: str | None = None

    # --- Scripting ---

    def script_success(  # noqa: PLR0913 - one knob per fact a test may care about
        self,
        *,
        commits: int = 1,
        pr_title: str = "feat: scripted change",
        summary: str = "Did the work.",
        leftovers: tuple[str, ...] = (),
        cost_usd: float = 0.25,
        turns: int = 7,
        elapsed: float = 90.0,
        agent_exit_code: int = 0,
        changed: tuple[str, ...] = ("src/app.py",),
        patch_lines: int = 3,
    ) -> None:
        """The next run succeeds with `commits` commits (none means nothing shipped).

        A non-zero `agent_exit_code` is waystation's own success-with-an-exit: -1 marks
        an agent stopped after it reported its Outcome (`hanging`).
        """

        def build(run_id: str) -> ImplementReport:
            self._changes[run_id] = SeriesChanges(
                paths=changed, patch=_patch(changed, patch_lines)
            )
            result = RunSucceeded(
                run_id=run_id,
                name=None,
                base_sha="b" * 40,
                elapsed={"agent": elapsed},
                agent=_agent_exit(elapsed, cost_usd, turns, agent_exit_code),
                series=Series(commits=commits, salvaged=False),
                preserved=f"waystation/{run_id}" if commits else None,
                outcome=ImplementOutcome(pr_title=pr_title, summary=summary),
            )
            return ImplementReport(result=result, leftovers=leftovers)

        self._script.append(build)

    def script_failure(
        self, stage: Stage = "agent", failure: Failure | None = None
    ) -> None:
        """The next run fails at `stage` (the agent exiting non-zero by default)."""
        what = failure or AgentExited(
            exit_code=1, stdout_tail="out tail", stderr_tail="err tail"
        )
        self._script.append(
            lambda run_id: ImplementReport(result=_failed(run_id, stage, what))
        )

    def script_conflict(self) -> None:
        """The next run's landing conflicts (impossible by design; a Depot bug)."""

        def build(run_id: str) -> ImplementReport:
            report = IntegrationReport(
                strategy="Integration",
                target="main",
                mechanism="apply",
                target_before="b" * 40,
                target_after=None,
                landed=(),
                conflict=Conflict(paths=("a.py",)),
            )
            return ImplementReport(
                result=RunConflicted(
                    run_id=run_id,
                    name=None,
                    base_sha="b" * 40,
                    elapsed={},
                    agent=None,
                    series=Series(commits=1, salvaged=False),
                    preserved=f"waystation/{run_id}",
                    outcome=ImplementOutcome(pr_title="feat: x", summary="s"),
                    report=report,
                )
            )

        self._script.append(build)

    def script_limit_hit(self, message: str, *, seen_in_output: bool = True) -> None:
        """The next run dies on a Max limit hit, `message` being what Claude printed.

        By default the runner's output hook saw it; with `seen_in_output=False` only the
        failure's stdout tail holds it, as when the hook missed the line.
        """
        tail = message if not seen_in_output else "earlier output"
        failure = AgentExited(exit_code=1, stdout_tail=tail, stderr_tail="")
        seen = message if seen_in_output else None
        self._script.append(
            lambda run_id: ImplementReport(
                result=_failed(run_id, "agent", failure), limit_message=seen
            )
        )

    def script_image_broken(self) -> None:
        """The next run's init line lacks the plugin: the skill check aborts it."""
        self.script_failure(
            "agent",
            HookRaised(
                hook="agent_output",
                function="skill_check",
                exception=ImageBrokenError("init line does not list mattpocock-skills"),
            ),
        )

    def script_setup_failure(self) -> None:
        """The next run's `setup` command fails in the sandbox."""
        self.script_failure(
            "sandbox",
            HookRaised(
                hook="sandbox_ready",
                function="setup",
                exception=SetupFailedError("setup exited 1: no such file"),
            ),
        )

    def script_push_refused_for_workflows(self) -> None:
        """Every push is refused as GitHub refuses an App without `workflows`."""
        self._refuse_workflows = True

    def script_delete_failure(self, message: str) -> None:
        """Every branch delete fails with `message`."""
        self._delete_failure = message

    def script_unavailable(self, message: str) -> None:
        """Every run fails to start at all, as with no image on the host."""
        self._unavailable = message

    def script_prune_failure(self, message: str) -> None:
        """Pruning transcripts fails with `message`."""
        self._prune_failure = message

    # --- Scripting the Assessor ---

    def script_verdict(
        self,
        overrides: Mapping[str, object] | None = None,
        *,
        head_sha: str | None = None,
        commits: int = 0,
    ) -> None:
        """The next Assessor run reports a clean T1 verdict, with `overrides` applied.

        `head_sha` defaults to the head the run was asked about; `commits` above zero
        has the (read-only) agent leave commits behind anyway.
        """

        def build(request: AssessRequest) -> AssessReport:
            verdict = Verdict.model_validate(
                {
                    "ticket_match": "full",
                    "scope_creep": "none",
                    "test_integrity": "clean",
                    "test_adequacy": "adequate",
                    "risk_flags": (),
                    "complexity": "low",
                    "findings": (),
                    "escalate": False,
                    "head_sha": head_sha or request.head_sha,
                    "summary": "Looks right.",
                    **(overrides or {}),
                }
            )
            result = RunSucceeded(
                run_id="assess00001",
                name=None,
                base_sha=request.head_sha,
                elapsed={"agent": 30.0},
                agent=_agent_exit(30.0, 0.5, 4),
                series=Series(commits=commits, salvaged=False),
                preserved=None,
                outcome=verdict,
            )
            return AssessReport(result=result, model=request.model)

        self._assess_script.append(build)

    def script_assess_failure(
        self, stage: Stage = "agent", failure: Failure | None = None
    ) -> None:
        """The next Assessor run fails at `stage` (the agent exiting non-zero by default)."""
        what = failure or AgentExited(exit_code=1, stdout_tail="", stderr_tail="boom")
        self._assess_script.append(
            lambda request: AssessReport(  # noqa: ARG005 - the script ignores the request
                result=_failed("assess00001", stage, what)
            )
        )

    def script_assess_crash(self, error: Exception) -> None:
        """The next Assessor run raises `error`, as a bug in the layers below would."""

        def build(request: AssessRequest) -> AssessReport:  # noqa: ARG001 - the script ignores the request
            raise error

        self._assess_script.append(build)

    def script_assess_unavailable(self, message: str) -> None:
        """Every Assessor run fails to start at all; implement runs are unaffected."""
        self._assess_unavailable = message

    # --- Scripting the Resolver ---

    def script_resolve(  # noqa: PLR0913 - one knob per fact a test may care about
        self,
        *,
        commits: int = 1,
        head: str = "resolved-head",
        lands: Callable[[], None] | None = None,
        summary: str = "Resolved the conflicts.",
        agent_exit_code: int = 0,
        changed: tuple[str, ...] = ("src/app.py",),
        patch_lines: int = 3,
    ) -> None:
        """The next Resolver run succeeds with `commits` commits (none means no series).

        Its force-push calls `lands` (the test's stand-in for GitHub seeing the new
        branch) and reports `head` as the pushed tip.
        """

        def build(run_id: str) -> ResolveReport:
            self._changes[run_id] = SeriesChanges(
                paths=changed, patch=_patch(changed, patch_lines)
            )
            result = RunSucceeded(
                run_id=run_id,
                name=None,
                base_sha="b" * 40,
                elapsed={"agent": 60.0},
                agent=_agent_exit(60.0, 0.4, 5, agent_exit_code),
                series=Series(commits=commits, salvaged=False),
                preserved=f"waystation/{run_id}" if commits else None,
                outcome=ResolveOutcome(summary=summary),
            )
            return ResolveReport(result=result)

        self._resolve_script.append(_ScriptedResolve(build, head, lands))

    def script_resolve_failure(
        self, stage: Stage = "agent", failure: Failure | None = None
    ) -> None:
        """The next Resolver run fails at `stage` (the agent exiting non-zero by default)."""
        what = failure or AgentExited(exit_code=1, stdout_tail="", stderr_tail="boom")
        self._resolve_script.append(
            _ScriptedResolve(
                lambda run_id: ResolveReport(result=_failed(run_id, stage, what)),
                "",
                None,
            )
        )

    def script_resolve_unavailable(self, message: str) -> None:
        """Every Resolver run fails to start at all; other runs are unaffected."""
        self._resolve_unavailable = message

    # --- The Runner seam ---

    def implement(self, request: ImplementRequest) -> ImplementReport:
        """Call `on_start` as waystation's run-start hook would, then play the script."""
        self.requests.append(request)
        if self._unavailable is not None:
            raise RunnerError(self._unavailable)
        self._runs += 1
        run_id = f"run{self._runs:05d}"
        try:
            request.on_start(RunStarted(run_id=run_id, image=self.image))
        except Exception as exc:
            hook = HookRaised(hook="run_start", function="on_start", exception=exc)
            return ImplementReport(result=_failed(run_id, "workspace", hook))
        build = self._script.pop(0) if self._script else None
        if build is None:
            self.script_success()
            build = self._script.pop(0)
        return build(run_id)

    def assess(self, request: AssessRequest) -> AssessReport:
        """Play back the next scripted Assessor run; with none scripted, it fails."""
        self.assess_requests.append(request)
        if self._assess_unavailable is not None:
            raise RunnerError(self._assess_unavailable)
        if not self._assess_script:
            self.script_assess_failure()
        return self._assess_script.pop(0)(request)

    def resolve(self, request: ResolveRequest) -> ResolveReport:
        """Call `on_start` as the run-start hook would, then play the next Resolver run."""
        self.resolve_requests.append(request)
        if self._resolve_unavailable is not None:
            raise RunnerError(self._resolve_unavailable)
        self._runs += 1
        run_id = f"res{self._runs:05d}"
        self.resolve_run_ids.append(run_id)
        try:
            request.on_start(RunStarted(run_id=run_id, image=self.image))
        except Exception as exc:
            hook = HookRaised(hook="run_start", function="on_start", exception=exc)
            return ResolveReport(result=_failed(run_id, "workspace", hook))
        if not self._resolve_script:
            self.script_resolve()
        scripted = self._resolve_script.pop(0)
        self._resolve_heads[run_id] = scripted
        return scripted.build(run_id)

    def force_push(
        self, repo: str, run_id: str, url: str, branch: str, expect_sha: str
    ) -> str:
        """Record the push, let the scripted run land it, and return its pushed head."""
        self.force_pushes.append(ForcePush(repo, run_id, url, branch, expect_sha))
        scripted = self._resolve_heads[run_id]
        if scripted.lands is not None:
            scripted.lands()
        return scripted.head

    def check_image(self, image_pin: str | None) -> None:  # noqa: ARG002
        """Fail as `implement` would when there is no image."""
        if self._unavailable is not None:
            raise RunnerError(self._unavailable)

    def reap(self, run_id: str) -> Reaped:
        """Record which run id was reaped."""
        self.reaped.append(run_id)
        return Reaped(containers=0, workspaces=0)

    def series_changes(
        self,
        repo: str,  # noqa: ARG002 - one fake clone
        run_id: str,
        base_sha: str,  # noqa: ARG002 - the script holds the changes
    ) -> SeriesChanges:
        """Return the scripted run's changes."""
        return self._changes[run_id]

    def save_patch(
        self,
        repo: str,  # noqa: ARG002 - one fake host
        run_id: str,
        patch: str,
    ) -> str:
        """Keep the whole patch, as the real one writes a file; return its path."""
        self.saved_patches[run_id] = patch
        return f"/host/patches/{run_id}.patch"

    def transcript_path(
        self,
        repo: str,  # noqa: ARG002 - one fake host
        run_id: str,
        *,
        assessor: bool = False,
    ) -> str:
        """Where the real runner would keep the run's transcript."""
        return f"/host/transcripts/{run_id}{'.assessor' if assessor else ''}.jsonl"

    def prune_transcripts(self, before: datetime) -> int:
        """Record the prune, or fail it."""
        self.prunes.append(before)
        if self._prune_failure is not None:
            raise RunnerError(self._prune_failure)
        return 0

    def push(
        self, repo: str, run_id: str, url: str, branch: str, *, keep: bool = False
    ) -> str:
        """Record the push, or refuse it for workflows; return the pushed tip."""
        if self._refuse_workflows:
            raise WorkflowsRefusedError(f"GitHub refused the push of `{branch}`")
        self.pushes.append(Push(repo, run_id, url, branch, keep))
        self._pushed[branch] = run_id
        return f"tip-{run_id}"

    def delete_branch(self, repo: str, url: str, branch: str) -> None:  # noqa: ARG002 - one fake remote
        """Record the delete, or fail it."""
        if self._delete_failure is not None:
            raise RunnerError(self._delete_failure)
        self.deleted_branches.append(branch)

    def branch_diff(
        self,
        repo: str,  # noqa: ARG002 - one fake clone
        url: str,  # noqa: ARG002 - one fake remote
        branch: str,
        head_sha: str,
    ) -> PullRequestDiff:
        """The pushed series' scripted changes, as a diff."""
        changes = self._changes[self._pushed[branch]]
        return PullRequestDiff(
            head_sha=head_sha,
            files=tuple(
                FileChange(path=p, additions=3, patch=_patch((p,), 3))
                for p in changes.paths
            ),
        )

    def drop_series(self, repo: str, run_id: str) -> None:  # noqa: ARG002 - one fake clone
        """Record the drop."""
        self.dropped_series.append(run_id)


def _patch(paths: tuple[str, ...], filler_lines: int) -> str:
    """A diff-shaped patch touching `paths`, padded with `filler_lines` added lines."""
    body = "".join(f"+line {n}\n" for n in range(filler_lines))
    return "".join(
        f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -0,0 +1 @@\n{body}"
        for path in paths
    )


def _agent_exit(
    elapsed: float, cost_usd: float, turns: int, exit_code: int = 0
) -> AgentExit:
    return AgentExit(
        exit_code=exit_code,
        elapsed=elapsed,
        hanging=exit_code == HANGING_EXIT,
        usage=AgentUsage(
            input_tokens=1, output_tokens=1, cost_usd=cost_usd, turns=turns
        ),
    )


def _failed(run_id: str, stage: Stage, failure: Failure) -> RunFailed:
    return RunFailed(
        run_id=run_id,
        name=None,
        base_sha=None,
        elapsed={},
        agent=None,
        series=None,
        preserved=None,
        stage=stage,
        failure=failure,
    )
