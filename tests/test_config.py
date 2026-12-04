from pathlib import Path

import pytest

from depot.config import (
    ALWAYS_PROTECTED,
    DEFAULT_PROTECTED,
    DEFAULT_T0,
    ConfigError,
    Credentials,
    load_host_config,
    parse_repo_config,
    resolve_config_path,
)


def write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "config.toml"
    path.write_text(text)
    return path


def test_host_config_needs_only_repos_and_defaults_the_rest(tmp_path: Path) -> None:
    """A host file with just `repos` loads with the documented defaults."""
    config = load_host_config(write(tmp_path, 'repos = ["jeffrichley/depot"]'))

    assert config.repos == ("jeffrichley/depot",)
    assert config.max_concurrency == 4
    assert config.poll_interval == 60
    assert config.agent_wall == 45 * 60
    assert config.agent_silence == 10 * 60
    assert config.image_pin is None
    assert set(config.hold_labels) == {
        "waiting",
        "needs-human-review",
        "needs-info",
        "ready-for-human",
        "wontfix",
    }


def test_host_config_overrides_every_key(tmp_path: Path) -> None:
    """Every documented host key can be set."""
    config = load_host_config(
        write(
            tmp_path,
            """
repos = ["a/b", "c/d"]
max_concurrency = 2
poll_interval = 30
hold_labels = ["paused"]
image_pin = "depot-sandbox:abc"
agent_wall = 600
agent_silence = 60
assessor_model = "claude-opus-x"
""",
        )
    )

    assert config.repos == ("a/b", "c/d")
    assert config.max_concurrency == 2
    assert config.poll_interval == 30
    assert config.hold_labels == ("paused",)
    assert config.image_pin == "depot-sandbox:abc"
    assert config.agent_wall == 600
    assert config.agent_silence == 60
    assert config.assessor_model == "claude-opus-x"


@pytest.mark.parametrize(
    "text",
    [
        "",
        'repos = ["not-a-repo"]',
        'repos = ["a/b"]\nmax_concurrency = 0',
        'repos = ["a/b"]\nunknown_key = 1',
        'repos = ["a/b"]\ngithub_app_private_key = "x"',
        "repos = [",
    ],
)
def test_invalid_host_config_is_refused(tmp_path: Path, text: str) -> None:
    """Missing repos, bad repo names, bad numbers, unknown keys, secrets and bad TOML."""
    with pytest.raises(ConfigError):
        load_host_config(write(tmp_path, text))


def test_a_missing_host_file_is_refused(tmp_path: Path) -> None:
    """A host file that does not exist is a config error naming the path."""
    with pytest.raises(ConfigError, match="nope.toml"):
        load_host_config(tmp_path / "nope.toml")


def test_config_path_prefers_flag_then_env_then_xdg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`--config` beats `DEPOT_CONFIG`, which beats the XDG location."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.delenv("DEPOT_CONFIG", raising=False)
    assert resolve_config_path(None) == tmp_path / "xdg" / "depot" / "config.toml"

    monkeypatch.setenv("DEPOT_CONFIG", str(tmp_path / "env.toml"))
    assert resolve_config_path(None) == tmp_path / "env.toml"

    assert resolve_config_path(tmp_path / "flag.toml") == tmp_path / "flag.toml"


def test_depot_toml_defaults() -> None:
    """An empty depot.toml gets Depot's default Tiers, a 400-line T0 cap, and a brake off."""
    config = parse_repo_config("")

    assert config.protected == DEFAULT_PROTECTED
    assert config.t0 == DEFAULT_T0
    assert config.t0_max_lines == 400
    assert config.auto_merge is True
    assert config.setup is None


def test_depot_toml_globs_fully_override_the_defaults() -> None:
    """Giving a Tier's globs replaces that Tier's defaults rather than extending them."""
    config = parse_repo_config(
        """
auto_merge = false
setup = "uv sync --all-extras"
t0_max_lines = 100

[paths]
protected = ["secrets/**"]
t0 = ["notes/**"]
"""
    )

    assert config.protected == ("secrets/**", ALWAYS_PROTECTED)
    assert config.t0 == ("notes/**",)
    assert config.t0_max_lines == 100
    assert config.auto_merge is False
    assert config.setup == "uv sync --all-extras"


def test_overriding_one_tier_keeps_the_other_default() -> None:
    """Overriding only the protected globs leaves the T0 defaults alone."""
    config = parse_repo_config('[paths]\nprotected = ["x/**"]')

    assert config.t0 == DEFAULT_T0


@pytest.mark.parametrize(
    "text",
    [
        "auto_merge = 'yes'",
        "t0_max_lines = -1",
        "surprise = 1",
        "[paths]\nplaybook = 'x'",
        "[paths]\nt0 = 'docs/**'",
        "auto_merge = ",
    ],
)
def test_invalid_depot_toml_is_refused(text: str) -> None:
    """Wrong types, unknown keys (no Playbook key) and bad TOML are config errors."""
    with pytest.raises(ConfigError):
        parse_repo_config(text)


def test_credentials_come_from_the_environment_as_pem_or_base64(
    tmp_path: Path,
) -> None:
    """The key is accepted raw, as base64, or from a file; the id is required."""
    import base64

    pem = "-----BEGIN PRIVATE KEY-----\nabc\n-----END PRIVATE KEY-----\n"
    key_file = tmp_path / "key.pem"
    key_file.write_text(pem)

    raw = Credentials.from_env({"DEPOT_APP_ID": "1", "DEPOT_APP_PRIVATE_KEY": pem})
    b64 = Credentials.from_env(
        {
            "DEPOT_APP_ID": "1",
            "DEPOT_APP_PRIVATE_KEY": base64.b64encode(pem.encode()).decode(),
        }
    )
    from_file = Credentials.from_env(
        {"DEPOT_APP_ID": "1", "DEPOT_APP_PRIVATE_KEY_FILE": str(key_file)}
    )

    assert raw.private_key == b64.private_key == from_file.private_key == pem
    assert "abc" not in repr(raw)


@pytest.mark.parametrize(
    "env",
    [
        {},
        {"DEPOT_APP_ID": "1"},
        {"DEPOT_APP_ID": "1", "DEPOT_APP_PRIVATE_KEY": "!!not base64!!"},
        {"DEPOT_APP_ID": "1", "DEPOT_APP_PRIVATE_KEY_FILE": "/nonexistent/key"},
    ],
)
def test_incomplete_credentials_are_refused(env: dict[str, str]) -> None:
    """Missing id or key, an unreadable key file, or a junk key is a config error."""
    with pytest.raises(ConfigError):
        Credentials.from_env(env)
