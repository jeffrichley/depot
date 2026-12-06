"""`depot status`: the state of the factory in one read.

Reads GitHub through the Forge, the host's own memory (`HostState`) and the host lock,
never the daemon: it works with the daemon down. Six sections: the host, running
Tickets, what waits on Jeff, each Merge lane, per-Tier counts over a window, and how
often the Assessor's verdict matched Jeff's action (observe first, `agreement.py`).

A repo Depot cannot work (no App, no or bad `depot.toml`, unsound Gate) is listed in
`skipped` with its reason; one the Forge cannot read mid-way is reported in `errors`.
Either is left out of the other sections; one broken repo never hides the rest.
"""

import fcntl
import os
import re
from datetime import datetime, timedelta
from enum import StrEnum
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from depot.agreement import Agreement, agreement
from depot.config import HostConfig
from depot.forge.base import (
    EscalationKind,
    Forge,
    ForgeError,
    Tier,
    TierCounts,
    ticket_of_branch,
)
from depot.hoststate import HostState
from depot.selector import RepoSkip, RepoSkipReason, repo_skip

DEFAULT_WINDOW = timedelta(days=30)
_SINCE = re.compile(r"^(\d+)([hdw])$")
_UNITS = {"h": timedelta(hours=1), "d": timedelta(days=1), "w": timedelta(weeks=1)}


def parse_since(text: str) -> timedelta:
    """Read a window such as `30d`, `12h` or `2w`.

    Raises:
        ValueError: The text is not a positive count and a unit.
    """
    matched = _SINCE.match(text)
    if matched is None or int(matched.group(1)) == 0:
        raise ValueError(f"{text!r} is not a window such as 30d, 12h or 2w")
    return int(matched.group(1)) * _UNITS[matched.group(2)]


class Phase(StrEnum):
    """What a running Ticket is doing."""

    IMPLEMENTING = "implementing"  # the agent is writing it
    ASSESSING = "assessing"  # its PR is open and the Bar is judging it
    MERGING = "merging"  # its PR is its Merge lane's head
    AWAITING_BAR = "awaiting the Bar"  # its PR is open and has no Tier yet


class WaitKind(StrEnum):
    """What is waiting on Jeff."""

    ESCALATION = "escalation"
    PAUSE = "pause"
    IMAGE_BROKEN = "image_broken"


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True)


class HostInfo(_Model):
    """The host: daemon, image, last poll, Limit wait and webhook."""

    host: str
    daemon_up: bool
    daemon_pid: int | None
    image_tag: str | None
    last_poll: datetime | None
    limit_wait_until: datetime | None
    limit_message: str | None
    webhook_port: int | None
    last_webhook_delivery: datetime | None


class RunningRow(_Model):
    """One running Ticket."""

    repo: str
    number: int
    phase: Phase
    elapsed_seconds: int | None


class WaitingRow(_Model):
    """One thing that waits on Jeff, with the exact GitHub action that clears it."""

    kind: WaitKind
    repo: str
    ref: str
    title: str
    url: str
    action: str


class LaneRow(_Model):
    """One pull request in a repo's Merge lane; position 1 is the head."""

    repo: str
    pr: int
    ticket: int
    position: int
    merging: bool
    queued_at: datetime


class RepoCountsRow(_Model):
    """One repo's per-Tier counts over the window."""

    repo: str
    window_days: int
    by_tier: dict[str, TierCounts]


class Status(_Model):
    """Everything `depot status` shows."""

    host: HostInfo
    running: tuple[RunningRow, ...]
    waiting: tuple[WaitingRow, ...]
    lanes: tuple[LaneRow, ...]
    counts: tuple[RepoCountsRow, ...]
    agreement: tuple[Agreement, ...]
    skipped: tuple[RepoSkip, ...]
    errors: tuple[str, ...]

    @property
    def waits_on_jeff(self) -> bool:
        """True when anything needs Jeff: `--exit-code` turns it into exit 1."""
        return bool(self.waiting)


def daemon_holder(lock_path: Path) -> tuple[bool, int | None]:
    """Whether a `depot watch` holds `lock_path`, and its pid.

    The OS drops the lock when the holder dies, so a stale pid in the file never reads
    as up: only a failed shared lock does.
    """
    try:
        fd = os.open(lock_path, os.O_RDONLY)
    except OSError:
        return False, None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            text = os.pread(fd, 32, 0).decode(errors="replace").strip()
            return True, int(text) if text.isdigit() else None
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False, None
    finally:
        os.close(fd)


def host_info(
    *,
    host_name: str,
    host_state: HostState,
    lock_path: Path,
    image_tag: str | None,
    now: datetime,
) -> HostInfo:
    """The host section."""
    up, pid = daemon_holder(lock_path)
    wait = host_state.limit_wait(now)
    hook = host_state.webhook()
    return HostInfo(
        host=host_name,
        daemon_up=up,
        daemon_pid=pid,
        image_tag=image_tag,
        last_poll=host_state.last_poll(),
        limit_wait_until=wait.until if wait else None,
        limit_message=wait.message if wait else None,
        webhook_port=hook.listening_port,
        last_webhook_delivery=hook.last_delivery,
    )


