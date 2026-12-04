"""Webhooks wake the daemon: a signed event makes `depot watch` poll now, nothing more.

Driven through `depot watch` and `depot check` with FakeForge and FakeRunner; the
listener is real, on loopback, so a test posts to it the way GitHub would.
"""

import json
import socket
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from contextlib import closing
from datetime import UTC, datetime
from http import HTTPStatus
from pathlib import Path

import pytest
from typer.testing import CliRunner

from depot.check import Services
from depot.cli import app
from depot.config import HostConfig, load_host_config
from depot.forge.base import TicketState
from depot.hoststate import MemoryHostState
from depot.runner.fake import FakeRunner
from depot.watch import Daemon, TimerWake
from depot.webhook import WebhookReceiver, sign
from watch_world import (
    REPO,
    InlineExecutor,
    TriggerWake,
    WatchWorld,
    make_watch_world,
)

SECRET = "s3cret"


@pytest.fixture(autouse=True)
def _secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEPOT_WEBHOOK_SECRET", SECRET)


@pytest.fixture
def world(cli: CliRunner, clock: Callable[[], datetime], tmp_path: Path) -> WatchWorld:
    made = make_watch_world(cli, clock, tmp_path)
    made.wake = TriggerWake()
    return made


def free_port() -> int:
    with closing(socket.socket()) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def post(
    port: int,
    event: str,
    payload: dict[str, object],
    *,
    secret: str | None = SECRET,
    signature: str | None = None,
) -> int:
    """Deliver an event the way GitHub does; returns the HTTP status."""
    body = json.dumps(payload).encode()
    headers = {"X-GitHub-Event": event}
    if signature is not None:
        headers["X-Hub-Signature-256"] = signature
    elif secret is not None:
        headers["X-Hub-Signature-256"] = sign(secret, body)
    request = urllib.request.Request(  # noqa: S310 - loopback http
        f"http://127.0.0.1:{port}/", data=body, headers=headers, method="POST"
    )
    try:
        with urllib.request.urlopen(request, timeout=5) as response:  # noqa: S310 - loopback http
            return int(response.status)
    except urllib.error.HTTPError as error:
        return error.code


def labeled(repo: str = REPO) -> dict[str, object]:
    return {"action": "labeled", "repository": {"full_name": repo}}


def deliver_during_watch(
    world: WatchWorld,
    deliveries: Callable[[int], list[int]],
) -> tuple[int, list[int]]:
    """Run `depot watch` for two polls; between them, make `deliveries` to the listener."""
    port = free_port()
    world.write_config(
        f'repos = ["{REPO}"]\nmax_concurrency = 2\npoll_interval = 7\nwebhook_port = {port}\n'
    )
    statuses: list[int] = []
    world.wake.actions.append(lambda: statuses.extend(deliveries(port)))
    code, _ = world.watch(polls=2)
    return code, statuses


# --- signature and Watch list -----------------------------------------------------------


def test_a_signed_issue_labeled_event_triggers_the_wake(world: WatchWorld) -> None:
    """A signed `issues.labeled` event from a Watch list repo wakes a poll."""
    _, statuses = deliver_during_watch(
        world, lambda port: [post(port, "issues", labeled())]
    )

    assert statuses == [HTTPStatus.ACCEPTED]
    assert world.wake.triggers == 1


@pytest.mark.parametrize("signature", [None, "sha256=deadbeef", "bogus"])
def test_a_bad_or_missing_signature_is_401_and_wakes_nothing(
    world: WatchWorld, signature: str | None
) -> None:
    """Unsigned and wrongly signed deliveries are dropped with 401."""
    _, statuses = deliver_during_watch(
        world,
        lambda port: [
            post(port, "issues", labeled(), secret=None, signature=signature)
        ],
    )

    assert statuses == [HTTPStatus.UNAUTHORIZED]
    assert world.wake.triggers == 0
    assert world.host_state.webhook().last_delivery is None


def test_an_event_signed_with_another_secret_is_401(world: WatchWorld) -> None:
    """A signature made with the wrong secret does not verify."""
    _, statuses = deliver_during_watch(
        world, lambda port: [post(port, "issues", labeled(), secret="other")]
    )

    assert statuses == [HTTPStatus.UNAUTHORIZED]
    assert world.wake.triggers == 0


def test_events_from_repos_off_the_watch_list_are_ignored(world: WatchWorld) -> None:
    """A verified delivery for a repo Depot does not watch wakes nothing."""
    _, statuses = deliver_during_watch(
        world, lambda port: [post(port, "issues", labeled("someone/else"))]
    )

    assert statuses == [HTTPStatus.OK]
    assert world.wake.triggers == 0


