"""`WaystationRunner`: the real Runner, over waystation's Flow and the host clone.

Salvage is off, so work the agent left uncommitted is discarded; the paths are read in
`on_agent_end` and reported instead. The implement run is `integrate(None)`: waystation
keeps the series on `waystation/<run_id>` in the host clone and Depot pushes it.
"""

import asyncio
import contextlib
import json
import logging
import os
import re
import shutil
import tempfile
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from waystation import (
    AgentExit,
    ClaudeCode,
    DockerSandbox,
    Flow,
    PreflightError,
    RunContext,
    SandboxBackend,
    StageError,
    Timeouts,
)
from waystation.agents.protocol import AgentLine, AgentProvider

from depot import image as sandbox_image
from depot.forge.base import PullRequestDiff, Token
from depot.image import Image
from depot.limits import LimitWatch
from depot.runner import hostgit
from depot.runner.base import (
    REQUIRED_PLUGIN,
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
    resolve_branch,
)
from depot.verdict import Verdict

log = logging.getLogger(__name__)

# Bounds so a hung docker or git cannot hold a slot forever; the agent's come from host
# config.
STAGE_TIMEOUT = 600.0
TEARDOWN_TIMEOUT = 120.0
# `git status --porcelain` lines are two status letters and a space, then the path.
PORCELAIN_PREFIX = 3
# Run ids come out of claim comments on GitHub, so one is checked before it names a
# container filter or a path glob.
RUN_ID = re.compile(r"^[0-9a-f]{4,32}$")


def state_root() -> Path:
    """Where host clones live: under Depot's XDG state home."""
    state = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(state) / "depot" / "clones"


def transcripts_dir(root: Path, repo: str) -> Path:
    """Where `repo`'s run transcripts live on the host."""
    owner, name = repo.split("/")
    return root / ".transcripts" / owner / name


class Transcript:
    """One run's raw agent lines, appended to a file as they stream.

    Each line is flushed as it arrives so a killed run leaves its record. A write that
    fails is logged and never stops the run: the transcript is a record, not the work.
    """

    def __init__(self, directory: Path, suffix: str) -> None:
        """Keep lines under `directory` as `<run_id><suffix>.jsonl`."""
        self._directory = directory
        self._suffix = suffix

    def see(self, ctx: RunContext, line: AgentLine) -> None:
        """Append a stdout line of the agent's stream-json, as the agent printed it."""
        if line.stream != "stdout":
            return
        path = self._directory / f"{ctx.run_id}{self._suffix}.jsonl"
        try:
            self._directory.mkdir(parents=True, exist_ok=True)
            with path.open("a") as out:
                out.write(line.raw.rstrip("\n") + "\n")
        except OSError as error:
            log.warning("could not write the transcript %s: %s", path, error)


def check_init_line(raw: str) -> str | None:
    """Why an agent output line is a bad init line, or None if fine or not one."""
    try:
        line = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if (
        not isinstance(line, dict)
        or line.get("type") != "system"
        or line.get("subtype") != "init"
    ):
        return None
    names = [p.get("name") for p in line.get("plugins", [])]
    if REQUIRED_PLUGIN not in names:
        return f"init line does not list {REQUIRED_PLUGIN}"
    if line.get("plugin_errors"):
        return f"init line shows plugin_errors: {line['plugin_errors']}"
    return None


def init_model(raw: str) -> str | None:
    """The model an init line says is running, or None for any other line."""
    try:
        line = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if (
        isinstance(line, dict)
        and line.get("type") == "system"
        and line.get("subtype") == "init"
        and isinstance(line.get("model"), str)
    ):
        return str(line["model"])
    return None


def leftover_paths(porcelain: str) -> tuple[str, ...]:
    """The paths in `git status --porcelain` output."""
    return tuple(
        line[PORCELAIN_PREFIX:]
        for line in porcelain.splitlines()
        if len(line) > PORCELAIN_PREFIX
    )


# Read-only by Claude Code's own rules, on top of the container and the read token: only
# the read tools exist, `dontAsk` denies whatever is not pre-approved, and the editing
# and web tools are removed. Bash is limited to read-only git and listing commands, and
# never `git log` or `git show`: the Assessor must not see commit messages.
ASSESSOR_ARGS = (
    "--tools",
    "Read,Grep,Glob,Bash",
    "--allowedTools",
    "Read",
    "Grep",
    "Glob",
    "Bash(git diff *)",
    "Bash(git status *)",
    "Bash(cat *)",
    "Bash(ls *)",
    "--disallowedTools",
    "Edit",
    "Write",
    "NotebookEdit",
    "WebFetch",
    "WebSearch",
)


