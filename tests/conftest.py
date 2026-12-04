import json
import os
import shutil
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

# Output reads the same on a laptop and in CI. Typer forces colour when any of these is
# set (GITHUB_ACTIONS is, on CI) and reads them once, at import, so they go before any
# test module imports depot.
for name in ("GITHUB_ACTIONS", "FORCE_COLOR", "PY_COLORS"):
    os.environ.pop(name, None)
os.environ["NO_COLOR"] = "1"
os.environ["COLUMNS"] = "100"


@pytest.fixture
def cli() -> CliRunner:
    """The runner every CLI test drives `depot` through."""
    return CliRunner()


@dataclass
class FakeDocker:
    """The stand-in `docker` on PATH, and what it saw."""

    state: Path
    depot_state: Path

    def images(self) -> dict[str, dict[str, object]]:
        """The images it holds, by reference."""
        path = self.state / "images.json"
        return json.loads(path.read_text()) if path.exists() else {}

    def tags(self) -> list[str]:
        """The tags of the `depot-sandbox` images it holds."""
        return [ref.split(":", 1)[1] for ref in self.images()]

    def commands(self) -> list[str]:
        """The docker subcommand of every call, such as `build` or `image`."""
        calls = json.loads((self.state / "calls.json").read_text())
        return [call["args"][0] for call in calls]

    def docker_configs(self) -> set[str | None]:
        """The DOCKER_CONFIG each docker call ran with."""
        calls = json.loads((self.state / "calls.json").read_text())
        return {call["docker_config"] for call in calls}

    def add_container(self, container: str, run_id: str) -> None:
        """Put a sandbox container for `run_id` on the host."""
        path = self.state / "containers.json"
        held = json.loads(path.read_text()) if path.exists() else {}
        path.write_text(json.dumps({**held, container: run_id}))

    def containers(self) -> dict[str, str]:
        """The sandbox containers still on the host, by id to run id."""
        path = self.state / "containers.json"
        return json.loads(path.read_text()) if path.exists() else {}

    def script_init_line(self, **scenario: object) -> None:
        """Make the next smoke checks print an init line with this plugin scenario."""
        self.script(**scenario)

    def script(self, **scenario: object) -> None:
        """Set the scenario: init-line `plugins`/`plugin_errors`, `busy` image refs, `guide_missing`."""
        (self.state / "scenario.json").write_text(json.dumps(scenario))


@pytest.fixture
def fake_docker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeDocker:
    """A fake `docker` first on PATH, with Depot's state folder under tmp_path."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / "docker"
    source = Path(__file__).with_name("fake_docker.py").read_text()
    script.write_text(f"#!{sys.executable}\n{source}")
    script.chmod(0o755)
    state = tmp_path / "docker-state"
    state.mkdir()
    depot_state = tmp_path / "xdg-state"
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_DOCKER_STATE", str(state))
    monkeypatch.setenv("XDG_STATE_HOME", str(depot_state))
    # Set to something wrong, so a call that runs with the right one proves Depot set it.
    monkeypatch.setenv("DOCKER_CONFIG", str(tmp_path / "not-depots"))
    monkeypatch.setenv("DOCKER_HOST", "unix:///fake")
    assert shutil.which("docker") == str(script)
    return FakeDocker(state=state, depot_state=depot_state)


@pytest.fixture
def clock() -> Callable[[], datetime]:
    """A frozen clock, injected wherever time matters."""
    return lambda: datetime(2026, 12, 3, 12, 0, tzinfo=UTC)


@pytest.fixture
def real_clock() -> Callable[[], datetime]:
    """The wall clock, for live GitHub legs: App JWTs must be signed with the real time."""
    return lambda: datetime.now(UTC)
