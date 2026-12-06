"""The `Runner` seam: Depot's one door to waystation and to host git.

Core code hands a Runner a request and gets back waystation's own result types
(`RunSucceeded`, `RunConflicted`, `RunFailed`) plus what Depot's hooks saw, so it never
touches Docker, Claude Code or git itself. `FakeRunner` scripts those results for every
core test; `WaystationRunner` is the real one.
"""

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol

from pydantic import BaseModel
from waystation import RunResult

from depot.forge.base import PullRequestDiff, Token
from depot.image import Image
from depot.verdict import Verdict

# The init line must list this plugin, with no plugin errors.
REQUIRED_PLUGIN = "mattpocock-skills"


class ImplementOutcome(BaseModel):
    """What the implementing agent reports back: the PR's title and a summary."""

    pr_title: str
    summary: str


def resolve_branch(pr_number: int) -> str:
    """The host branch a Resolver run finds the PR's commits on, in its workspace too."""
    return f"depot-resolve/{pr_number}"


class RunnerError(Exception):
    """The Runner could not start a run at all (no image, preflight failed).

    Nothing ran, so nothing was claimed: the caller refuses and leaves the Ticket be.
    """


class WorkflowsRefusedError(RunnerError):
    """GitHub refused a push because of `.github/workflows` files, even after a rebase.

    Depot's App lacks the `workflows` permission (or the default branch keeps moving its
    workflows). The series is still on its host branch, so the caller hands it over.
    """


class ImageBrokenError(Exception):
    """The sandbox image's init line is missing the plugin or shows plugin errors."""


class SetupFailedError(Exception):
    """The repo's `setup` command exited non-zero inside the sandbox."""


@dataclass(frozen=True)
class SeriesChanges:
    """What a run's preserved series changed: the paths, and the series as one patch."""

    paths: tuple[str, ...]
    patch: str


@dataclass(frozen=True)
class RunStarted:
    """Handed to `ImplementRequest.on_start` as the run begins, before any sandbox."""

    run_id: str
    image: Image


@dataclass(frozen=True)
class ImplementRequest:
    """One implement run. Holds only the read-only sandbox token, never a write one.

    `on_start` is called with the run id and the chosen image before the workspace or
    sandbox exists; raising from it aborts the run (the claim is written there).
    """

    repo: str
    number: int
    prompt: str
    setup: str | None
    sandbox_token: Token
    fetch_url: str = field(repr=False)
    image_pin: str | None
    agent_wall: int
    agent_silence: int
    on_start: Callable[[RunStarted], None]


@dataclass(frozen=True)
class ImplementReport:
    """The run's result plus what Depot's hooks saw.

    `leftovers` are paths left uncommitted. `limit_message` is a Max limit-hit message
    seen in the agent's raw output, kept because waystation's failure tails are short.
    """

    result: RunResult[ImplementOutcome]
    leftovers: tuple[str, ...] = ()
    limit_message: str | None = None


@dataclass(frozen=True)
class AssessRequest:
    """One Assessor run: a fresh read-only session on a checkout of a head commit.

    The head is a PR's (`pr_number`) or, before any PR exists, a pushed branch's
    (`branch`); exactly one of the two is set.
    """

    repo: str
    pr_number: int | None
    head_sha: str
    prompt: str
    model: str
    sandbox_token: Token
    fetch_url: str = field(repr=False)
    image_pin: str | None
    agent_wall: int
    agent_silence: int
    branch: str | None = None


@dataclass(frozen=True)
class AssessReport:
    """The Assessor run's result; its outcome is the agent's `Verdict`."""

    result: RunResult[Verdict]
    model: str | None = None  # the model the init line says actually ran


class ResolveOutcome(BaseModel):
    """What the Resolver agent reports back: how it settled each conflict."""

    summary: str


@dataclass(frozen=True)
class ResolveRequest:
    """One Resolver run: the PR's commits replayed onto the newest base.

    The run starts at the base's tip with the PR's head as an extra ref, so the agent
    cherry-picks `{base}..{branch}` into a linear series. `on_start` is called with the
    run id before any sandbox exists (the resolver comment is written there); raising
    from it aborts the run.
    """

    repo: str
    pr_number: int
    head_sha: str  # the PR head the run replays; any other head refuses to run
    prompt: str
    setup: str | None
    sandbox_token: Token
    fetch_url: str = field(repr=False)
    image_pin: str | None
    agent_wall: int
    agent_silence: int
    on_start: Callable[[RunStarted], None]


