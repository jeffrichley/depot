"""What a finished run passes before any push: a clean exit, and a look at CI edits.

Shared by a Ticket run (`depot.dispatch`) and a Resolver run (`depot.resolver`). A series
that edits `.github/workflows/**` or `.github/actions/**` is not refused: it is pushed to a branch with no PR
(GitHub runs a branch's workflows only for a PR, a push to main, a schedule or a
dispatch), and the Assessor reviews it there (`depot.cireview`) before any workflow runs.
This module holds what both need: spotting CI edits, and the hand-over of the files and
the patch to Jeff when the change is flagged, cannot be judged, or GitHub refuses the
push (Depot's App lacks the `workflows` permission). A patch too big for one comment is
saved whole as a file on the host, and the comment carries its head and that path.
"""

from dataclasses import dataclass

from waystation import AgentExit

from depot.forge.base import PullRequestDiff
from depot.runner.base import Runner, RunnerError

# What runs with a PR's own version the moment the PR opens: workflows, and the local
# composite actions they reach with `uses: ./.github/actions/x`.
CI_PREFIXES = (".github/workflows/", ".github/actions/")
# How much of a patch goes into one comment; the rest is in the saved file.
PATCH_MAX = 50_000


def abnormal_exit(agent: AgentExit, summary: str, preserved: str | None) -> str:
    """Why a run whose agent did not exit 0 is no success, with the agent's summary.

    Waystation returns the Outcome of an agent it stopped after the Outcome came in
    (exit -1, `hanging`), as when the CLI waits on a background task. The Outcome is
    still the agent's own word, and may say the work is unfinished.
    """
    how = " (stopped by waystation after it reported)" if agent.hanging else ""
    kept = f"; its work is on {preserved} in the host clone" if preserved else ""
    return (
        f"the agent exited {agent.exit_code}{how}, so the run is not a success{kept}. "
        f"Its summary: {summary}"
    )


def touches_ci(diff: PullRequestDiff) -> bool:
    """Whether the diff adds, edits, renames or removes a workflow or local action file."""
    return any(
        p.startswith(CI_PREFIXES)
        for change in diff.files
        for p in (change.path, change.previous_path)
        if p is not None
    )


@dataclass(frozen=True)
class CiEdit:
    """A run's series that edits CI workflows or local actions: what it changed, and how to hand it over."""

    runner: Runner
    repo: str
    run_id: str
    base_sha: str
    preserved: str | None  # where the series is kept in the host clone
    paths: tuple[str, ...]  # the CI files

    def hand_over(self, why: str) -> str:
        """The escalation for a change Jeff must apply by hand: `why`, files, the patch."""
        patch = self.runner.series_changes(self.repo, self.run_id, self.base_sha).patch
        cut = ""
        if len(patch) > PATCH_MAX:
            saved = self.runner.save_patch(self.repo, self.run_id, patch)
            patch = patch[:PATCH_MAX]
            cut = f"\n(cut here; the full patch is the file `{saved}` on the host)"
        files = ", ".join(f"`{p}`" for p in self.paths)
        return (
            f"{why} It touches CI ({files}); apply the patch by hand. The full series "
            f"is on `{self.preserved}` in the host clone.\n\n<details><summary>patch"
            f"</summary>\n\n~~~~~diff\n{patch}{cut}\n~~~~~\n\n</details>"
        )


def ci_edit(
    runner: Runner, repo: str, run_id: str, base_sha: str | None, preserved: str | None
) -> CiEdit | None:
    """The run's CI edits, or None when its series touches no workflow file.

    Raises:
        RunnerError: There is no base commit, or the series could not be read: what it
            changes is unknown, so it must not be pushed.
    """
    if base_sha is None:
        raise RunnerError(
            "the run has no base commit, so its series cannot be checked for CI edits"
        )
    changes = runner.series_changes(repo, run_id, base_sha)
    paths = tuple(p for p in changes.paths if p.startswith(CI_PREFIXES))
    return CiEdit(runner, repo, run_id, base_sha, preserved, paths) if paths else None
