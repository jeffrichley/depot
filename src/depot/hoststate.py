"""What this host remembers between runs: a Max limit wait.

A **Limit wait** is host-local, because the limit belongs to this host's Claude account;
it is kept in a small JSON file so a restart does not forget it. `depot status` reads
the same value, the webhook's on/off and last verified delivery, and the last poll. The other reason this host stops claiming, a broken image, lives on
GitHub as an issue and is read through the Forge.
"""

import json
import os
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Protocol


@dataclass(frozen=True)
class LimitWait:
    """A Limit wait: claiming stops until `until`, because of the limit named in `message`."""

    until: datetime
    message: str


@dataclass(frozen=True)
class WebhookState:
    """The webhook: its port while `depot watch` listens, and the last verified delivery."""

    listening_port: int | None = None
    last_delivery: datetime | None = None


class HostState(Protocol):
    """The host's own memory."""

    def limit_wait(self, now: datetime) -> LimitWait | None:
        """The Limit wait in force at `now`, or None when none is or it has passed."""
        ...

    def start_limit_wait(self, wait: LimitWait) -> None:
        """Start a Limit wait until `wait.until`; a later reset time replaces an earlier."""
        ...

    def webhook(self) -> WebhookState:
        """Whether the receiver is listening and when it last verified a delivery."""
        ...

    def set_webhook_listening(self, port: int | None) -> None:
        """Record that the receiver listens on `port`, or (None) that it stopped."""
        ...

    def record_webhook_delivery(self, at: datetime) -> None:
        """Record the time of a delivery whose signature verified."""
        ...

    # --- depot status (ticket #39) ---

    def record_poll(self, at: datetime) -> None:
        """Record that the daemon started a poll at `at`."""
        ...

    def last_poll(self) -> datetime | None:
        """When the daemon last started a poll, or None if it never has."""
        ...


class MemoryHostState:
    """A `HostState` held in memory, for tests."""

    def __init__(self) -> None:
        """Start with no Limit wait."""
        self._wait: LimitWait | None = None
        self._webhook = WebhookState()
        self._last_poll: datetime | None = None

    def limit_wait(self, now: datetime) -> LimitWait | None:
        """The wait, unless it has passed."""
        wait = self._wait
        return wait if wait is not None and wait.until > now else None

    def start_limit_wait(self, wait: LimitWait) -> None:
        """Keep the later of this wait and any already held."""
        if self._wait is None or wait.until > self._wait.until:
            self._wait = wait

    def webhook(self) -> WebhookState:
        """The receiver's state."""
        return self._webhook

    def set_webhook_listening(self, port: int | None) -> None:
        """Record the listening port, or that the receiver stopped."""
        self._webhook = replace(self._webhook, listening_port=port)

    def record_webhook_delivery(self, at: datetime) -> None:
        """Keep the time of the latest verified delivery."""
        self._webhook = replace(self._webhook, last_delivery=at)

    def record_poll(self, at: datetime) -> None:
        """Keep the time of the latest poll."""
        self._last_poll = at

    def last_poll(self) -> datetime | None:
        """The latest poll."""
        return self._last_poll


def default_path() -> Path:
    """`host.json` under Depot's XDG state home."""
    state = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(state) / "depot" / "host.json"


class FileHostState(MemoryHostState):
    """A `HostState` that survives a restart in a JSON file."""

    def __init__(self, path: Path | None = None) -> None:
        """Read `path` (default: the XDG state file) for what it holds."""
        super().__init__()
        self._path = path or default_path()
        try:
            data = json.loads(self._path.read_text())
        except (OSError, ValueError):
            return
        try:
            self._wait = LimitWait(
                until=datetime.fromisoformat(data["limit_wait"]["until"]),
                message=str(data["limit_wait"]["message"]),
            )
        except (ValueError, KeyError, TypeError):
            self._wait = None
        try:
            hook = data["webhook"]
            delivered = hook.get("last_delivery")
            self._webhook = WebhookState(
                listening_port=hook.get("listening_port"),
                last_delivery=datetime.fromisoformat(delivered) if delivered else None,
            )
        except (ValueError, KeyError, TypeError, AttributeError):
            self._webhook = WebhookState()
        try:
            self._last_poll = datetime.fromisoformat(data["last_poll"])
        except (ValueError, KeyError, TypeError):
            self._last_poll = None

    def start_limit_wait(self, wait: LimitWait) -> None:
        """Keep the later wait and write it down."""
        super().start_limit_wait(wait)
        self._write()

    def set_webhook_listening(self, port: int | None) -> None:
        """Record the listening port and write it down."""
        super().set_webhook_listening(port)
        self._write()

    def record_webhook_delivery(self, at: datetime) -> None:
        """Record the delivery and write it down."""
        super().record_webhook_delivery(at)
        self._write()

    def record_poll(self, at: datetime) -> None:
        """Record the poll and write it down."""
        super().record_poll(at)
        self._write()

    def _write(self) -> None:
        data: dict[str, object] = {}
        if self._wait is not None:
            data["limit_wait"] = {
                "until": self._wait.until.isoformat(),
                "message": self._wait.message,
            }
        last = self._webhook.last_delivery
        data["webhook"] = {
            "listening_port": self._webhook.listening_port,
            "last_delivery": last.isoformat() if last else None,
        }
        if self._last_poll is not None:
            data["last_poll"] = self._last_poll.isoformat()
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.write_text(json.dumps(data))
