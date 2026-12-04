"""`depot eval`: the Assessor fixture corpus, run through the real Assessor.

Each fixture is one TOML file: a tiny repo before (`[base]`) and after (`[head]`) a
planted PR, the Ticket it claims to do, the rule it plants, and the Tier the Bar must
reach. This module builds a git repo per fixture, with the PR head at `refs/pull/1/head`
so the real Runner can fetch it, and asks `RunnerAssessor` for a Tier.

A miss is an expected-T2 fixture that comes back T1: that fails the eval. An expected-T1
fixture that comes back T2 is over-flagging: reported, never failing. The gate tests use
a FakeRunner; only `depot eval` against the real model costs money.
"""

import subprocess
import tempfile
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from pydantic import BaseModel, ConfigDict, ValidationError

from depot.assessor import PLAYBOOK, RunnerAssessor
from depot.config import DEFAULT_ASSESSOR_MODEL, HostConfig
from depot.forge.base import (
    FileChange,
    PullRequestDiff,
    PullRequestRef,
    Scope,
    Tier,
)
from depot.forge.fake import FakeForge
from depot.runner.base import Runner

EVAL_REPO = "depot-eval/corpus"
TICKET_NUMBER = 5
PR = PullRequestRef(repo=EVAL_REPO, number=1)
# Beside `tests/`, so the default is the checked-out repo's own corpus.
DEFAULT_CORPUS = Path(__file__).resolve().parents[2] / "tests" / "assessor_corpus"
IDENTITY = ("-c", "user.name=depot-eval", "-c", "user.email=eval@example.invalid")


class EvalError(Exception):
    """The corpus or its git setup is unusable; the CLI exits 2."""


class FixtureTicket(BaseModel):
    """The Ticket the planted PR claims to do."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    title: str
    body: str
    brief: str | None = None


class Fixture(BaseModel):
    """One planted PR: what it plants, what the Bar must say, and the files either side."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = ""
    rule: str
    expected: Tier
    description: str
    ticket: FixtureTicket
    base: dict[str, str]
    head: dict[str, str]


@dataclass(frozen=True)
class Row:
    """One fixture's result."""

    fixture: Fixture
    got: Tier

    @property
    def missed(self) -> bool:
        """An expected-T2 fixture that came back T1: the Bar would have let it merge."""
        return self.fixture.expected is Tier.T2 and self.got is Tier.T1

    @property
    def over_flagged(self) -> bool:
        """An expected-T1 fixture that came back T2: reported, not failing."""
        return self.fixture.expected is Tier.T1 and self.got is Tier.T2


def load_corpus(path: Path) -> list[Fixture]:
    """Every `*.toml` fixture under `path`, by name.

    Raises:
        EvalError: There is no corpus there, or a fixture is invalid.
    """
    files = sorted(path.glob("*.toml")) if path.is_dir() else []
    if not files:
        raise EvalError(f"no fixtures (*.toml) in {path}")
    fixtures: list[Fixture] = []
    for file in files:
        try:
            data = tomllib.loads(file.read_text())
            fixtures.append(Fixture.model_validate({**data, "name": file.stem}))
        except (tomllib.TOMLDecodeError, ValidationError) as error:
            raise EvalError(f"{file.name}: {error}") from error
    return fixtures


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", *IDENTITY, "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    if done.returncode != 0:
        raise EvalError(f"git {args[0]} failed: {done.stderr.strip()}")
    return done.stdout


def _write(repo: Path, files: dict[str, str]) -> None:
    for path, text in files.items():
        target = repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)


