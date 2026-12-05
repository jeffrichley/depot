"""Plain git on the host: the clone waystation runs from, and the push after a run.

Waystation lands only on a local checkout, so Depot keeps one clone per repo. Credentials
ride in the URL of each command and are never written into the clone's config, and any
error message has them scrubbed before it leaves here. Every command clears inherited
credential helpers (`-c credential.helper=`), since the host's global config may name one
that is missing.
"""

import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from depot.forge.base import FileChange, PullRequestDiff
from depot.runner.base import RunnerError, SeriesChanges, WorkflowsRefusedError

# Waystation needs a git identity on the host clone, or the run is refused.
IDENTITY = {"user.name": "depot", "user.email": "depot@users.noreply.github.com"}
_CREDENTIAL = re.compile(r"(://)[^/@\s]+@")


def scrub(text: str) -> str:
    """Hide the credential in any URL in `text`."""
    return _CREDENTIAL.sub(r"\1***@", text)


def _git(clone: Path, *args: str) -> str:
    done = subprocess.run(
        # An empty `credential.helper` clears every inherited helper: the host's global
        # config may name one that is missing or wrong, and each URL carries its token.
        ["git", "-C", str(clone), "-c", "credential.helper=", *args],
        capture_output=True,
        text=True,
        check=False,
    )
    if done.returncode != 0:
        raise RunnerError(
            scrub(f"git {args[0]} failed: {done.stderr.strip() or done.stdout.strip()}")
        )
    return done.stdout.strip()


def clone_path(root: Path, repo: str) -> Path:
    """Where `repo`'s host clone lives under `root`."""
    owner, name = repo.split("/")
    return root / owner / name


def ensure_clone(root: Path, repo: str) -> Path:
    """Create the host clone for `repo` if it is not there yet; return its path."""
    path = clone_path(root, repo)
    if not (path / ".git").exists():
        path.mkdir(parents=True, exist_ok=True)
        _git(path, "init", "--quiet")
        for key, value in IDENTITY.items():
            _git(path, "config", key, value)
    return path


def fetch_default_branch(clone: Path, url: str) -> str:
    """Fetch the remote's default branch into the clone; return its tip sha."""
    _git(clone, "fetch", "--quiet", url, "HEAD")
    return _git(clone, "rev-parse", "FETCH_HEAD")


def _ancestor(clone: Path, older: str, newer: str) -> bool:
    done = subprocess.run(
        ["git", "-C", str(clone), "merge-base", "--is-ancestor", older, newer],
        capture_output=True,
        check=False,
    )
    return done.returncode == 0


def _rebase_onto_default(clone: Path, url: str, local: str) -> None:
    """Rebase host branch `local` onto the remote's freshly fetched default branch.

    GitHub compares a pushed ref's `.github/workflows` files with the default branch's
    and refuses an App's push when they differ, even if the series never touched them.
    So a run whose base is behind a main that changed workflows must be replayed onto
    the new main before it is pushed. The rebase runs in a throwaway worktree, so the
    clone's own checkout is never disturbed.

    Raises:
        RunnerError: The series conflicts with the new default branch (it is left as it
            was), or git failed.
    """
    tip = fetch_default_branch(clone, url)
    ref = f"refs/heads/{local}"
    if _ancestor(clone, tip, ref):
        return
    work = Path(tempfile.mkdtemp(prefix="depot-rebase-"))
    try:
        _git(clone, "worktree", "add", "--quiet", "--detach", str(work), ref)
        try:
            _git(work, "rebase", "--quiet", tip)
        except RunnerError:
            clash = _git(work, "diff", "--name-only", "--diff-filter=U").split()
            files = ", ".join(f"`{p}`" for p in clash) or "its files"
            raise RunnerError(
                f"the default branch moved on, and its changes conflict with the "
                f"series in {files}; the series is on `{local}` in the host clone"
            ) from None
        head = _git(work, "rev-parse", "HEAD")
        if head == tip:
            raise RunnerError(
                "the default branch already has every change in the series, so "
                f"nothing is left to push; the series is on `{local}` in the host clone"
            )
        _git(clone, "update-ref", ref, head)
    finally:
        subprocess.run(
            ["git", "-C", str(clone), "worktree", "remove", "--force", str(work)],
            capture_output=True,
            check=False,
        )
        shutil.rmtree(work, ignore_errors=True)


def _refused_for_workflows(error: RunnerError) -> bool:
    text = str(error).lower()
    return "refusing to allow" in text and "workflow" in text


def _push_onto_default(
    clone: Path, url: str, local: str, branch: str, *flags: str
) -> str:
    """Rebase `local` onto the default branch, push it to `branch`; retry once if refused.

    A push refused for workflows when the series touches none (the caller has already
    ruled CI edits out) means the default branch moved again meanwhile: rebase once more
    and retry once, then fail with a reason, not git's output.
    """
    spec = f"refs/heads/{local}:refs/heads/{branch}"
    retried = 2  # the retry is the second and last try
    for attempt in range(1, retried + 1):
        _rebase_onto_default(clone, url, local)
        try:
            _git(clone, "push", "--quiet", *flags, url, spec)
        except RunnerError as error:
            if not _refused_for_workflows(error):
                raise
            if attempt == retried:
                raise WorkflowsRefusedError(
                    f"GitHub refused the push of `{branch}`: its `.github/workflows` "
                    "files differ from the default branch's even after rebasing onto "
                    f"it twice; the series is on `{local}` in the host clone"
                ) from None
        else:
            return _git(clone, "rev-parse", spec.split(":", maxsplit=1)[0])
    raise AssertionError(
        "unreachable"
    )  # pragma: no cover - the last try returns or raises


