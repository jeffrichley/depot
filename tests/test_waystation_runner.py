"""WaystationRunner against real waystation and real git, with no Docker or Claude.

A `ScriptedAgent` in a `NoSandbox` stands in for the agent and the container; the host
clone, the fetch, the hooks, the preserved branch and the push are the real thing. A
local folder plays the GitHub remote.
"""

import contextlib
import http.server
import json
import os
import subprocess
import tempfile
import threading
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from waystation import ClaudeCode, NoSandbox, RunFailed, RunSucceeded
from waystation.agents.protocol import AgentLine
from waystation.results import HookRaised
from waystation.testing import ScriptedAgent, ScriptedCommit

from conftest import FakeDocker
from depot.forge.base import Token
from depot.image import Image
from depot.runner.base import (
    AssessRequest,
    ImageBrokenError,
    ImplementRequest,
    ResolveRequest,
    RunnerError,
    RunStarted,
    SetupFailedError,
    WorkflowsRefusedError,
)
from depot.runner.fake import FAKE_IMAGE
from depot.runner.waystation import (
    Transcript,
    WaystationRunner,
    assessor_agent,
    check_init_line,
    leftover_paths,
)

IDENTITY = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.com",
}
OUTCOME = {"pr_title": "feat: scripted", "summary": "done"}
GOOD_INIT = {
    "type": "system",
    "subtype": "init",
    "plugins": [{"name": "mattpocock-skills", "path": "/p"}],
    "skills": ["mattpocock-skills:implement"],
}


def git(path: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(path), *args],
        capture_output=True,
        text=True,
        check=True,
        env={**IDENTITY, "PATH": os.environ["PATH"], "HOME": str(path)},
    )
    return done.stdout.strip()


@pytest.fixture
def remote(tmp_path: Path) -> Path:
    path = tmp_path / "remote"
    path.mkdir()
    git(path, "init", "--quiet", "-b", "main")
    (path / "README.md").write_text("hello\n")
    git(path, "add", "-A")
    git(path, "commit", "--quiet", "-m", "init")
    return path


def bare_copy(tmp_path: Path, remote: Path) -> Path:
    """A bare clone of `remote` as it is now: the fake GitHub a run is pushed to."""
    bare = tmp_path / "bare.git"
    subprocess.run(
        ["git", "clone", "--bare", "--quiet", str(remote), str(bare)], check=True
    )
    return bare


def refuse_workflow_drift(bare: Path, log: Path, *, always: bool = False) -> None:
    """Make `bare` refuse, as GitHub does an App, a ref whose workflows differ from main's.

    With `always`, it refuses every ref, as when main keeps moving under the push.
    """
    drifted = (
        "true"
        if always
        else 'git diff --quiet main "$new" -- .github/workflows; test $? -ne 0'
    )
    hook = bare / "hooks" / "pre-receive"
    hook.write_text(
        "#!/bin/sh\n"
        f"echo pushed >> {log}\n"
        "while read old new ref; do\n"
        f"  if {drifted}; then\n"
        "    echo 'refusing to allow a GitHub App to create or update workflow "
        "`.github/workflows/ci.yml` without `workflows` permission' >&2\n"
        "    exit 1\n"
        "  fi\n"
        "done\n"
    )
    hook.chmod(0o755)


def commit_on(path: Path, files: dict[str, str], message: str) -> None:
    for name, text in files.items():
        (path / name).parent.mkdir(parents=True, exist_ok=True)
        (path / name).write_text(text)
    git(path, "add", "-A")
    git(path, "commit", "--quiet", "-m", message)


def make_runner(tmp_path: Path, agent: ScriptedAgent) -> WaystationRunner:
    return WaystationRunner(
        root=tmp_path / "clones",
        agent=agent,
        sandbox=lambda _image, _token: NoSandbox(env=IDENTITY),
        choose_image=lambda _pin: FAKE_IMAGE,
        assessor=lambda _model: agent,
    )


def request(
    remote: Path, started: list[RunStarted], setup: str | None = None
) -> ImplementRequest:
    return ImplementRequest(
        repo="o/r",
        number=5,
        prompt="go",
        setup=setup,
        sandbox_token=Token(
            value="t",
            expires_at=datetime(2026, 12, 3, tzinfo=UTC) + timedelta(hours=1),
            repositories=("r",),
            permissions={"contents": "read"},
        ),
        fetch_url=str(remote),
        image_pin=None,
        agent_wall=60,
        agent_silence=60,
        on_start=started.append,
    )


