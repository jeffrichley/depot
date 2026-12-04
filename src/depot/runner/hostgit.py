"""Plain git on the host: the clone waystation runs from, and the push after a run.

Waystation lands only on a local checkout, so Depot keeps one clone per repo. Credentials
ride in the URL of each command and are never written into the clone's config, and any
error message has them scrubbed before it leaves here. Every command clears inherited
credential helpers (`-c credential.helper=`), since the host's global config may name one
that is missing.
"""

import re
import subprocess
from pathlib import Path

from depot.runner.base import RunnerError, SeriesChanges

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


def push_run(clone: Path, url: str, run_id: str, branch: str) -> None:
    """Push `waystation/<run_id>` to `branch` on `url`, then drop the local ref."""
    local = f"waystation/{run_id}"
    _git(clone, "push", "--quiet", url, f"refs/heads/{local}:refs/heads/{branch}")
    _git(clone, "branch", "-D", local)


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

    The lease keeps a head that moved meanwhile from being overwritten. Returns the
    pushed tip and drops the local ref.
    """
    local = f"waystation/{run_id}"
    tip = _git(clone, "rev-parse", f"refs/heads/{local}")
    _git(
        clone,
        "push",
        "--quiet",
        f"--force-with-lease=refs/heads/{branch}:{expect_sha}",
        url,
        f"refs/heads/{local}:refs/heads/{branch}",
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
