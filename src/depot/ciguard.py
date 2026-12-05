"""The two guards a finished run passes before any push: a clean exit, and no CI edits.

Shared by a Ticket run (`depot.dispatch`) and a Resolver run (`depot.resolver`). Depot's
App has no `workflows` permission, on purpose: an agent must not edit CI to make itself
pass. So a series that edits `.github/workflows/**` is never pushed; Jeff gets the files
and the patch to apply by hand. A patch too big for one comment is saved whole as a file
on the host, and the comment carries its head and that path.
"""

from waystation import AgentExit

from depot.runner.base import Runner

CI_PREFIX = ".github/workflows/"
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


def ci_escalation(
    runner: Runner, repo: str, run_id: str, base_sha: str | None, preserved: str | None
) -> str | None:
    """The reason to escalate instead of pushing when the series edits CI, else None."""
    if base_sha is None:
        return (
            "the run has no base commit, so its series cannot be checked for CI edits"
        )
    changes = runner.series_changes(repo, run_id, base_sha)
    ci = [p for p in changes.paths if p.startswith(CI_PREFIX)]
    if not ci:
        return None
    patch = changes.patch
    cut = ""
    if len(patch) > PATCH_MAX:
        saved = runner.save_patch(repo, run_id, patch)
        patch = patch[:PATCH_MAX]
        cut = f"\n(cut here; the full patch is the file `{saved}` on the host)"
    files = ", ".join(f"`{p}`" for p in ci)
    return (
        f"This change touches CI ({files}), which Depot's App may not push; apply "
        f"the patch by hand. The full series is on `{preserved}` in the host "
        f"clone.\n\n<details><summary>patch</summary>\n\n~~~~~diff\n{patch}"
        f"{cut}\n~~~~~\n\n</details>"
    )