def test_a_scripted_run_is_preserved_in_the_host_clone_and_pushed(
    tmp_path: Path, remote: Path
) -> None:
    """The series lands on waystation/<run_id> in the clone; push sends it and drops it."""
    agent = ScriptedAgent(
        lines=[json.dumps(GOOD_INIT)],
        commits=[ScriptedCommit("feat: a", {"a.txt": "1"})],
        outcome=OUTCOME,
    )
    runner = make_runner(tmp_path, agent)
    started: list[RunStarted] = []

    report = runner.implement(request(remote, started))

    result = report.result
    assert isinstance(result, RunSucceeded)
    assert [s.run_id for s in started] == [result.run_id]
    assert started[0].image == FAKE_IMAGE
    assert result.series is not None
    assert result.series.commits == 1
    assert result.preserved == f"waystation/{result.run_id}"

    bare = bare_copy(tmp_path, remote)
    runner.push("o/r", result.run_id, str(bare), "depot/5-abc")

    assert git(bare, "log", "--format=%s", "depot/5-abc").splitlines()[0] == "feat: a"
    clone = tmp_path / "clones" / "o" / "r"
    assert git(clone, "branch", "--list", f"waystation/{result.run_id}") == ""


def test_uncommitted_files_are_reported_not_committed(
    tmp_path: Path, remote: Path
) -> None:
    """Salvage is off: junk the agent left is listed and never lands in the series."""
    agent = ScriptedAgent(
        lines=[json.dumps(GOOD_INIT)],
        commits=[ScriptedCommit("feat: a", {"a.txt": "1"})],
        uncommitted={"uv.lock": "junk"},
        outcome=OUTCOME,
    )
    runner = make_runner(tmp_path, agent)

    report = runner.implement(request(remote, []))

    assert report.leftovers == ("uv.lock",)
    assert isinstance(report.result, RunSucceeded)
    assert report.result.series is not None
    assert report.result.series.salvaged is False
    clone = tmp_path / "clones" / "o" / "r"
    files = git(clone, "ls-tree", "-r", "--name-only", report.result.preserved or "")
    assert "uv.lock" not in files.splitlines()


def test_a_failing_setup_fails_the_run_before_the_agent(
    tmp_path: Path, remote: Path
) -> None:
    """A setup command that exits non-zero fails the sandbox stage as SetupFailedError."""
    agent = ScriptedAgent(
        commits=[ScriptedCommit("feat: a", {"a.txt": "1"})], outcome=OUTCOME
    )
    runner = make_runner(tmp_path, agent)

    report = runner.implement(request(remote, [], setup="exit 3"))

    assert isinstance(report.result, RunFailed)
    assert report.result.stage == "sandbox"
    assert isinstance(report.result.failure, HookRaised)
    assert isinstance(report.result.failure.exception, SetupFailedError)
    assert report.result.series is None or report.result.series.commits == 0


def test_a_passing_setup_runs_in_the_workspace_before_the_agent(
    tmp_path: Path, remote: Path
) -> None:
    """Setup's side effects are in the workspace by the time the agent works."""
    agent = ScriptedAgent(
        lines=[json.dumps(GOOD_INIT)],
        commits=[ScriptedCommit("feat: a", {"seen.txt": "x"})],
        outcome=OUTCOME,
    )
    runner = make_runner(tmp_path, agent)

    report = runner.implement(request(remote, [], setup="echo built > setup.out"))

    # The scripted agent's `git add -A` swept up what setup wrote, so it was already there.
    assert isinstance(report.result, RunSucceeded)
    clone = tmp_path / "clones" / "o" / "r"
    files = git(clone, "ls-tree", "-r", "--name-only", report.result.preserved or "")
    assert "setup.out" in files.splitlines()


def test_an_init_line_without_the_plugin_aborts_the_run(
    tmp_path: Path, remote: Path
) -> None:
    """The skill check raises ImageBrokenError from the agent-output hook."""
    bad = {**GOOD_INIT, "plugins": []}
    agent = ScriptedAgent(lines=[json.dumps(bad)], outcome=OUTCOME)
    runner = make_runner(tmp_path, agent)

    report = runner.implement(request(remote, []))

    assert isinstance(report.result, RunFailed)
    assert isinstance(report.result.failure, HookRaised)
    assert isinstance(report.result.failure.exception, ImageBrokenError)


def test_a_raising_on_start_aborts_the_run_before_any_work(
    tmp_path: Path, remote: Path
) -> None:
    """The claim hook raising fails the run; the agent never runs."""
    agent = ScriptedAgent(
        commits=[ScriptedCommit("feat: a", {"a.txt": "1"})], outcome=OUTCOME
    )
    runner = make_runner(tmp_path, agent)
    req = request(remote, [])

    def refuse(_started: RunStarted) -> None:
        raise PermissionError("claimed elsewhere")

    refusing = ImplementRequest(**{**req.__dict__, "on_start": refuse})

    report = runner.implement(refusing)

    assert isinstance(report.result, RunFailed)
    assert isinstance(report.result.failure, HookRaised)
    assert isinstance(report.result.failure.exception, PermissionError)
    assert report.result.agent is None


def test_no_image_is_a_runner_error_before_anything_runs(
    tmp_path: Path, remote: Path
) -> None:
    """When there is no image to run on, implement raises RunnerError and starts nothing."""

    def no_image(_pin: str | None) -> Image:
        raise RunnerError("no depot-sandbox image on this host")

    runner = WaystationRunner(
        root=tmp_path / "clones",
        agent=ScriptedAgent(),
        sandbox=lambda _i, _t: NoSandbox(),
        choose_image=no_image,
    )
    started: list[RunStarted] = []

    with pytest.raises(RunnerError):
        runner.implement(request(remote, started))

    assert started == []


