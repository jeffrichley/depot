"""The daily image refresh, a `depot watch` poll step, over fake docker.

Tests assert which image runs would use (`select_image`), the images on the host and
whether the Forge heard of any failure, never log text or call order.
"""

import json
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

from conftest import FakeDocker
from depot import image as sandbox_image
from depot.cli import app
from depot.forge.base import TicketState
from depot.hoststate import ImageBroken
from depot.watch import ImageRefresh
from watch_world import REPO, WatchWorld, make_watch_world

NPM = "https://registry.npmjs.org/@anthropic-ai/claude-code/latest"
PLUGIN = "https://raw.githubusercontent.com/mattpocock/skills/main/.claude-plugin/plugin.json"


class Releases:
    """What the registries say is newest; counts how often they were asked."""

    def __init__(self, claude: str, plugin: str) -> None:
        self.claude = claude
        self.plugin = plugin
        self.asked = 0

    def fetch(self, url: str) -> str:
        self.asked += 1
        version = self.claude if url == NPM else self.plugin
        return json.dumps({"version": version})


def inline(job: Callable[[], None]) -> None:
    job()


@pytest.fixture
def world(
    cli: CliRunner,
    clock: Callable[[], datetime],
    tmp_path: Path,
    fake_docker: FakeDocker,  # noqa: ARG001 - puts the fake docker on PATH
) -> WatchWorld:
    world = make_watch_world(cli, clock, tmp_path)
    world.image_refresh = ImageRefresh(spawn=inline)
    return world


@pytest.fixture
def releases(monkeypatch: pytest.MonkeyPatch) -> Releases:
    found = Releases("2.1.0", "1.0.0")
    monkeypatch.setattr(sandbox_image, "fetch_text", found.fetch)
    return found


def build(cli: CliRunner, claude: str, plugin: str = "1.0.0") -> str:
    result = cli.invoke(
        app,
        [
            "image",
            "build",
            "--claude-code-version",
            claude,
            "--plugin-version",
            plugin,
            "--json",
        ],
    )
    assert result.exit_code == 0, result.output
    return str(json.loads(result.output)["tag"])


def chosen() -> sandbox_image.Image:
    """The image the next run would use."""
    return sandbox_image.select_image(sandbox_image.list_images(), None)


def test_a_newer_claude_code_is_built_smoke_checked_and_switched_to(
    world: WatchWorld, releases: Releases, cli: CliRunner
) -> None:
    """The refresh builds the new version and new claims then use it; the old one stays."""
    old = build(cli, "2.1.0")
    releases.claude = "2.2.0"

    world.watch()

    assert chosen().claude_code_version == "2.2.0"
    assert old in {image.tag for image in sandbox_image.list_images()}


def test_a_newer_plugin_triggers_a_refresh_too(
    world: WatchWorld, releases: Releases, cli: CliRunner
) -> None:
    """A new Pocock plugin version alone is enough to build."""
    build(cli, "2.1.0", "1.0.0")
    releases.plugin = "1.1.0"

    world.watch()

    assert chosen().plugin_version == "1.1.0"


