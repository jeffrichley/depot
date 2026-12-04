import importlib


def test_waystation_installs_from_git_and_imports() -> None:
    """Depot's dependency on waystation resolves, so the library imports."""
    assert importlib.import_module("waystation") is not None