def pause_rows(forge: Forge, repo: str) -> list[WaitingRow]:
    """The repo's Pause, if it has one, as a row waiting on Jeff."""
    url = forge.pause_issue(repo)
    if url is None:
        return []
    return [
        WaitingRow(
            kind=WaitKind.PAUSE,
            repo=repo,
            ref="paused",
            title=f"{repo} is Paused: every PR is T2",
            url=url,
            action="review the strikes on the issue, then close it to clear the Pause",
        )
    ]


def _repo_status(
    forge: Forge, repo: str, now: datetime, window: timedelta
) -> tuple[list[RunningRow], list[WaitingRow], list[LaneRow], RepoCountsRow, Agreement]:
    queue = forge.lane_queue(repo)
    heads = {e.ref.number: e for e in queue if e.merging}
    running = [
        RunningRow(
            repo=repo,
            number=ticket.number,
            phase=(
                Phase.ASSESSING
                if forge.find_open_pr(repo, ticket.number)
                else Phase.IMPLEMENTING
            ),
            elapsed_seconds=(
                max(0, int((now - ticket.since).total_seconds()))
                if ticket.since
                else None
            ),
        )
        for ticket in forge.running_tickets(repo)
    ]
    running.extend(
        RunningRow(
            repo=repo,
            number=head.ticket,
            phase=Phase.MERGING,
            elapsed_seconds=None,
        )
        for head in heads.values()
    )
    running.extend(
        RunningRow(
            repo=repo,
            number=ticket,
            phase=Phase.AWAITING_BAR,
            elapsed_seconds=None,
        )
        for pr in forge.unclassified_prs(repo)
        if (ticket := ticket_of_branch(pr.branch)) is not None
        and ticket not in {r.number for r in running}  # a running Ticket shows once
    )
    waiting = [
        WaitingRow(
            kind=WaitKind.ESCALATION,
            repo=repo,
            ref=f"#{e.number}"
            + (" (PR)" if e.kind is EscalationKind.PULL_REQUEST else ""),
            title=e.title,
            url=e.url,
            action=e.action,
        )
        for e in forge.escalations(repo)
    ]
    waiting.extend(pause_rows(forge, repo))
    lanes = [
        LaneRow(
            repo=repo,
            pr=e.ref.number,
            ticket=e.ticket,
            position=position,
            merging=e.merging,
            queued_at=e.queued_at,
        )
        for position, e in enumerate(queue, start=1)
    ]
    counts = forge.revert_counts(repo, now - window)
    row = RepoCountsRow(
        repo=repo,
        window_days=counts.window_days,
        by_tier={tier.value: counts.by_tier.get(tier, TierCounts()) for tier in Tier},
    )
    return running, waiting, lanes, row, agreement(forge, repo)


def build_status(  # noqa: PLR0913 - the sources one read draws on
    *,
    host: HostConfig,
    forge: Forge,
    host_state: HostState,
    host_name: str,
    lock_path: Path,
    image_tag: str | None,
    now: datetime,
    window: timedelta = DEFAULT_WINDOW,
) -> Status:
    """Read the whole Watch list and the host into one `Status`."""
    running: list[RunningRow] = []
    waiting: list[WaitingRow] = []
    lanes: list[LaneRow] = []
    counts: list[RepoCountsRow] = []
    agreed: list[Agreement] = []
    skipped: list[RepoSkip] = []
    errors: list[str] = []
    for repo in host.repos:
        if (skip := repo_skip(repo, forge)) is not None:
            skipped.append(skip)  # the daemon retries it each poll
            if skip.reason is RepoSkipReason.APP_NOT_INSTALLED:
                continue  # nothing readable; any other skip may still hold PRs for Jeff
        try:
            r, w, ln, c, a = _repo_status(forge, repo, now, window)
        except ForgeError as error:
            errors.append(f"{repo}: {error}")
            continue
        running += r
        waiting += w
        lanes += ln
        counts.append(c)
        agreed.append(a)
    if (broken := host_state.image_broken()) is not None:
        waiting.append(
            WaitingRow(
                kind=WaitKind.IMAGE_BROKEN,
                repo="",
                ref=host_name,
                title=f"claiming stopped: image broken ({broken.reason})",
                url="",
                action="rebuild the image with `depot image build`; a passing build resumes claiming",
            )
        )
    if (prune_error := host_state.transcript_prune_error()) is not None:
        errors.append(f"pruning old run transcripts failed: {prune_error}")
    return Status(
        host=host_info(
            host_name=host_name,
            host_state=host_state,
            lock_path=lock_path,
            image_tag=image_tag,
            now=now,
        ),
        running=tuple(running),
        waiting=tuple(waiting),
        lanes=tuple(lanes),
        counts=tuple(counts),
        agreement=tuple(agreed),
        skipped=tuple(skipped),
        errors=tuple(errors),
    )