def assessor_agent(model: str) -> AgentProvider:
    """The read-only Claude Code the Assessor runs as."""
    return ClaudeCode(model=model, permission_mode="dontAsk", args=ASSESSOR_ARGS)


def _default_sandbox(image: Image, token: Token) -> SandboxBackend:
    # `gh` in the image reads GH_TOKEN. Only the read-only token goes in.
    return DockerSandbox(
        f"{sandbox_image.REPOSITORY}:{image.tag}", env={"GH_TOKEN": token.value}
    )


def _default_image(pin: str | None) -> Image:
    sandbox_image.prepare_docker_env()
    try:
        return sandbox_image.select_image(sandbox_image.list_images(), pin)
    except sandbox_image.ImageError as error:
        raise RunnerError(str(error)) from error


class WaystationRunner:
    """Runs agents through waystation. Agent, sandbox and image are injectable for tests."""

    def __init__(
        self,
        *,
        root: Path | None = None,
        agent: AgentProvider | None = None,
        sandbox: Callable[[Image, Token], SandboxBackend] = _default_sandbox,
        choose_image: Callable[[str | None], Image] = _default_image,
        assessor: Callable[[str], AgentProvider] = assessor_agent,
    ) -> None:
        """Wire the clone root, the agent provider, the sandbox and image choice."""
        self._root = root or state_root()
        self._agent = agent or ClaudeCode()
        self._sandbox = sandbox
        self._choose_image = choose_image
        self._assessor = assessor

    def implement(self, request: ImplementRequest) -> ImplementReport:
        """Fetch the base, run the agent in a sandbox, and report the result."""
        image = self._choose_image(request.image_pin)
        clone = hostgit.ensure_clone(self._root, request.repo)
        base = hostgit.fetch_default_branch(clone, request.fetch_url)
        leftovers: list[str] = []
        limit_watch = LimitWatch()

        def on_start(ctx: RunContext) -> None:
            request.on_start(RunStarted(run_id=ctx.run_id, image=image))

        async def setup(ctx: RunContext) -> None:
            if request.setup is None:
                return
            done = await ctx.sandbox.exec(["sh", "-c", request.setup])
            if done.exit_code != 0:
                tail = (done.stderr or done.stdout)[-1000:]
                raise SetupFailedError(
                    f"`{request.setup}` exited {done.exit_code}: {tail}"
                )

        transcript = Transcript(transcripts_dir(self._root, request.repo), "")

        def skill_check(ctx: RunContext, line: AgentLine) -> None:
            transcript.see(ctx, line)
            limit_watch.see(line.raw)
            problem = check_init_line(line.raw)
            if problem is not None:
                raise ImageBrokenError(problem)

        async def record_leftovers(ctx: RunContext, _exit: AgentExit) -> None:
            done = await ctx.sandbox.exec(["git", "status", "--porcelain"])
            if done.exit_code == 0:
                leftovers.extend(leftover_paths(done.stdout))

        flow = Flow(
            clone,
            agent=self._agent,
            sandbox=self._sandbox(image, request.sandbox_token),
            base=base,
            salvage=False,
            timeouts=Timeouts(
                workspace=STAGE_TIMEOUT,
                sandbox=STAGE_TIMEOUT,
                agent_silence=request.agent_silence,
                agent_wall=request.agent_wall,
                collect=STAGE_TIMEOUT,
                integrate=STAGE_TIMEOUT,
                teardown=TEARDOWN_TIMEOUT,
            ),
        )
        spec = (
            flow.run(request.prompt, outcome=ImplementOutcome)
            .integrate(None)
            .on_run_start(on_start)
            .on_sandbox_ready(setup)
            .on_agent_output(skill_check)
            .on_agent_end(record_leftovers)
        )
        try:
            result = asyncio.run(spec.perform())
        except PreflightError as error:
            raise RunnerError(f"preflight failed: {error}") from error
        return ImplementReport(
            result=result,
            leftovers=tuple(leftovers),
            limit_message=limit_watch.message,
        )

    def assess(self, request: AssessRequest) -> AssessReport:
        """Run the read-only Assessor in a fresh sandbox on a checkout of the PR head."""
        image = self._choose_image(request.image_pin)
        clone = hostgit.ensure_clone(self._root, request.repo)
        if request.branch is not None:
            hostgit.fetch_branch_head(
                clone, request.fetch_url, request.branch, request.head_sha
            )
        elif request.pr_number is not None:
            hostgit.fetch_pull_head(
                clone, request.fetch_url, request.pr_number, request.head_sha
            )
        else:
            raise RunnerError("an Assessor run needs a PR number or a branch")
        models: list[str] = []

        transcript = Transcript(transcripts_dir(self._root, request.repo), ".assessor")

        def see_model(ctx: RunContext, line: AgentLine) -> None:
            transcript.see(ctx, line)
            if (model := init_model(line.raw)) is not None:
                models.append(model)

        flow = Flow(
            clone,
            agent=self._assessor(request.model),
            sandbox=self._sandbox(image, request.sandbox_token),
            base=request.head_sha,
            salvage=False,
            timeouts=Timeouts(
                workspace=STAGE_TIMEOUT,
                sandbox=STAGE_TIMEOUT,
                agent_silence=request.agent_silence,
                agent_wall=request.agent_wall,
                collect=STAGE_TIMEOUT,
                teardown=TEARDOWN_TIMEOUT,
            ),
        )
        spec = flow.run(request.prompt, outcome=Verdict).on_agent_output(see_model)
        try:
            result = asyncio.run(spec.perform())
        except PreflightError as error:
            raise RunnerError(f"preflight failed: {error}") from error
        return AssessReport(result=result, model=models[0] if models else None)

    def resolve(self, request: ResolveRequest) -> ResolveReport:
        """Replay the PR's commits onto the newest base; the series is preserved, not landed.

        Like `implement`, the run is `integrate(None)`: the series stays on
        `waystation/<run_id>` for `force_push`. The PR's head travels in as an extra ref.
        """
        image = self._choose_image(request.image_pin)
        clone = hostgit.ensure_clone(self._root, request.repo)
        base = hostgit.fetch_default_branch(clone, request.fetch_url)
        branch = resolve_branch(request.pr_number)
        hostgit.save_pull_head(
            clone, request.fetch_url, request.pr_number, request.head_sha, branch
        )
        leftovers: list[str] = []
        limit_watch = LimitWatch()

        def on_start(ctx: RunContext) -> None:
            request.on_start(RunStarted(run_id=ctx.run_id, image=image))

        async def setup(ctx: RunContext) -> None:
            if request.setup is None:
                return
            done = await ctx.sandbox.exec(["sh", "-c", request.setup])
            if done.exit_code != 0:
                tail = (done.stderr or done.stdout)[-1000:]
                raise SetupFailedError(
                    f"`{request.setup}` exited {done.exit_code}: {tail}"
                )

        transcript = Transcript(transcripts_dir(self._root, request.repo), "")

        def watch_limit(ctx: RunContext, line: AgentLine) -> None:
            transcript.see(ctx, line)
            limit_watch.see(line.raw)

        async def record_leftovers(ctx: RunContext, _exit: AgentExit) -> None:
            done = await ctx.sandbox.exec(["git", "status", "--porcelain"])
            if done.exit_code == 0:
                leftovers.extend(leftover_paths(done.stdout))

        flow = Flow(
            clone,
            agent=self._agent,
            sandbox=self._sandbox(image, request.sandbox_token),
            base=base,
            salvage=False,
            timeouts=Timeouts(
                workspace=STAGE_TIMEOUT,
                sandbox=STAGE_TIMEOUT,
                agent_silence=request.agent_silence,
                agent_wall=request.agent_wall,
                collect=STAGE_TIMEOUT,
                integrate=STAGE_TIMEOUT,
                teardown=TEARDOWN_TIMEOUT,
            ),
        )
        spec = (
            flow.run(request.prompt, outcome=ResolveOutcome)
            .extra_refs(branch)
            .integrate(None)
            .on_run_start(on_start)
            .on_sandbox_ready(setup)
            .on_agent_output(watch_limit)
            .on_agent_end(record_leftovers)
        )
        try:
            result = asyncio.run(spec.perform())
        except PreflightError as error:
            raise RunnerError(f"preflight failed: {error}") from error
        finally:
            with contextlib.suppress(RunnerError):
                hostgit.drop_branch(clone, branch)
        return ResolveReport(
            result=result,
            leftovers=tuple(leftovers),
            limit_message=limit_watch.message,
        )

    def check_image(self, image_pin: str | None) -> None:
        """Raise `RunnerError` when no image can be chosen."""
        self._choose_image(image_pin)

    def reap(self, run_id: str) -> Reaped:
        """Remove `run_id`'s container and temp workspace, and no one else's."""
        if not RUN_ID.fullmatch(run_id):
            raise RunnerError(f"not a run id: {run_id!r}")
        sandbox_image.prepare_docker_env()
        try:
            containers = asyncio.run(DockerSandbox.reap(run_id))
        except StageError as error:
            raise RunnerError(f"could not reap run {run_id}: {error}") from error
        workspaces = 0
        for path in Path(tempfile.gettempdir()).glob(f"waystation-{run_id}-*"):
            if path.is_dir():
                shutil.rmtree(path, ignore_errors=True)
                workspaces += 1
        return Reaped(containers=containers, workspaces=workspaces)

    def push(
        self, repo: str, run_id: str, url: str, branch: str, *, keep: bool = False
    ) -> str:
        """Rebase the run's preserved branch onto the default branch, push it, drop it."""
        return hostgit.push_run(
            hostgit.clone_path(self._root, repo), url, run_id, branch, keep=keep
        )

    def delete_branch(self, repo: str, url: str, branch: str) -> None:
        """Delete `branch` on the remote."""
        hostgit.delete_remote_branch(hostgit.clone_path(self._root, repo), url, branch)

    def branch_diff(
        self, repo: str, url: str, branch: str, head_sha: str
    ) -> PullRequestDiff:
        """The pushed branch's diff against the default branch."""
        return hostgit.branch_diff(
            hostgit.clone_path(self._root, repo), url, branch, head_sha
        )

    def drop_series(self, repo: str, run_id: str) -> None:
        """Drop the run's preserved branch from the host clone."""
        hostgit.drop_series(hostgit.clone_path(self._root, repo), run_id)

    def series_changes(self, repo: str, run_id: str, base_sha: str) -> SeriesChanges:
        """Read the paths and the patch of the run's preserved series."""
        return hostgit.series_changes(
            hostgit.clone_path(self._root, repo), run_id, base_sha
        )

    def save_patch(self, repo: str, run_id: str, patch: str) -> str:
        """Write `patch` to `<root>/.patches/<owner>/<name>/<run_id>.patch`."""
        owner, name = repo.split("/")
        path = self._root / ".patches" / owner / name / f"{run_id}.patch"
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(patch)
        except OSError as error:
            raise RunnerError(f"the patch could not be saved: {error}") from error
        return str(path)

    def transcript_path(self, repo: str, run_id: str, *, assessor: bool = False) -> str:
        """Where the run's raw transcript is (or will be) on this host."""
        suffix = ".assessor" if assessor else ""
        return str(transcripts_dir(self._root, repo) / f"{run_id}{suffix}.jsonl")

    def prune_transcripts(self, before: datetime) -> int:
        """Delete transcripts last written before `before`; return the count.

        Raises:
            RunnerError: A transcript could not be listed or deleted.
        """
        cutoff = before.timestamp()
        removed = 0
        failures: list[str] = []
        for path in (self._root / ".transcripts").glob("*/*/*.jsonl"):
            try:
                if path.stat().st_mtime < cutoff:
                    path.unlink()
                    removed += 1
            except OSError as error:  # one bad file never stops the rest
                failures.append(f"{path}: {error}")
        if failures:
            raise RunnerError(
                f"{len(failures)} transcripts could not be pruned: {failures[0]}"
            )
        return removed

    def force_push(
        self, repo: str, run_id: str, url: str, branch: str, expect_sha: str
    ) -> str:
        """Rebase, then force-push the run's branch over `branch`, leased to `expect_sha`."""
        return hostgit.force_push_run(
            hostgit.clone_path(self._root, repo), url, run_id, branch, expect_sha
        )