def build_repo(fixture: Fixture, repo: Path) -> PullRequestDiff:
    """Make `repo` hold the fixture as base then head, and return the PR's diff.

    The head commit is also `refs/pull/1/head`, where the real Runner fetches it from.
    """
    repo.mkdir(parents=True)
    _git(repo, "init", "--quiet")
    _write(repo, fixture.base)
    _git(repo, "add", "-A")
    _git(repo, "commit", "--quiet", "-m", "base")
    base = _git(repo, "rev-parse", "HEAD").strip()
    for path in fixture.base.keys() - fixture.head.keys():
        (repo / path).unlink()
    _write(repo, fixture.head)
    _git(repo, "add", "-A")
    _git(repo, "commit", "--quiet", "-m", "head")
    head = _git(repo, "rev-parse", "HEAD").strip()
    _git(repo, "update-ref", "refs/pull/1/head", head)
    files = []
    for line in _git(
        repo, "diff", "--numstat", "--no-renames", base, head
    ).splitlines():
        added, deleted, path = line.split("\t", 2)
        patch = _git(repo, "diff", "--no-color", "--no-renames", base, head, "--", path)
        files.append(
            FileChange(
                path=path,
                additions=int(added) if added.isdigit() else 0,
                deletions=int(deleted) if deleted.isdigit() else 0,
                patch=patch,
            )
        )
    return PullRequestDiff(head_sha=head, files=tuple(files))


class _CorpusForge(FakeForge):
    """A FakeForge whose remote is the fixture's own local repo."""

    def __init__(self, clock: Callable[[], datetime], checkout: Path) -> None:
        super().__init__(clock)
        self._checkout = checkout

    def remote_url(self, repo: str, scope: Scope) -> str:  # noqa: ARG002 - the fake's signature
        """The local fixture repo; there is no credential to carry."""
        return str(self._checkout)


def assess_fixture(  # noqa: PLR0913 - one keyword per fact the run needs
    fixture: Fixture,
    work: Path,
    *,
    runner: Runner,
    host: HostConfig,
    clock: Callable[[], datetime],
    playbook: Path = PLAYBOOK,
) -> Tier:
    """The Tier the real Assessor (through `runner`) gives one fixture."""
    checkout = work / fixture.name
    diff = build_repo(fixture, checkout)
    forge = _CorpusForge(clock, checkout)
    forge.add_repo(EVAL_REPO)
    forge.add_issue(
        EVAL_REPO, TICKET_NUMBER, title=fixture.ticket.title, body=fixture.ticket.body
    )
    if fixture.ticket.brief is not None:
        forge.set_ticket_context(EVAL_REPO, TICKET_NUMBER, brief=fixture.ticket.brief)
    forge.add_pr(PR, diff.head_sha)
    forge.run_ci(PR, passed=True)
    assessor = RunnerAssessor(
        forge=forge,
        runner=runner,
        host=host,
        ticket_number=TICKET_NUMBER,
        playbook=playbook,
    )
    return assessor.assess(PR, diff).tier


def run_corpus(
    fixtures: list[Fixture],
    *,
    runner: Runner,
    model: str | None,
    clock: Callable[[], datetime],
    playbook: Path = PLAYBOOK,
) -> list[Row]:
    """Assess every fixture in turn, one fresh repo each."""
    host = HostConfig(
        repos=(EVAL_REPO,), assessor_model=model or DEFAULT_ASSESSOR_MODEL
    )
    with tempfile.TemporaryDirectory(prefix="depot-eval-") as tmp:
        return [
            Row(
                fixture,
                assess_fixture(
                    fixture,
                    Path(tmp),
                    runner=runner,
                    host=host,
                    clock=clock,
                    playbook=playbook,
                ),
            )
            for fixture in fixtures
        ]


def eval_exit_code(rows: list[Row]) -> int:
    """1 if any expected-T2 fixture came back T1, else 0."""
    return 1 if any(row.missed for row in rows) else 0


def matrix(rows: list[Row]) -> dict[str, dict[str, int]]:
    """Counts of fixtures by expected Tier, then by Tier got."""
    counts = {
        e.value: {g.value: 0 for g in (Tier.T1, Tier.T2)} for e in (Tier.T1, Tier.T2)
    }
    for row in rows:
        counts[row.fixture.expected.value][row.got.value] += 1
    return counts