def test_a_failed_push_error_hides_the_credential(tmp_path: Path, remote: Path) -> None:
    """A push that fails reports an error with the URL's credential scrubbed."""
    runner = make_runner(tmp_path, ScriptedAgent())
    runner.implement(request(remote, []))  # makes the clone

    with pytest.raises(RunnerError) as caught:
        runner.push(
            "o/r", "nope0000", "https://x-access-token:SECRET@127.0.0.1:1/o/r.git", "b"
        )

    assert "SECRET" not in str(caught.value)


@pytest.mark.parametrize(
    "line",
    ["not json", "[1]", json.dumps({"type": "assistant"}), json.dumps(GOOD_INIT)],
)
def test_lines_that_are_not_a_bad_init_line_pass(line: str) -> None:
    """Only an init line missing the plugin, or with plugin errors, is a problem."""
    assert check_init_line(line) is None


@pytest.mark.parametrize(
    "change",
    [
        {"plugins": []},
        {"plugin_errors": [{"plugin": "x", "type": "t", "message": "m"}]},
    ],
)
def test_a_bad_init_line_is_reported(change: dict[str, object]) -> None:
    """A missing plugin or any plugin error is a problem."""
    assert check_init_line(json.dumps({**GOOD_INIT, **change}))


def test_an_init_line_with_the_plugin_and_no_listed_skills_passes() -> None:
    """The spec asks for the plugin and no plugin errors, not for a skill in `skills`."""
    assert check_init_line(json.dumps({**GOOD_INIT, "skills": []})) is None


def test_leftover_paths_come_from_porcelain_output() -> None:
    """Modified, untracked and renamed-in-place entries all give their path."""
    assert leftover_paths(" M a.py\n?? b/c.txt\n") == ("a.py", "b/c.txt")


def test_the_default_image_choice_honours_the_pin_and_refuses_when_absent(
    tmp_path: Path, remote: Path, fake_docker: object
) -> None:
    """With the real image choice, a pin or an empty host stops the run before it starts."""
    runner = WaystationRunner(
        root=tmp_path / "clones",
        agent=ScriptedAgent(),
        sandbox=lambda _i, _t: NoSandbox(),
    )
    req = request(remote, [])
    pinned = ImplementRequest(**{**req.__dict__, "image_pin": "abc123"})

    with pytest.raises(RunnerError, match="abc123"):
        runner.implement(pinned)
    with pytest.raises(RunnerError, match="depot image build"):
        runner.implement(req)


LIMIT_TEXT = "You've hit your session limit · resets 3:45pm"


def test_a_limit_hit_in_the_agents_output_is_reported_beyond_the_failure_tail(
    tmp_path: Path, remote: Path
) -> None:
    """An error result line carrying the limit message is kept on the report."""
    hit = {"type": "result", "subtype": "error", "is_error": True, "result": LIMIT_TEXT}
    agent = ScriptedAgent(lines=[json.dumps(GOOD_INIT), json.dumps(hit)], exit_code=1)
    runner = make_runner(tmp_path, agent)

    report = runner.implement(request(remote, []))

    assert isinstance(report.result, RunFailed)
    assert report.limit_message == LIMIT_TEXT


def test_an_agent_quoting_the_limit_message_is_not_a_limit_hit(
    tmp_path: Path, remote: Path
) -> None:
    """Only an error result counts; assistant text that quotes the message does not."""
    chatter = {"type": "assistant", "message": {"content": LIMIT_TEXT}}
    agent = ScriptedAgent(
        lines=[json.dumps(GOOD_INIT), json.dumps(chatter)], outcome=OUTCOME
    )
    runner = make_runner(tmp_path, agent)

    report = runner.implement(request(remote, []))

    assert report.limit_message is None


VERDICT = {
    "ticket_match": "full",
    "scope_creep": "none",
    "test_integrity": "clean",
    "test_adequacy": "adequate",
    "risk_flags": [],
    "complexity": "low",
    "findings": [],
    "escalate": False,
    "head_sha": "",
    "summary": "fine",
}


def assess_request(remote: Path, head_sha: str) -> AssessRequest:
    base = request(remote, [])
    return AssessRequest(
        repo="o/r",
        pr_number=7,
        head_sha=head_sha,
        prompt="judge",
        model="claude-opus-5-5",
        sandbox_token=base.sandbox_token,
        fetch_url=base.fetch_url,
        image_pin=None,
        agent_wall=60,
        agent_silence=60,
    )


