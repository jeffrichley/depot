"""What this host remembers between runs: a Max limit wait.

A **Limit wait** is host-local, because the limit belongs to this host's Claude account;
it is kept in a small JSON file so a restart does not forget it. `depot status` reads
the same value. The other reason this host stops claiming, a broken image, lives on
GitHub as an issue and is read through the Forge.
"""

import json
import os
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Protocol


@dataclass(frozen=True)
class LimitWait:
    """Claiming is paused until `until`, because of the limit named in `message`."""

    until: datetime
    message: str


class HostState(Protocol):
    """The host's own memory."""

    def limit_wait(self, now: datetime) -> LimitWait | None:
        """The Limit wait in force at `now`, or None when none is or it has passed."""
        ...

    def start_limit_wait(self, wait: LimitWait) -> None:
        """Pause claiming until `wait.until`; a later reset time replaces an earlier."""
        ...


class MemoryHostState:
    """A `HostState` held in memory, for tests."""

    def __init__(self) -> None:
        """Start with no Limit wait."""
        self._wait: LimitWait | None = None

    def limit_wait(self, now: datetime) -> LimitWait | None:
        """The wait, unless it has passed."""
        wait = self._wait
        return wait if wait is not None and wait.until > now else None

    def start_limit_wait(self, wait: LimitWait) -> None:
        """Keep the later of this wait and any already held."""
        if self._wait is None or wait.until > self._wait.until:
            self._wait = wait


def default_path() -> Path:
    """`host.json` under Depot's XDG state home."""
    state = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(state) / "depot" / "host.json"


class FileHostState(MemoryHostState):
    """A `HostState` that survives a restart in a JSON file."""

    def __init__(self, path: Path | None = None) -> None:
        """Read `path` (default: the XDG state file) if it holds a wait."""
        super().__init__()
        self._path = path or default_path()
        try:
            data = json.loads(self._path.read_text())
            self._wait = LimitWait(
                until=datetime.fromisoformat(data["limit_wait"]["until"]),
                message=str(data["limit_wait"]["message"]),
            )
        except (OSError, ValueError, KeyError, TypeError):
            self._wait = None

    def start_limit_wait(self, wait: LimitWait) -> None:
        """Keep the later wait and write it down."""
        super().start_limit_wait(wait)
        if self._wait is None:  # pragma: no cover - set one line above
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.write_text(
            json.dumps(
                {
                    "limit_wait": {
                        "until": self._wait.until.isoformat(),
                        "message": self._wait.message,
                    }
                }
            )
        )