@dataclass(frozen=True)
class ResolveReport:
    """The Resolver run's result plus what Depot's hooks saw, as for `ImplementReport`."""

    result: RunResult[ResolveOutcome]
    leftovers: tuple[str, ...] = ()
    limit_message: str | None = None


@dataclass(frozen=True)
class Reaped:
    """What `Runner.reap` removed for one run id."""

    containers: int
    workspaces: int


class Runner(Protocol):
    """Runs agents in sandboxes and does plain git on the host clone."""

    def implement(self, request: ImplementRequest) -> ImplementReport:
        """Run the implement agent on a Ticket and report how it went.

        Raises:
            RunnerError: Nothing could start (no image, preflight failed).
        """
        ...

    def push(
        self, repo: str, run_id: str, url: str, branch: str, *, keep: bool = False
    ) -> str:
        """Rebase the run's series onto `url`'s default branch, push it to `branch`.

        Returns the pushed tip's SHA. The host ref is dropped afterwards unless `keep`:
        a series still to be reviewed stays in the host clone.

        Raises:
            WorkflowsRefusedError: GitHub refused it over workflow files after a rebase
                and one retry.
            RunnerError: The series conflicts with the default branch, or the push failed.
        """
        ...

    def delete_branch(self, repo: str, url: str, branch: str) -> None:
        """Delete `branch` on the remote; the host clone's series is untouched.

        Raises:
            RunnerError: The delete failed.
        """
        ...

    def branch_diff(
        self, repo: str, url: str, branch: str, head_sha: str
    ) -> PullRequestDiff:
        """The pushed `branch`'s diff against the default branch, as a PR would show it.

        Raises:
            RunnerError: The branch is not exactly `head_sha`, or git failed.
        """
        ...

    def drop_series(self, repo: str, run_id: str) -> None:
        """Drop the run's series ref from the host clone, once nothing needs it."""
        ...

    def series_changes(self, repo: str, run_id: str, base_sha: str) -> SeriesChanges:
        """Read what the run's preserved series changed since `base_sha`.

        Raises:
            RunnerError: The series could not be read.
        """
        ...

    def save_patch(self, repo: str, run_id: str, patch: str) -> str:
        """Save `patch` whole as a file on the host; return its path.

        For a patch too big for one comment: the comment points at the file.

        Raises:
            RunnerError: The file could not be written.
        """
        ...

    def transcript_path(self, repo: str, run_id: str, *, assessor: bool = False) -> str:
        """Where the run's raw agent transcript is kept on the host.

        The Assessor's runs keep theirs beside it, with `assessor` set.
        """
        ...

    def prune_transcripts(self, before: datetime) -> int:
        """Delete transcripts last written before `before`; return how many.

        Raises:
            RunnerError: One could not be listed or deleted.
        """
        ...

    def check_image(self, image_pin: str | None) -> None:
        """Say the sandbox image a run would use is on this host.

        Raises:
            RunnerError: There is none; the message says how to build one.
        """
        ...

    def reap(self, run_id: str) -> Reaped:
        """Remove the sandbox container and temp workspace of exactly `run_id`.

        Never touches another run's: the caller names only run ids from its own claims.
        """
        ...

    def assess(self, request: AssessRequest) -> AssessReport:
        """Run the read-only Assessor on the PR's head and report its verdict.

        Raises:
            RunnerError: Nothing could start (no image, the head is not fetchable).
        """
        ...

    def resolve(self, request: ResolveRequest) -> ResolveReport:
        """Replay a PR's commits onto the newest base in a sandbox and report how it went.

        Raises:
            RunnerError: Nothing could start (no image, the head is not fetchable, or
                it is not exactly `request.head_sha`).
        """
        ...

    def force_push(
        self, repo: str, run_id: str, url: str, branch: str, expect_sha: str
    ) -> str:
        """Force-push the run's series to `branch`, only if it still sits at `expect_sha`.

        The series is first rebased onto the default branch, as `push` does. Returns the
        pushed (rebased) head's SHA and drops the local ref.

        Raises:
            RunnerError: As `push`, or `branch` moved since `expect_sha`.
        """
        ...