def test_the_assessor_runs_on_the_prs_head_and_reports_its_verdict_and_model(
    tmp_path: Path, remote: Path
) -> None:
    """The PR head is fetched, the agent runs on it, and the init line's model comes back."""
    head = git(remote, "rev-parse", "HEAD")
    git(remote, "update-ref", "refs/pull/7/head", head)
    init = {**GOOD_INIT, "model": "claude-opus-5-5-20260101"}
    agent = ScriptedAgent(
        lines=[json.dumps(init)], outcome={**VERDICT, "head_sha": head}
    )
    runner = make_runner(tmp_path, agent)

    report = runner.assess(assess_request(remote, head))

    result = report.result
    assert isinstance(result, RunSucceeded)
    assert result.outcome.head_sha == head
    assert result.series is not None
    assert result.series.commits == 0
    assert report.model == "claude-opus-5-5-20260101"


def test_a_pr_head_that_is_not_the_classified_sha_is_a_runner_error(
    tmp_path: Path, remote: Path
) -> None:
    """If the PR moved since it was classified, nothing runs."""
    head = git(remote, "rev-parse", "HEAD")
    git(remote, "update-ref", "refs/pull/7/head", head)
    runner = make_runner(tmp_path, ScriptedAgent(outcome=VERDICT))

    with pytest.raises(RunnerError):
        runner.assess(assess_request(remote, "0" * 40))


def test_the_assessor_agent_is_read_only_and_never_bypasses_permissions() -> None:
    """Only read tools exist, edits and the web are removed, and dontAsk denies the rest."""
    agent = assessor_agent("claude-opus-5-5")
    assert isinstance(agent, ClaudeCode)

    argv = list(agent.command("p", {"type": "object"}).argv)

    assert argv[argv.index("--permission-mode") + 1] == "dontAsk"
    assert argv[argv.index("--tools") + 1] == "Read,Grep,Glob,Bash"
    denied = argv[argv.index("--disallowedTools") + 1 :]
    assert {"Edit", "Write", "NotebookEdit", "WebFetch"} <= set(denied)
    assert "bypassPermissions" not in argv


def test_the_assessor_cannot_read_commit_messages() -> None:
    """The Assessor judges the diff alone: no allowed command prints a commit message."""
    agent = assessor_agent("claude-opus-5-5")
    assert isinstance(agent, ClaudeCode)
    argv = list(agent.command("p", {"type": "object"}).argv)

    allowed = argv[argv.index("--allowedTools") + 1 : argv.index("--disallowedTools")]

    assert not [a for a in allowed if a.startswith(("Bash(git log", "Bash(git show"))]


# --- reap (ticket #34) ---------------------------------------------------------------


def test_reaping_a_run_removes_only_its_container_and_workspace(
    tmp_path: Path, fake_docker: FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another run's sandbox and temp workspace survive a reap of `aaaa1111`."""
    temp = tmp_path / "tmp"
    mine, theirs = temp / "waystation-aaaa1111-x", temp / "waystation-bbbb2222-y"
    mine.mkdir(parents=True)
    theirs.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temp))
    fake_docker.add_container("c-mine", "aaaa1111")
    fake_docker.add_container("c-theirs", "bbbb2222")
    runner = WaystationRunner(root=tmp_path / "clones", agent=ScriptedAgent())

    reaped = runner.reap("aaaa1111")

    assert (reaped.containers, reaped.workspaces) == (1, 1)
    assert fake_docker.containers() == {"c-theirs": "bbbb2222"}
    assert not mine.exists()
    assert theirs.exists()


@pytest.mark.parametrize("run_id", ["", "*", "../x", "AAAA1111", "a" * 40])
def test_a_run_id_that_is_not_one_is_refused_before_anything_is_touched(
    tmp_path: Path, fake_docker: FakeDocker, run_id: str
) -> None:
    """A claim comment cannot smuggle a glob or a filter in as a run id."""
    fake_docker.add_container("c-1", "aaaa1111")
    runner = WaystationRunner(root=tmp_path / "clones", agent=ScriptedAgent())

    with pytest.raises(RunnerError):
        runner.reap(run_id)

    assert fake_docker.containers() == {"c-1": "aaaa1111"}


# --- The Resolver run kind (ticket #36) ---------------------------------------------


def resolve_request(
    remote: Path, head_sha: str, started: list[RunStarted]
) -> ResolveRequest:
    base = request(remote, [])
    return ResolveRequest(
        repo="o/r",
        pr_number=9,
        head_sha=head_sha,
        prompt="resolve",
        setup=None,
        sandbox_token=base.sandbox_token,
        fetch_url=base.fetch_url,
        image_pin=None,
        agent_wall=60,
        agent_silence=60,
        on_start=started.append,
    )


def conflicted_remote(remote: Path) -> str:
    """A PR (refs/pull/9/head) made on an older main; main moved on. Returns the PR head."""
    old = git(remote, "rev-parse", "HEAD")
    git(remote, "switch", "--quiet", "-c", "pr")
    (remote / "a.txt").write_text("pr\n")
    git(remote, "add", "-A")
    git(remote, "commit", "--quiet", "-m", "feat: the pr")
    head = git(remote, "rev-parse", "HEAD")
    git(remote, "update-ref", "refs/pull/9/head", head)
    git(remote, "switch", "--quiet", "main")
    (remote / "a.txt").write_text("main\n")
    git(remote, "add", "-A")
    git(remote, "commit", "--quiet", "-m", "feat: sibling")
    assert old != git(remote, "rev-parse", "HEAD")
    return head


