"""What this host remembers between runs: a Max limit wait and a broken image.

A **Limit wait** is host-local, because the limit belongs to this host's Claude account;
it is kept in a small JSON file so a restart does not forget it. The other reason this
host stops claiming, a broken sandbox image, is a host-local latch in the same file: a
run sets it, a successful `depot image build` clears it. `depot status` reads both, the
webhook's on/off and last verified delivery, and the last poll.
"""

import json
import os
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol


@dataclass(frozen=True)
class LimitWait:
    """A Limit wait: claiming stops until `until`, because of the limit named in `message`."""

    until: datetime
    message: str


@dataclass(frozen=True)
class ImageBroken:
    """The image-broken latch: claiming stops until a build passes its smoke check."""

    reason: str
    at: datetime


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

    def image_broken(self) -> ImageBroken | None:
        """The image-broken latch, or None when the image is not known to be broken."""
        ...

    def set_image_broken(self, broken: ImageBroken) -> None:
        """Latch the image as broken; claiming stops until it is cleared."""
        ...

    def clear_image_broken(self) -> None:
        """Release the latch, because a build passed its smoke check."""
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

    def transcript_prune_error(self) -> str | None:
        """Why the last prune of old run transcripts failed, or None when it did not."""
        ...

    def set_transcript_prune_error(self, error: str | None) -> None:
        """Record why a prune failed, or (None) that the latest one passed."""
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
        self._broken: ImageBroken | None = None
        self._webhook = WebhookState()
        self._last_poll: datetime | None = None
        self._prune_error: str | None = None

    def limit_wait(self, now: datetime) -> LimitWait | None:
        """The wait, unless it has passed."""
        wait = self._wait
        return wait if wait is not None and wait.until > now else None

    def start_limit_wait(self, wait: LimitWait) -> None:
        """Keep the later of this wait and any already held."""
        if self._wait is None or wait.until > self._wait.until:
            self._wait = wait

    def image_broken(self) -> ImageBroken | None:
        """The latch, if set."""
        return self._broken

    def set_image_broken(self, broken: ImageBroken) -> None:
        """Set the latch; the first reason stands until it is cleared."""
        if self._broken is None:
            self._broken = broken

    def clear_image_broken(self) -> None:
        """Release the latch."""
        self._broken = None

    def webhook(self) -> WebhookState:
        """The receiver's state."""
        return self._webhook

    def set_webhook_listening(self, port: int | None) -> None:
        """Record the listening port, or that the receiver stopped."""
        self._webhook = replace(self._webhook, listening_port=port)

    def record_webhook_delivery(self, at: datetime) -> None:
        """Keep the time of the latest verified delivery."""
        self._webhook = replace(self._webhook, last_delivery=at)

    def transcript_prune_error(self) -> str | None:
        """Why the last prune failed, if it did."""
        return self._prune_error

    def set_transcript_prune_error(self, error: str | None) -> None:
        """Keep why the last prune failed, or clear it."""
        self._prune_error = error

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
        self._broken = self._read_broken(data)
        try:
            hook = data["webhook"]
            delivered = hook.get("last_delivery")
            self._webhook = WebhookState(
                listening_port=hook.get("listening_port"),
                last_delivery=datetime.fromisoformat(delivered) if delivered else None,
            )
        except (ValueError, KeyError, TypeError, AttributeError):
            self._webhook = WebhookState()
        error = data.get("transcript_prune_error") if isinstance(data, dict) else None
        self._prune_error = error if isinstance(error, str) else None
        try:
            self._last_poll = datetime.fromisoformat(data["last_poll"])
        except (ValueError, KeyError, TypeError):
            self._last_poll = None

    @staticmethod
    def _read_broken(data: dict[str, Any]) -> ImageBroken | None:
        try:
            latch = data["image_broken"]
            return ImageBroken(
                reason=str(latch["reason"]), at=datetime.fromisoformat(latch["at"])
            )
        except (ValueError, KeyError, TypeError):
            return None

    def _reload_broken(self) -> None:
        """Take the latch from the file: `depot image build` clears it from another process."""
        try:
            self._broken = self._read_broken(json.loads(self._path.read_text()))
        except (OSError, ValueError):
            self._broken = None

    def image_broken(self) -> ImageBroken | None:
        """The latch as the file holds it now, so a build in another process counts."""
        self._reload_broken()
        return self._broken

    def set_image_broken(self, broken: ImageBroken) -> None:
        """Set the latch and write it down."""
        self._reload_broken()
        super().set_image_broken(broken)
        self._write(keep_latch=True)

    def clear_image_broken(self) -> None:
        """Release the latch and write that down."""
        super().clear_image_broken()
        self._write(keep_latch=True)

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

    def set_transcript_prune_error(self, error: str | None) -> None:
        """Record the prune's failure (or its passing) and write it down."""
        super().set_transcript_prune_error(error)
        self._write()

    def record_poll(self, at: datetime) -> None:
        """Record the poll and write it down."""
        super().record_poll(at)
        self._write()

    def _write(self, *, keep_latch: bool = False) -> None:
        # The latch is cleared by another process, so any other write takes it from the
        # file first and never resurrects it. Setting or clearing it is what changes it.
        if not keep_latch:
            self._reload_broken()
        data: dict[str, object] = {}
        if self._broken is not None:
            data["image_broken"] = {
                "reason": self._broken.reason,
                "at": self._broken.at.isoformat(),
            }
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
        if self._prune_error is not None:
            data["transcript_prune_error"] = self._prune_error
        if self._last_poll is not None:
            data["last_poll"] = self._last_poll.isoformat()
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.write_text(json.dumps(data))
