"""Spotting a Claude Max limit hit in agent output, and when it resets.

Claude Code prints `You've hit your session limit · resets 3:45pm` (or `weekly`,
`Opus`, `Sonnet`; the weekly reset reads `resets Mon 12:00am`) and stops. Waystation has
no limit failure of its own, so Depot reads the text: raw agent lines as they stream, and
the failure's output tails as a second look.

UNVERIFIED: the exit code and the exact stream-json shape of a real limit stop have not
been captured (research: depot#5). Capture one and pin it in `tests/test_limits.py`. The
reset's time zone is the one the sandbox printed it in, which is UTC unless the image
sets `TZ`; `LIMIT_TIMEZONE` says so in one place.
"""

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo

LIMIT_TIMEZONE: tzinfo = UTC
# When a hit names no reset time we can read, wait this long before claiming again.
FALLBACK_WAIT = timedelta(hours=1)
# How far past the hit text the reset time may sit.
RESET_WINDOW = 80

HIT_PATTERN = re.compile(r"You.ve hit your (?P<kind>[A-Za-z]+(?: [A-Za-z]+)?) limit")
RESET_PATTERN = re.compile(
    r"resets\s+(?:(?P<day>mon|tue|wed|thu|fri|sat|sun)[a-z]*\s+)?"
    r"(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<half>[ap])m",
    re.IGNORECASE,
)
WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


@dataclass(frozen=True)
class LimitHit:
    """A limit hit: which limit, and when claiming may resume."""

    kind: str
    resumes_at: datetime
    message: str


def limit_message_in_line(raw: str) -> str | None:
    """The limit-hit text in one raw agent output line, or None.

    A stream-json line counts only when it is an error `result`: an agent's own text
    that quotes the message must not start a Limit wait. A line that is not JSON counts
    as it stands.
    """
    try:
        line = json.loads(raw)
    except json.JSONDecodeError:
        return raw if HIT_PATTERN.search(raw) else None
    if not isinstance(line, dict):
        return None
    if line.get("type") != "result" or not line.get("is_error"):
        return None
    text = str(line.get("result", ""))
    return text if HIT_PATTERN.search(text) else None


def find_limit_hit(text: str, now: datetime) -> LimitHit | None:
    """Read a limit hit out of `text`, or None when it holds none."""
    hit = HIT_PATTERN.search(text)
    if hit is None:
        return None
    window = text[hit.end() : hit.end() + RESET_WINDOW]
    return LimitHit(
        kind=hit.group("kind"),
        resumes_at=_reset_time(window, now) or now + FALLBACK_WAIT,
        message=text[hit.start() : hit.end() + RESET_WINDOW].splitlines()[0],
    )


def _reset_time(window: str, now: datetime) -> datetime | None:
    reset = RESET_PATTERN.search(window)
    if reset is None:
        return None
    hour = int(reset.group("hour"))
    if not 1 <= hour <= 12:  # noqa: PLR2004 - a 12-hour clock
        return None
    hour = hour % 12 + (12 if reset.group("half").lower() == "p" else 0)
    local_now = now.astimezone(LIMIT_TIMEZONE)
    start = local_now.replace(
        hour=hour, minute=int(reset.group("minute") or 0), second=0, microsecond=0
    )
    day = reset.group("day")
    for ahead in range(8):
        candidate = start + timedelta(days=ahead)
        if candidate <= local_now:
            continue
        if day is None or WEEKDAYS[candidate.weekday()] == day.lower():
            return candidate.astimezone(UTC)
    return None  # pragma: no cover - a weekday recurs within 8 days


class LimitWatch:
    """Remembers the last limit-hit message among the raw lines it is shown."""

    def __init__(self) -> None:
        """Start having seen nothing."""
        self.message: str | None = None

    def see(self, raw: str) -> None:
        """Note `raw` if it is a limit hit."""
        self.message = limit_message_in_line(raw) or self.message