def test_a_resolver_run_starts_at_the_new_base_and_its_series_is_force_pushed(
    tmp_path: Path, remote: Path
) -> None:
    """The run is based on main's tip; its series replaces the PR branch, leased to the old head."""
    head = conflicted_remote(remote)
    bare = tmp_path / "bare.git"
    subprocess.run(
        ["git", "clone", "--bare", "--quiet", str(remote), str(bare)], check=True
    )
    git(bare, "update-ref", "refs/heads/depot/9-abc", head)
    agent = ScriptedAgent(
        commits=[ScriptedCommit("feat: the pr", {"a.txt": "both"})],
        outcome={"summary": "kept both"},
    )
    runner = make_runner(tmp_path, agent)
    started: list[RunStarted] = []

    report = runner.resolve(resolve_request(remote, head, started))

    result = report.result
    assert isinstance(result, RunSucceeded)
    assert result.base_sha == git(remote, "rev-parse", "main")
    assert [s.run_id for s in started] == [result.run_id]
    assert result.preserved == f"waystation/{result.run_id}"
    clone = tmp_path / "clones" / "o" / "r"
    assert (
        git(clone, "branch", "--list", "depot-resolve/9") == ""
    )  # the input ref is dropped

    pushed = runner.force_push("o/r", result.run_id, str(bare), "depot/9-abc", head)

    assert git(bare, "rev-parse", "depot/9-abc") == pushed
    assert git(bare, "merge-base", "--is-ancestor", "main", "depot/9-abc") == ""
    assert git(clone, "branch", "--list", f"waystation/{result.run_id}") == ""


def test_a_force_push_over_a_branch_that_moved_is_refused(
    tmp_path: Path, remote: Path
) -> None:
    """The lease: a head pushed since the run began is never overwritten."""
    head = conflicted_remote(remote)
    bare = tmp_path / "bare.git"
    subprocess.run(
        ["git", "clone", "--bare", "--quiet", str(remote), str(bare)], check=True
    )
    git(bare, "update-ref", "refs/heads/depot/9-abc", git(remote, "rev-parse", "main"))
    agent = ScriptedAgent(
        commits=[ScriptedCommit("feat: the pr", {"a.txt": "both"})],
        outcome={"summary": "kept both"},
    )
    runner = make_runner(tmp_path, agent)
    run_id = runner.resolve(resolve_request(remote, head, [])).result.run_id
    before = git(bare, "rev-parse", "depot/9-abc")

    with pytest.raises(RunnerError):
        runner.force_push("o/r", run_id, str(bare), "depot/9-abc", head)

    assert git(bare, "rev-parse", "depot/9-abc") == before


def test_a_pr_that_moved_since_it_was_read_is_never_resolved(
    tmp_path: Path, remote: Path
) -> None:
    """A head other than the one asked about is a runner error before anything starts."""
    conflicted_remote(remote)
    started: list[RunStarted] = []
    runner = make_runner(tmp_path, ScriptedAgent(outcome={"summary": "x"}))

    with pytest.raises(RunnerError):
        runner.resolve(resolve_request(remote, "0" * 40, started))

    assert started == []


def test_the_series_changes_name_the_paths_and_carry_the_patch(
    tmp_path: Path, remote: Path
) -> None:
    """A real preserved series reads back its paths (spaces included) and a mailbox patch."""
    agent = ScriptedAgent(
        lines=[json.dumps(GOOD_INIT)],
        commits=[
            ScriptedCommit("ci: a", {".github/workflows/ci.yml": "on: push\n"}),
            ScriptedCommit("feat: b", {"my file.txt": "1"}),
        ],
        outcome=OUTCOME,
    )
    runner = make_runner(tmp_path, agent)
    result = runner.implement(request(remote, [])).result
    assert isinstance(result, RunSucceeded)
    assert result.base_sha is not None

    changes = runner.series_changes("o/r", result.run_id, result.base_sha)

    assert set(changes.paths) == {".github/workflows/ci.yml", "my file.txt"}
    assert "+on: push" in changes.patch