def test_the_new_image_is_not_chosen_until_its_smoke_check_passes(
    world: WatchWorld,
    releases: Releases,
    cli: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """While the candidate is being checked, runs still pick the old image."""
    old = build(cli, "2.1.0")
    releases.claude = "2.2.0"
    seen: list[str] = []
    real = sandbox_image.smoke_check

    def watching(ref: str, version: str) -> str | None:
        seen.append(chosen().tag)
        return real(ref, version)

    monkeypatch.setattr(sandbox_image, "smoke_check", watching)

    world.watch()

    assert seen == [old]
    assert chosen().tag != old


def test_a_failed_smoke_check_leaves_the_old_image_in_use(
    world: WatchWorld, releases: Releases, cli: CliRunner, fake_docker: FakeDocker
) -> None:
    """A candidate that fails its check is dropped; no Escalation, no image-broken latch."""
    old = build(cli, "2.1.0")
    releases.claude = "2.2.0"
    fake_docker.script_init_line(plugins=[])

    world.watch()

    assert chosen().tag == old
    assert fake_docker.tags() == [old]
    assert world.host_state.image_broken() is None


def test_a_passing_refresh_clears_the_image_broken_latch(
    world: WatchWorld, releases: Releases, cli: CliRunner
) -> None:
    """A latched host claims again once a refresh builds an image that passes its check."""
    build(cli, "2.1.0")
    releases.claude = "2.2.0"
    world.host_state.set_image_broken(ImageBroken("no plugin", world.clock()))
    world.add_ticket(1)

    world.watch(polls=2)

    assert world.host_state.image_broken() is None
    assert world.state(1) is TicketState.IN_REVIEW


def test_a_failed_refresh_leaves_the_image_broken_latch(
    world: WatchWorld, releases: Releases, cli: CliRunner, fake_docker: FakeDocker
) -> None:
    """A candidate that fails its check does not resume claiming."""
    build(cli, "2.1.0")
    releases.claude = "2.2.0"
    fake_docker.script_init_line(plugins=[])
    world.host_state.set_image_broken(ImageBroken("no plugin", world.clock()))
    world.add_ticket(1)

    world.watch()

    assert world.host_state.image_broken() is not None
    assert world.state(1) is TicketState.UNCLAIMED


def test_tickets_still_run_when_the_refresh_fails(
    world: WatchWorld, releases: Releases, cli: CliRunner, fake_docker: FakeDocker
) -> None:
    """A broken refresh never stops the claim step: the Ticket reaches a PR."""
    build(cli, "2.1.0")
    releases.claude = "2.2.0"
    fake_docker.script_init_line(plugins=[])
    world.add_ticket(1)

    world.watch()

    assert world.state(1) is TicketState.IN_REVIEW


def test_an_unreachable_registry_keeps_the_old_image(
    world: WatchWorld, cli: CliRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A network failure while looking for a newer version changes nothing."""
    old = build(cli, "2.1.0")

    def offline(_url: str) -> str:
        raise OSError("offline")

    monkeypatch.setattr(sandbox_image, "fetch_text", offline)

    world.watch()

    assert chosen().tag == old


def test_image_pin_stops_the_refresh(
    world: WatchWorld, releases: Releases, cli: CliRunner, fake_docker: FakeDocker
) -> None:
    """With `image_pin` set, nothing is looked up and nothing is built."""
    old = build(cli, "2.1.0")
    releases.claude = "2.2.0"
    world.write_config(f'repos = ["{REPO}"]\nimage_pin = "{old}"\n')
    built_before = fake_docker.commands().count("build")

    world.watch()

    assert fake_docker.commands().count("build") == built_before
    assert releases.asked == 0
    assert fake_docker.tags() == [old]


def test_an_up_to_date_image_is_not_rebuilt(
    world: WatchWorld, releases: Releases, cli: CliRunner, fake_docker: FakeDocker
) -> None:
    """When the newest image already has the newest versions, no build starts."""
    build(cli, "2.1.0", "1.0.0")
    built_before = fake_docker.commands().count("build")

    world.watch()

    assert fake_docker.commands().count("build") == built_before


def test_a_host_with_no_image_gets_one(
    world: WatchWorld, releases: Releases, fake_docker: FakeDocker
) -> None:
    """The refresh builds the first image when the host has none."""
    world.watch()

    assert chosen().claude_code_version == releases.claude
    assert len(fake_docker.tags()) == 1


def test_the_refresh_looks_once_a_day(
    world: WatchWorld, releases: Releases, cli: CliRunner, clock: Callable[[], datetime]
) -> None:
    """Polls within a day reuse the last look; a day on, the next poll looks again."""
    build(cli, "2.1.0")
    now = [clock()]
    world.clock = lambda: now[0]

    def next_day() -> None:
        now[0] += timedelta(days=1, minutes=1)
        releases.claude = "2.2.0"

    world.wake.actions.append(lambda: None)  # a second poll, the same day
    world.wake.actions.append(next_day)

    world.watch(polls=3)

    assert releases.asked == 4  # two lookups on poll 1, none on poll 2, two on poll 3
    assert chosen().claude_code_version == "2.2.0"


def test_a_refresh_on_a_thread_finishes_and_switches(
    cli: CliRunner,
    clock: Callable[[], datetime],
    tmp_path: Path,
    fake_docker: FakeDocker,  # noqa: ARG001 - a fixture used for its effect on PATH
    releases: Releases,  # noqa: ARG001 - a fixture used for the versions it serves
) -> None:
    """By default the build runs on its own thread, off the poll."""
    world = make_watch_world(cli, clock, tmp_path)
    refresh = ImageRefresh()
    world.image_refresh = refresh

    world.watch()
    refresh.join()

    assert chosen().claude_code_version == "2.1.0"


def test_a_prune_that_hits_an_image_in_use_does_not_fail_the_build(
    cli: CliRunner, fake_docker: FakeDocker
) -> None:
    """An old image a running container holds is left alone; the new build still succeeds."""
    tags = [build(cli, f"2.{n}.0") for n in range(3)]
    fake_docker.script(busy=[f"depot-sandbox:{tags[0]}"])

    newest = build(cli, "2.9.0")

    assert tags[0] in fake_docker.tags()
    assert newest in fake_docker.tags()
