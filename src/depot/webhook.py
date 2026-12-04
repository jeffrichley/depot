"""The webhook receiver: a signed GitHub event is only a wake-up.

A small HTTP listener inside `depot watch`. A delivery whose `X-Hub-Signature-256`
verifies, from a Watch list repo, of a kind that can change what a poll would do,
triggers the daemon's `Wake` so it polls now. Nothing else follows from a webhook:
polling stays the fallback and GitHub the only source of truth, so a missed, late or
duplicated delivery changes nothing, and a burst of them is one poll because a trigger
is a flag, not a count.
"""

import hashlib
import hmac
import json
import logging
import threading
from collections.abc import Callable, Mapping
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import TracebackType
from typing import Protocol, Self, runtime_checkable

from depot.config import ConfigError, HostConfig
from depot.hoststate import HostState

log = logging.getLogger("depot.webhook")

BIND_HOST = "127.0.0.1"  # Tailscale Funnel proxies to loopback; nothing else connects
MAX_BODY = 25 * 1024 * 1024  # GitHub's own cap on a payload

# Issue actions that change what a poll sees; every `issue_comment` and
# `pull_request` wakes, whatever the action.
ISSUE_ACTIONS = frozenset({"labeled", "unlabeled", "edited", "closed"})
ALWAYS_WAKE = frozenset({"issue_comment", "pull_request", "status"})
CHECK_EVENTS = frozenset({"check_suite", "check_run"})


@runtime_checkable
class Trigger(Protocol):
    """What a delivery pokes: the daemon's `Wake`."""

    def trigger(self) -> None:
        """Wake the daemon now."""
        ...


def sign(secret: str, body: bytes) -> str:
    """The `X-Hub-Signature-256` value GitHub sends for `body`."""
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def verify_signature(secret: str, body: bytes, header: str | None) -> bool:
    """Whether `header` is the HMAC of `body` under `secret`, in constant time."""
    return header is not None and hmac.compare_digest(sign(secret, body), header)


def wakes_poll(event: str, payload: Mapping[str, object]) -> bool:
    """Whether this event can change what the next poll does."""
    action = payload.get("action")
    if event in ALWAYS_WAKE:
        return True
    if event == "issues":
        return action in ISSUE_ACTIONS
    if event in CHECK_EVENTS:
        return action == "completed"
    if event == "push":
        repo = payload.get("repository")
        default = repo.get("default_branch") if isinstance(repo, dict) else None
        return default is not None and payload.get("ref") == f"refs/heads/{default}"
    return False


class WebhookReceiver:
    """The listener: `handle` decides, the HTTP server only carries bytes to it."""

    def __init__(  # noqa: PLR0913 - the injected pieces of the receiver
        self,
        *,
        port: int,
        secret: str,
        load_host: Callable[[], HostConfig],
        wake: Trigger,
        host_state: HostState,
        clock: Callable[[], datetime],
    ) -> None:
        """Wire the receiver; nothing listens until `__enter__`."""
        self._port = port
        self._secret = secret
        self._load_host = load_host
        self._wake = wake
        self._host_state = host_state
        self._clock = clock
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        """The bound port (the real one when constructed with port 0)."""
        return self._server.server_address[1] if self._server else self._port

    def handle(self, headers: Mapping[str, str], body: bytes) -> HTTPStatus:
        """One delivery: 401 unless signed, else wake a poll when it is worth one."""
        headers = {name.lower(): value for name, value in headers.items()}
        if not verify_signature(self._secret, body, headers.get("x-hub-signature-256")):
            log.warning("webhook: dropped a delivery with a bad or missing signature")
            return HTTPStatus.UNAUTHORIZED
        self._host_state.record_webhook_delivery(self._clock())
        try:
            payload = json.loads(body)
        except ValueError:
            return HTTPStatus.BAD_REQUEST
        if not isinstance(payload, dict):
            return HTTPStatus.BAD_REQUEST
        event = headers.get("x-github-event", "")
        repo = payload.get("repository")
        name = repo.get("full_name") if isinstance(repo, dict) else None
        try:
            watched = name in self._load_host().repos
        except ConfigError:
            watched = False  # an invalid host file claims nothing, so nothing to wake
        if not watched or not wakes_poll(event, payload):
            return HTTPStatus.OK
        log.info("webhook: %s on %s wakes a poll", event, name)
        self._wake.trigger()
        return HTTPStatus.ACCEPTED

    def __enter__(self) -> Self:
        """Bind the port and serve on a background thread.

        Raises:
            OSError: The port cannot be bound.
        """
        receiver = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                if length > MAX_BODY:
                    status = HTTPStatus.REQUEST_ENTITY_TOO_LARGE
                else:
                    status = receiver.handle(
                        dict(self.headers), self.rfile.read(length)
                    )
                self.send_response(status)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *_args: object) -> None:
                """Keep the server quiet; `handle` logs what matters."""

        self._server = ThreadingHTTPServer((BIND_HOST, self._port), Handler)
        self._host_state.set_webhook_listening(self.port)
        self._thread = threading.Thread(
            target=self._server.serve_forever, name="depot-webhook", daemon=True
        )
        self._thread.start()
        return self

    def __exit__(
        self,
        _exc_type: type[BaseException] | None,
        _exc: BaseException | None,
        _tb: TracebackType | None,
    ) -> None:
        """Stop listening and record it."""
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join()
            self._thread = None
        self._host_state.set_webhook_listening(None)