def push_run(
    clone: Path, url: str, run_id: str, branch: str, *, keep: bool = False
) -> str:
    """Push `waystation/<run_id>`, rebased onto the default branch, to `branch` on `url`.

    Returns the pushed tip. Drops the local ref afterwards unless `keep`.
    """
    local = f"waystation/{run_id}"
    tip = _push_onto_default(clone, url, local, branch)
    if not keep:
        _git(clone, "branch", "-D", local)
    return tip


def delete_remote_branch(clone: Path, url: str, branch: str) -> None:
    """Delete `branch` on `url`."""
    _git(clone, "push", "--quiet", url, "--delete", f"refs/heads/{branch}")


def drop_series(clone: Path, run_id: str) -> None:
    """Drop `waystation/<run_id>` from the host clone."""
    _git(clone, "branch", "-D", f"waystation/{run_id}")


def fetch_branch_head(clone: Path, url: str, branch: str, sha: str) -> None:
    """Fetch `branch` into the clone, refusing if it is not exactly `sha`."""
    _git(clone, "fetch", "--quiet", url, f"refs/heads/{branch}")
    head = _git(clone, "rev-parse", "FETCH_HEAD")
    if head != sha:
        raise RunnerError(f"branch `{branch}` is at {head[:12]}, not {sha[:12]}")


def _file_change(chunk: str) -> FileChange:
    header = chunk.splitlines()[0]  # `diff --git a/<path> b/<path>`, no renames
    both = header.removeprefix("diff --git ")
    size = (len(both) - len("a/ b/")) // 2  # the same path on both sides
    path = both[2 : 2 + size]
    lines = chunk.splitlines()
    binary = any(
        line.startswith(("Binary files", "GIT binary patch")) for line in lines
    )
    return FileChange(
        path=path,
        patch=chunk,
        binary=binary,
        additions=sum(
            1 for x in lines if x.startswith("+") and not x.startswith("+++")
        ),
        deletions=sum(
            1 for x in lines if x.startswith("-") and not x.startswith("---")
        ),
    )


def branch_diff(clone: Path, url: str, branch: str, head_sha: str) -> PullRequestDiff:
    """`branch` (which must be `head_sha`) against the default branch, per file."""
    tip = fetch_default_branch(clone, url)
    fetch_branch_head(clone, url, branch, head_sha)
    text = _git(
        clone, "diff", "--no-color", "--no-renames", "--binary", f"{tip}...{head_sha}"
    )
    chunks = [f"diff --git {c}" for c in text.split("diff --git ")[1:]] if text else []
    return PullRequestDiff(
        head_sha=head_sha, files=tuple(_file_change(c) for c in chunks)
    )


def series_changes(clone: Path, run_id: str, base_sha: str) -> SeriesChanges:
    """The paths `waystation/<run_id>` changed since `base_sha`, and its mailbox patch."""
    span = f"{base_sha}..refs/heads/waystation/{run_id}"
    paths = _git(clone, "diff", "--name-only", "--no-renames", "-z", span).split("\0")
    patch = _git(clone, "format-patch", "--stdout", "--binary", span)
    return SeriesChanges(paths=tuple(p for p in paths if p), patch=patch)


def fetch_pull_head(clone: Path, url: str, number: int, sha: str) -> None:
    """Fetch a PR's head into the clone, refusing if it is not exactly `sha`."""
    _git(clone, "fetch", "--quiet", url, f"refs/pull/{number}/head")
    head = _git(clone, "rev-parse", "FETCH_HEAD")
    if head != sha:
        raise RunnerError(f"PR #{number} head is {head[:12]}, not {sha[:12]}")


def force_push_run(
    clone: Path, url: str, run_id: str, branch: str, expect_sha: str
) -> str:
    """Force-push `waystation/<run_id>` over `branch`, if `branch` is still `expect_sha`.

    The series is first rebased onto the default branch, as `push_run` does. The lease
    keeps a head that moved meanwhile from being overwritten. Returns the pushed tip and
    drops the local ref.
    """
    local = f"waystation/{run_id}"
    tip = _push_onto_default(
        clone,
        url,
        local,
        branch,
        f"--force-with-lease=refs/heads/{branch}:{expect_sha}",
    )
    _git(clone, "branch", "-D", local)
    return tip


def save_pull_head(clone: Path, url: str, number: int, sha: str, branch: str) -> None:
    """Keep a PR's head, which must be exactly `sha`, as host branch `branch`."""
    fetch_pull_head(clone, url, number, sha)
    _git(clone, "branch", "--force", branch, sha)


def drop_branch(clone: Path, branch: str) -> None:
    """Delete host branch `branch` if it exists."""
    _git(clone, "branch", "-D", branch)
