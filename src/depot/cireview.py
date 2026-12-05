"""The review of a workflow change, before any workflow runs.

GitHub runs a PR's edited workflows the moment the PR opens (and on every later push to
it), before anyone has looked. But a branch with no PR runs nothing: every watched repo's
workflows trigger on `pull_request`, a push to main, a schedule or a dispatch. So a
series that edits `.github/workflows/**` or `.github/actions/**` is pushed to a branch with no PR, and the
Assessor judges it there (`RunnerAssessor.review_ci`, the Playbook's CI integrity check).

Cleared: the caller opens the PR (a Ticket run) or force-pushes the PR's branch (a
Resolver run), and the Bar tiers it as usual. Not cleared, or not judgeable: the branch
is deleted, and the caller escalates with the reasons and the patch. If GitHub refuses
the push for workflows (the App lacks the `workflows` permission) the same hand-over
happens without a review: the old fallback.
"""

import logging

from depot.assessor import RunnerAssessor
from depot.ciguard import CiEdit
from depot.config import HostConfig
from depot.forge.base import Forge, Scope
from depot.runner.base import Runner, RunnerError, WorkflowsRefusedError

log = logging.getLogger("depot.cireview")


def review_branch(pr_number: int, run_id: str) -> str:
    """The throwaway branch a Resolver's workflow change is reviewed on.

    It is not `depot/<n>-...`, so no Depot PR or Ticket is ever read off it.
    """
    return f"depot-review/{pr_number}-{run_id}"


def review_before_pr(  # noqa: PLR0913 - the pieces of one review
    *,
    forge: Forge,
    runner: Runner,
    host: HostConfig,
    ticket: int,
    edit: CiEdit,
    branch: str,
    delete_when_cleared: bool,
    held_back: str,
) -> str | None:
    """Push the series to `branch` (no PR) and review it; None when cleared.

    `held_back` says what the flag stopped ("no PR was opened"). A cleared review leaves `branch` pushed unless `delete_when_cleared`. Otherwise the
    branch is gone and the result is the escalation text: the reasons and the patch. The
    series stays on its host ref either way, for the caller to drop or push.

    Raises:
        RunnerError: The push failed for a reason other than workflows.
    """
    repo = edit.repo
    try:
        tip = runner.push(
            repo, edit.run_id, forge.remote_url(repo, Scope.WRITE), branch, keep=True
        )
    except WorkflowsRefusedError as refused:
        return edit.hand_over(
            f"GitHub refused the push ({refused}), because Depot's App has no "
            "`workflows` permission, so the change could not be reviewed."
        )
    try:
        diff = runner.branch_diff(repo, forge.remote_url(repo, Scope.READ), branch, tip)
        assessor = RunnerAssessor(forge, runner, host, ticket)
        review = assessor.review_ci(repo, branch, diff)
        reasons = review.reasons
        cleared = review.cleared
    except Exception as error:
        cleared, reasons = False, (f"the review could not run: {error}",)
    if cleared and not delete_when_cleared:
        return None
    gone = _delete(forge, runner, repo, branch)
    if cleared:
        if gone:
            log.warning("review branch of %s left behind:%s", repo, gone)
        return None
    why = (
        f"The Assessor did not clear this change to CI, so {held_back}{gone}: "
        + "; ".join(reasons)
        + "."
    )
    return edit.hand_over(why)


def _delete(forge: Forge, runner: Runner, repo: str, branch: str) -> str:
    """Delete the review branch; a note for the escalation when that failed."""
    try:
        runner.delete_branch(repo, forge.remote_url(repo, Scope.WRITE), branch)
    except RunnerError as error:
        return f" (deleting the pushed branch `{branch}` failed: {error}; delete it)"
    return ""
