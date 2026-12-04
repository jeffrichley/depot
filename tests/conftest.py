import os
from collections.abc import Callable
from datetime import UTC, datetime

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


@pytest.fixture
def clock() -> Callable[[], datetime]:
    """A frozen clock, injected wherever time matters."""
    return lambda: datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