def test_a_push_ignores_the_hosts_global_credential_helpers(
    tmp_path: Path, remote: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A global helper (the host's may point at a missing binary) is never consulted."""
    log = tmp_path / "helper.log"
    helper = tmp_path / "helper.sh"
    helper.write_text(f'#!/bin/sh\necho "$1" >> {log}\n')
    helper.chmod(0o755)
    global_config = tmp_path / "gitconfig"
    global_config.write_text(f"[credential]\n\thelper = {helper}\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_config))
    runner = make_runner(
        tmp_path,
        ScriptedAgent(commits=[ScriptedCommit("feat: a", {"a": "1"})], outcome=OUTCOME),
    )
    result = runner.implement(request(remote, [])).result
    assert isinstance(result, RunSucceeded)

    with _refusing_server() as url, pytest.raises(RunnerError):
        runner.push("o/r", result.run_id, url, "depot/5-abc")

    assert not log.exists()


@contextlib.contextmanager
def _refusing_server() -> Iterator[str]:
    """An HTTP server that answers every request 401, as GitHub does a bad token."""

    class Refuse(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - the stdlib's hook name
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="x"')
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_POST = do_GET  # noqa: N815 - the same refusal for every verb

        def log_message(self, *_args: object) -> None:
            return

    server = http.server.HTTPServer(("127.0.0.1", 0), Refuse)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://x-access-token:SECRET@127.0.0.1:{server.server_port}/o/r.git"
    finally:
        server.shutdown()
        server.server_close()


def run_on_stale_base(
    tmp_path: Path, remote: Path, files: dict[str, str]
) -> tuple[WaystationRunner, str]:
    """A series made on `remote`'s main, which then gains a workflow change."""
    commit_on(remote, {".github/workflows/ci.yml": "v1\n"}, "ci: v1")
    runner = make_runner(
        tmp_path,
        ScriptedAgent(commits=[ScriptedCommit("feat: a", files)], outcome=OUTCOME),
    )
    result = runner.implement(request(remote, [])).result
    assert isinstance(result, RunSucceeded)
    commit_on(remote, {".github/workflows/ci.yml": "v2\n"}, "ci: v2 (renovate)")
    return runner, result.run_id


def test_a_push_lands_after_main_changed_workflows_behind_the_run(
    tmp_path: Path, remote: Path
) -> None:
    """The series is rebased onto the fresh main first, so GitHub sees no workflow drift."""
    runner, run_id = run_on_stale_base(tmp_path, remote, {"a.txt": "1"})
    bare = bare_copy(tmp_path, remote)
    refuse_workflow_drift(bare, tmp_path / "hook.log")

    runner.push("o/r", run_id, str(bare), "depot/5-abc")

    assert git(bare, "merge-base", "--is-ancestor", "main", "depot/5-abc") == ""
    assert git(bare, "log", "--format=%s", "depot/5-abc").splitlines()[0] == "feat: a"
    assert git(bare, "show", "depot/5-abc:.github/workflows/ci.yml") == "v2"
    clone = tmp_path / "clones" / "o" / "r"
    assert git(clone, "branch", "--list", f"waystation/{run_id}") == ""


def test_a_resolvers_force_push_is_rebased_onto_the_fresh_main_too(
    tmp_path: Path, remote: Path
) -> None:
    """The Resolver's push gets the same treatment, and reports the rebased tip."""
    runner, run_id = run_on_stale_base(tmp_path, remote, {"a.txt": "1"})
    bare = bare_copy(tmp_path, remote)
    refuse_workflow_drift(bare, tmp_path / "hook.log")
    git(bare, "update-ref", "refs/heads/depot/5-abc", git(bare, "rev-parse", "main"))

    pushed = runner.force_push(
        "o/r", run_id, str(bare), "depot/5-abc", git(bare, "rev-parse", "main")
    )

    assert git(bare, "rev-parse", "depot/5-abc") == pushed
    assert git(bare, "merge-base", "--is-ancestor", "main", "depot/5-abc") == ""


def test_a_series_that_conflicts_with_the_new_main_is_a_clean_refusal_and_is_kept(
    tmp_path: Path, remote: Path
) -> None:
    """A conflict names the files, not git's output; the series stays in the host clone."""
    runner, run_id = run_on_stale_base(tmp_path, remote, {"a.txt": "mine\n"})
    commit_on(remote, {"a.txt": "theirs\n"}, "feat: sibling")
    bare = bare_copy(tmp_path, remote)

    with pytest.raises(RunnerError) as refused:
        runner.push("o/r", run_id, str(bare), "depot/5-abc")

    assert "`a.txt`" in str(refused.value)
    assert "CONFLICT" not in str(refused.value)
    clone = tmp_path / "clones" / "o" / "r"
    assert git(clone, "branch", "--list", f"waystation/{run_id}")
    assert git(clone, "worktree", "list").count("\n") == 0  # no worktree is left behind
    assert git(bare, "branch", "--list", "depot/5-abc") == ""


def test_a_push_still_refused_for_workflows_is_retried_once_then_refused_cleanly(
    tmp_path: Path, remote: Path
) -> None:
    """Rebase and retry once; then a reason in Depot's words, with no git output."""
    runner, run_id = run_on_stale_base(tmp_path, remote, {"a.txt": "1"})
    bare = bare_copy(tmp_path, remote)
    log = tmp_path / "hook.log"
    refuse_workflow_drift(bare, log, always=True)

    with pytest.raises(WorkflowsRefusedError) as refused:
        runner.push("o/r", run_id, str(bare), "depot/5-abc")

    assert log.read_text().count("pushed") == 2
    assert "default branch" in str(refused.value)
    assert "remote:" not in str(refused.value)
    assert "refusing to allow" not in str(refused.value)


def test_a_series_main_already_has_is_a_clean_refusal_not_an_empty_push(
    tmp_path: Path, remote: Path
) -> None:
    """Rebasing drops commits main already has; a series left empty is never pushed."""
    runner, run_id = run_on_stale_base(tmp_path, remote, {"a.txt": "1"})
    commit_on(remote, {"a.txt": "1"}, "feat: same change landed by hand")
    bare = bare_copy(tmp_path, remote)

    with pytest.raises(RunnerError) as refused:
        runner.push("o/r", run_id, str(bare), "depot/5-abc")

    assert "nothing is left to push" in str(refused.value)
    assert git(bare, "branch", "--list", "depot/5-abc") == ""


def test_a_kept_push_leaves_the_series_in_the_host_clone_and_returns_the_tip(
    tmp_path: Path, remote: Path
) -> None:
    """A series still to be reviewed is pushed but not dropped; the tip is what landed."""
    runner, run_id = run_on_stale_base(tmp_path, remote, {"a.txt": "1"})
    bare = bare_copy(tmp_path, remote)

    tip = runner.push("o/r", run_id, str(bare), "depot/5-abc", keep=True)

    clone = tmp_path / "clones" / "o" / "r"
    assert git(bare, "rev-parse", "depot/5-abc") == tip
    assert git(clone, "branch", "--list", f"waystation/{run_id}")
    runner.drop_series("o/r", run_id)
    assert git(clone, "branch", "--list", f"waystation/{run_id}") == ""


def test_a_pushed_branch_can_be_deleted_from_the_remote(
    tmp_path: Path, remote: Path
) -> None:
    """The review's cleanup: the remote loses the branch, the host clone keeps the series."""
    runner, run_id = run_on_stale_base(tmp_path, remote, {"a.txt": "1"})
    bare = bare_copy(tmp_path, remote)
    runner.push("o/r", run_id, str(bare), "depot/5-abc", keep=True)

    runner.delete_branch("o/r", str(bare), "depot/5-abc")

    clone = tmp_path / "clones" / "o" / "r"
    assert git(bare, "branch", "--list", "depot/5-abc") == ""
    assert git(clone, "branch", "--list", f"waystation/{run_id}")


def test_a_pushed_branchs_diff_is_per_file_against_the_default_branch(
    tmp_path: Path, remote: Path
) -> None:
    """What the pre-PR Assessor reads: each changed file with its patch and counts."""
    files = {".github/workflows/nightly.yml": "on: schedule\n", "a b.txt": "x\ny\n"}
    runner, run_id = run_on_stale_base(tmp_path, remote, files)
    bare = bare_copy(tmp_path, remote)
    tip = runner.push("o/r", run_id, str(bare), "depot/5-abc", keep=True)

    diff = runner.branch_diff("o/r", str(bare), "depot/5-abc", tip)

    by_path = {c.path: c for c in diff.files}
    assert diff.head_sha == tip
    assert set(by_path) == set(files)
    assert by_path["a b.txt"].additions == 2
    assert "+on: schedule" in by_path[".github/workflows/nightly.yml"].patch


def test_a_branch_diff_refuses_a_branch_that_is_not_the_reviewed_head(
    tmp_path: Path, remote: Path
) -> None:
    """The review is of one commit; a branch that moved is not it."""
    runner, run_id = run_on_stale_base(tmp_path, remote, {"a.txt": "1"})
    bare = bare_copy(tmp_path, remote)
    runner.push("o/r", run_id, str(bare), "depot/5-abc", keep=True)

    with pytest.raises(RunnerError, match="is at"):
        runner.branch_diff("o/r", str(bare), "depot/5-abc", "0" * 40)


# --- transcripts (ticket #70) -----------------------------------------------------------


STREAM = [
    json.dumps(GOOD_INIT),
    json.dumps({"type": "assistant", "message": {"content": "thinking"}}),
    json.dumps({"type": "user", "message": {"content": "tool result"}}),
]


def test_a_ticket_run_leaves_every_stream_line_in_order_in_its_transcript(
    tmp_path: Path, remote: Path
) -> None:
    """The transcript is the agent's raw lines, in order, at `<root>/.transcripts/o/r/<run_id>.jsonl`."""
    agent = ScriptedAgent(
        lines=STREAM,
        commits=[ScriptedCommit("feat: a", {"a.txt": "1"})],
        outcome=OUTCOME,
    )
    runner = make_runner(tmp_path, agent)

    report = runner.implement(request(remote, []))

    path = Path(runner.transcript_path("o/r", report.result.run_id))
    assert path == tmp_path / "clones" / ".transcripts" / "o" / "r" / (
        f"{report.result.run_id}.jsonl"
    )
    assert path.read_text().splitlines()[: len(STREAM)] == STREAM


def test_a_run_killed_by_its_wall_clock_still_leaves_its_partial_transcript(
    tmp_path: Path, remote: Path
) -> None:
    """Lines are written as they stream, so a run stopped mid-way keeps what it said."""
    agent = ScriptedAgent(lines=STREAM, linger=True)
    runner = make_runner(tmp_path, agent)
    req = request(remote, [])
    short = ImplementRequest(**{**req.__dict__, "agent_wall": 3, "agent_silence": 3})

    report = runner.implement(short)

    assert isinstance(report.result, RunFailed)
    path = Path(runner.transcript_path("o/r", report.result.run_id))
    assert path.read_text().splitlines() == STREAM


def test_a_token_in_the_environment_never_reaches_the_transcript(
    tmp_path: Path, remote: Path
) -> None:
    """The sandbox token goes in the container's env; no line the agent prints carries it."""
    agent = ScriptedAgent(
        lines=STREAM,
        commits=[ScriptedCommit("feat: a", {"a.txt": "1"})],
        outcome=OUTCOME,
    )
    runner = WaystationRunner(
        root=tmp_path / "clones",
        agent=agent,
        sandbox=lambda _image, token: NoSandbox(
            env={**IDENTITY, "GH_TOKEN": token.value}
        ),
        choose_image=lambda _pin: FAKE_IMAGE,
    )
    req = request(remote, [])
    secret = ImplementRequest(
        **{
            **req.__dict__,
            "sandbox_token": Token(
                value="ghs_SECRETVALUE",
                expires_at=req.sandbox_token.expires_at,
                repositories=("r",),
                permissions={"contents": "read"},
            ),
        }
    )

    runner.implement(secret)

    root = tmp_path / "clones" / ".transcripts"
    files = [p for p in root.rglob("*") if p.is_file()]
    assert files
    assert all("ghs_SECRETVALUE" not in p.read_text() for p in files)


def test_the_assessor_keeps_its_own_transcript_beside_the_run_s(
    tmp_path: Path, remote: Path
) -> None:
    """An Assessor run's lines go to `<run_id>.assessor.jsonl`."""
    runner = make_runner(tmp_path, ScriptedAgent())
    runner.implement(request(remote, []))  # makes the clone
    head = git(tmp_path / "clones" / "o" / "r", "rev-parse", "FETCH_HEAD")
    verdict = {
        "ticket_match": "full",
        "scope_creep": "none",
        "test_integrity": "clean",
        "test_adequacy": "adequate",
        "risk_flags": [],
        "complexity": "low",
        "findings": [],
        "escalate": False,
        "head_sha": head,
        "summary": "ok",
    }
    runner = make_runner(tmp_path, ScriptedAgent(lines=STREAM, outcome=verdict))
    req = request(remote, [])
    assess = AssessRequest(
        repo="o/r",
        pr_number=None,
        branch="main",
        head_sha=head,
        prompt="review",
        model="m",
        sandbox_token=req.sandbox_token,
        fetch_url=str(remote),
        image_pin=None,
        agent_wall=60,
        agent_silence=60,
    )

    report = runner.assess(assess)

    path = Path(runner.transcript_path("o/r", report.result.run_id, assessor=True))
    assert path.name == f"{report.result.run_id}.assessor.jsonl"
    assert path.read_text().splitlines()[: len(STREAM)] == STREAM


def test_pruning_removes_transcripts_older_than_the_cutoff_only(
    tmp_path: Path,
) -> None:
    """Files past 30 days go, newer ones stay."""
    runner = make_runner(tmp_path, ScriptedAgent())
    old = Path(runner.transcript_path("o/r", "aaaa1111"))
    new = Path(runner.transcript_path("o/r", "bbbb2222"))
    old.parent.mkdir(parents=True)
    old.write_text("x\n")
    new.write_text("y\n")
    long_ago = (datetime.now(UTC) - timedelta(days=31)).timestamp()
    os.utime(old, (long_ago, long_ago))

    removed = runner.prune_transcripts(datetime.now(UTC) - timedelta(days=30))

    assert removed == 1
    assert not old.exists()
    assert new.exists()


def test_a_transcript_that_cannot_be_written_does_not_fail_the_run(
    tmp_path: Path, remote: Path
) -> None:
    """The transcript is a record: a full disk or bad path never costs the work."""
    agent = ScriptedAgent(
        lines=STREAM,
        commits=[ScriptedCommit("feat: a", {"a.txt": "1"})],
        outcome=OUTCOME,
    )
    runner = make_runner(tmp_path, agent)
    (tmp_path / "clones").mkdir()
    (tmp_path / "clones" / ".transcripts").write_text("a file, not a directory")

    report = runner.implement(request(remote, []))

    assert isinstance(report.result, RunSucceeded)


def test_only_stdout_lines_are_kept_in_the_transcript(tmp_path: Path) -> None:
    """stderr is not stream-json, so the file stays valid JSONL."""
    transcript = Transcript(tmp_path, "")
    ctx = SimpleNamespace(run_id="aaaa1111")

    transcript.see(ctx, AgentLine("stdout", STREAM[0]))  # type: ignore[arg-type]
    transcript.see(ctx, AgentLine("stderr", "warning: noise"))  # type: ignore[arg-type]

    assert (tmp_path / "aaaa1111.jsonl").read_text() == STREAM[0] + "\n"