@pytest.mark.parametrize(
    ("event", "payload"),
    [
        ("issues", {"action": "labeled"}),
        ("issues", {"action": "edited"}),
        ("issues", {"action": "unlabeled"}),
        ("issues", {"action": "closed"}),
        ("issue_comment", {"action": "created"}),
        ("pull_request", {"action": "synchronize"}),
        ("check_suite", {"action": "completed"}),
        ("check_run", {"action": "completed"}),
        ("status", {"state": "success"}),
        (
            "push",
            {"ref": "refs/heads/main", "repository": {"default_branch": "main"}},
        ),
    ],
)
def test_the_events_that_change_a_poll_wake_it(
    world: WatchWorld, event: str, payload: dict[str, object]
) -> None:
    """Each event kind the ticket names wakes a poll."""
    full = {
        **payload,
        "repository": {"full_name": REPO, **payload.get("repository", {})},
    }  # type: ignore[call-overload]  # payload values are `object`; `repository` is a dict in every case

    _, statuses = deliver_during_watch(world, lambda port: [post(port, event, full)])

    assert statuses == [HTTPStatus.ACCEPTED]
    assert world.wake.triggers == 1


@pytest.mark.parametrize(
    ("event", "payload"),
    [
        ("issues", {"action": "opened"}),
        ("check_run", {"action": "created"}),
        ("check_suite", {"action": "requested"}),
        ("ping", {}),
        ("star", {"action": "created"}),
        (
            "push",
            {"ref": "refs/heads/feature", "repository": {"default_branch": "main"}},
        ),
    ],
)
def test_other_events_are_acknowledged_but_wake_nothing(
    world: WatchWorld, event: str, payload: dict[str, object]
) -> None:
    """Events that cannot change a poll are not worth one."""
    full = {
        **payload,
        "repository": {"full_name": REPO, **payload.get("repository", {})},
    }  # type: ignore[call-overload]  # payload values are `object`; `repository` is a dict in every case

    _, statuses = deliver_during_watch(world, lambda port: [post(port, event, full)])

    assert statuses == [HTTPStatus.OK]
    assert world.wake.triggers == 0


def test_a_signed_body_that_is_not_json_is_a_bad_request(world: WatchWorld) -> None:
    """A verified delivery with an unreadable payload is 400 and wakes nothing."""

    def garbage(port: int) -> list[int]:
        body = b"not json"
        request = urllib.request.Request(  # noqa: S310 - loopback http
            f"http://127.0.0.1:{port}/",
            data=body,
            headers={"X-Hub-Signature-256": sign(SECRET, body)},
            method="POST",
        )
        try:
            urllib.request.urlopen(request, timeout=5)  # noqa: S310 - loopback http
        except urllib.error.HTTPError as error:
            return [error.code]
        return [200]

    _, statuses = deliver_during_watch(world, garbage)

    assert statuses == [HTTPStatus.BAD_REQUEST]
    assert world.wake.triggers == 0


# --- a wake, not a source of truth -------------------------------------------------------


def test_a_burst_of_events_causes_one_poll(
    clock: Callable[[], datetime], tmp_path: Path
) -> None:
    """Many deliveries while the daemon sleeps are one wake-up, so one poll."""
    world = make_watch_world(CliRunner(), clock, tmp_path)
    wake = TimerWake()
    polls: list[int] = []
    burst_sent = threading.Event()

    def step(_ctx: object) -> None:
        polls.append(1)
        if len(polls) == 1:
            assert burst_sent.wait(timeout=5)  # the burst lands during a poll

    stop = threading.Event()
    host_state = MemoryHostState()
    daemon = Daemon(
        load_host=lambda: load_host_config(world.config),
        forge=world.forge,
        runner=FakeRunner(),
        host_name="h",
        host_state=host_state,
        clock=clock,
        executor=InlineExecutor(),
        wake=wake,
        steps=[step],
    )
    receiver = WebhookReceiver(
        port=0,
        secret=SECRET,
        load_host=lambda: load_host_config(world.config),
        wake=wake,
        host_state=host_state,
        clock=clock,
    )
    with receiver:
        thread = threading.Thread(target=daemon.serve, args=(stop, lambda: 30.0))
        thread.start()
        wait_for(lambda: len(polls) == 1)
        statuses = [post(receiver.port, "issues", labeled()) for _ in range(10)]
        burst_sent.set()
        wait_for(lambda: len(polls) == 2)
        time.sleep(0.3)  # long enough for a wrongly separate third poll
        polled = len(polls)
        stop.set()
        wake.trigger()
        thread.join(timeout=5)

    assert statuses == [HTTPStatus.ACCEPTED] * 10
    assert polled == 2  # the first poll, then one for the whole burst


def wait_for(condition: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 5
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


def test_polling_does_everything_when_the_listener_cannot_start(
    world: WatchWorld,
) -> None:
    """A port already taken means no webhooks, and the daemon still claims and opens PRs."""
    world.add_ticket(1)
    with closing(socket.socket()) as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        world.write_config(
            f'repos = ["{REPO}"]\nmax_concurrency = 2\n'
            f"webhook_port = {taken.getsockname()[1]}\n"
        )

        code, _ = world.watch()

    assert code == 0
    assert world.state(1) is TicketState.IN_REVIEW
    assert world.host_state.webhook().listening_port is None


def test_polling_does_everything_when_the_secret_is_unset(
    world: WatchWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A webhook_port with no secret leaves webhooks off; polling is unaffected."""
    monkeypatch.delenv("DEPOT_WEBHOOK_SECRET")
    world.add_ticket(1)
    world.write_config(f'repos = ["{REPO}"]\nwebhook_port = {free_port()}\n')

    code, _ = world.watch()

    assert code == 0
    assert world.state(1) is TicketState.IN_REVIEW
    assert world.host_state.webhook().listening_port is None


def test_a_wake_that_cannot_be_triggered_leaves_webhooks_off(
    world: WatchWorld,
) -> None:
    """With no way to wake the daemon, the listener is not started and polling goes on."""
    from watch_world import ScriptedWake

    world.wake = ScriptedWake()  # type: ignore[assignment]  # no `trigger`
    world.add_ticket(1)
    world.write_config(f'repos = ["{REPO}"]\nwebhook_port = {free_port()}\n')

    code, _ = world.watch()

    assert code == 0
    assert world.state(1) is TicketState.IN_REVIEW
    assert world.host_state.webhook().listening_port is None


def test_a_ticket_labelled_between_polls_is_claimed_by_the_woken_poll(
    world: WatchWorld,
) -> None:
    """The wake leads to a poll, and the poll finds the Ticket on GitHub."""

    def label_then_deliver(port: int) -> list[int]:
        world.add_ticket(1)
        return [post(port, "issues", labeled())]

    code, _ = deliver_during_watch(world, label_then_deliver)

    assert code == 0
    assert world.wake.triggers == 1
    assert world.state(1) is TicketState.IN_REVIEW


# --- what `depot status` reads -----------------------------------------------------------


def test_the_host_state_shows_the_listener_and_the_last_verified_delivery(
    world: WatchWorld, clock: Callable[[], datetime]
) -> None:
    """While the daemon listens the port is recorded with the time of the last delivery."""
    seen: list[tuple[int | None, datetime | None]] = []

    def record(port: int) -> list[int]:
        post(port, "issues", labeled())
        state = world.host_state.webhook()
        seen.append((state.listening_port, state.last_delivery))
        return []

    deliver_during_watch(world, record)

    (port, delivered) = seen[0]
    assert port is not None
    assert delivered == clock()
    assert world.host_state.webhook().listening_port is None  # stopped with the daemon
    assert world.host_state.webhook().last_delivery == clock()


def test_the_host_state_survives_a_restart(tmp_path: Path) -> None:
    """The file-backed state keeps the last delivery and the port across processes."""
    from depot.hoststate import FileHostState

    path = tmp_path / "host.json"
    first = FileHostState(path)
    first.set_webhook_listening(8787)
    first.record_webhook_delivery(datetime(2026, 12, 3, 12, 0, tzinfo=UTC))

    again = FileHostState(path).webhook()

    assert again.listening_port == 8787
    assert again.last_delivery == datetime(2026, 12, 3, 12, 0, tzinfo=UTC)


# --- depot check -------------------------------------------------------------------------


@pytest.fixture
def listening() -> Iterator[int]:
    with closing(socket.socket()) as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        yield int(sock.getsockname()[1])


def run_check(world: WatchWorld, config: str) -> dict[str, str]:
    world.write_config(config)
    result = world.cli.invoke(
        app,
        ["check", "--config", str(world.config), "--json"],
        obj=Services(forge=world.forge),
    )
    checks = json.loads(result.output)["checks"]
    return {
        c["name"]: c["status"]
        for c in checks
        if c["repo"] == "(host)" and c["name"].startswith("webhook")
    }


def test_check_reports_the_webhook_off_when_no_port_is_set(world: WatchWorld) -> None:
    """With `webhook_port` unset the check says the webhook is off, and passes."""
    assert run_check(world, f'repos = ["{REPO}"]\n') == {"webhook": "ok"}


def test_check_passes_with_the_secret_set_and_the_port_answering(
    world: WatchWorld, listening: int
) -> None:
    """Secret present and something listening on the port: both ok."""
    got = run_check(world, f'repos = ["{REPO}"]\nwebhook_port = {listening}\n')

    assert got == {"webhook secret": "ok", "webhook listener": "ok"}


def test_check_fails_without_the_secret(
    world: WatchWorld, listening: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A configured port with no DEPOT_WEBHOOK_SECRET fails the check."""
    monkeypatch.delenv("DEPOT_WEBHOOK_SECRET")

    got = run_check(world, f'repos = ["{REPO}"]\nwebhook_port = {listening}\n')

    assert got["webhook secret"] == "fail"


def test_check_fails_when_nothing_listens_on_the_port(world: WatchWorld) -> None:
    """An unreachable local port is a failed check."""
    got = run_check(world, f'repos = ["{REPO}"]\nwebhook_port = {free_port()}\n')

    assert got["webhook listener"] == "fail"


def test_a_webhook_port_outside_the_range_is_an_invalid_host_config() -> None:
    """The host file rejects a port that cannot exist."""
    with pytest.raises(ValueError, match="webhook_port"):
        HostConfig.model_validate({"repos": [REPO], "webhook_port": 70000})
