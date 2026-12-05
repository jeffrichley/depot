"""Host config and per-repo `depot.toml`: parsing and validation.

Credentials never live here: the host file rejects them, and `Credentials` reads them
from the environment only.
"""

import base64
import os
import re
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StringConstraints,
    ValidationError,
)

REPO_PATTERN = r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$"
RepoName = Annotated[str, StringConstraints(pattern=REPO_PATTERN)]

DEFAULT_HOLD_LABELS = (
    "waiting",
    "needs-human-review",
    "needs-info",
    "ready-for-human",
    "wontfix",
)

# CI workflows and local actions (`.github/workflows/**`, `.github/actions/**`) are not here: the Assessor reviews a change to
# them before any PR exists, and a cleared one is T1-eligible. The rest of `.github/`
# stays Protected; the Bar's globs have no negation, so it is listed by what it holds.
DEFAULT_PROTECTED = (
    ".github/*",
    ".github/scripts/**",
    ".github/ISSUE_TEMPLATE/**",
    ".github/codeql/**",
    ".github/linters/**",
    ".github/rulesets/**",
    ".github/workflow-templates/**",
    "justfile",
    "pyproject.toml",
    "uv.lock",
    "package.json",
    "package-lock.json",
    "tsconfig.json",
    "renovate.json",
    ".pre-commit-config.yaml",
    ".python-version",
    ".gitleaks.toml",
    ".gitattributes",
    ".gitignore",
    ".claude/**",
    ".claude-plugin/**",
    "CLAUDE.md",
    "CODING_STANDARDS.md",
    "docs/agents/**",
    "**/conftest.py",
    "**/pytest.ini",
    "tests/golden/**",
    "CHANGELOG.md",
    "depot.toml",
)
# Protected whatever list a repo gives: a repo cannot unlock the file that sets the rules.
ALWAYS_PROTECTED = "depot.toml"
DEFAULT_T0 = ("README.md", "GLOSSARY.md", "CONTEXT.md", "docs/**")
DEFAULT_T0_MAX_LINES = 400

# Pinned, newest Opus when this was written; Jeff bumps it with a Playbook change.
DEFAULT_ASSESSOR_MODEL = "claude-opus-5-5"


class ConfigError(Exception):
    """A host file or `depot.toml` is unreadable or invalid; the CLI exits 2."""


class HostConfig(BaseModel):
    """The host file: which repos Depot watches and how hard it works them."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    repos: tuple[RepoName, ...] = Field(min_length=1)
    max_concurrency: StrictInt = Field(default=4, ge=1)
    poll_interval: StrictInt = Field(default=60, ge=1)
    hold_labels: tuple[str, ...] = DEFAULT_HOLD_LABELS
    image_pin: str | None = None
    agent_wall: StrictInt = Field(default=45 * 60, ge=1)
    agent_silence: StrictInt = Field(default=10 * 60, ge=1)
    assessor_model: str = DEFAULT_ASSESSOR_MODEL
    # Local port of the webhook listener inside `depot watch`; off when unset. Read at
    # startup, so changing it takes a restart.
    webhook_port: StrictInt | None = Field(default=None, ge=1, le=65535)


class PathRules(BaseModel):
    """Globs per Tier; a Tier's list given here replaces Depot's default for it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    protected: tuple[str, ...] = DEFAULT_PROTECTED
    t0: tuple[str, ...] = DEFAULT_T0


class RepoConfig(BaseModel):
    """A repo's `depot.toml`, read from its default branch only."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    auto_merge: StrictBool = True
    setup: str | None = None
    t0_max_lines: StrictInt = Field(default=DEFAULT_T0_MAX_LINES, ge=1)
    paths: PathRules = PathRules()

    @property
    def protected(self) -> tuple[str, ...]:
        """The Protected path globs in force: the repo's own, plus `depot.toml` itself."""
        listed = self.paths.protected
        return listed if ALWAYS_PROTECTED in listed else (*listed, ALWAYS_PROTECTED)

    @property
    def t0(self) -> tuple[str, ...]:
        """The T0 path globs in force."""
        return self.paths.t0


def _describe(error: ValidationError) -> str:
    return "; ".join(
        f"{'.'.join(str(p) for p in e['loc']) or '<root>'}: {e['msg']}"
        for e in error.errors()
    )


def _parse_toml(text: str, source: str) -> dict[str, object]:
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        raise ConfigError(f"{source}: not valid TOML ({error})") from error


def resolve_config_path(flag: Path | None) -> Path:
    """Pick the host file: `--config`, else `DEPOT_CONFIG`, else the XDG location."""
    if flag is not None:
        return flag
    if env := os.environ.get("DEPOT_CONFIG"):
        return Path(env)
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "depot" / "config.toml"


def load_host_config(path: Path) -> HostConfig:
    """Read and validate the host file at `path`."""
    try:
        text = path.read_text()
    except OSError as error:
        raise ConfigError(
            f"host config {path}: cannot read ({error.strerror})"
        ) from error
    data = _parse_toml(text, f"host config {path}")
    try:
        return HostConfig.model_validate(data)
    except ValidationError as error:
        raise ConfigError(f"host config {path}: {_describe(error)}") from error


def parse_repo_config(text: str, source: str = "depot.toml") -> RepoConfig:
    """Validate the text of a `depot.toml`."""
    data = _parse_toml(text, source)
    try:
        return RepoConfig.model_validate(data)
    except ValidationError as error:
        raise ConfigError(f"{source}: {_describe(error)}") from error


WEBHOOK_SECRET_ENV = "DEPOT_WEBHOOK_SECRET"


def webhook_secret(env: Mapping[str, str] | None = None) -> str | None:
    """The webhook HMAC secret from the environment, or None when unset or empty."""
    env = os.environ if env is None else env
    return env.get(WEBHOOK_SECRET_ENV) or None


class Credentials(BaseModel):
    """The GitHub App's identity, from the environment only."""

    model_config = ConfigDict(frozen=True)

    app_id: str
    private_key: str

    def __repr__(self) -> str:
        """Never show the key."""
        return f"Credentials(app_id={self.app_id!r}, private_key=<hidden>)"

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Self:
        """Read `DEPOT_APP_ID` and the key (`DEPOT_APP_PRIVATE_KEY` or `..._FILE`).

        The key is raw PEM or base64 of it; a `_FILE` path is read now, not stored.
        """
        env = os.environ if env is None else env
        app_id = env.get("DEPOT_APP_ID")
        key = env.get("DEPOT_APP_PRIVATE_KEY")
        key_file = env.get("DEPOT_APP_PRIVATE_KEY_FILE")
        if key is None and key_file:
            try:
                key = Path(key_file).read_text()
            except OSError as error:
                raise ConfigError(
                    f"DEPOT_APP_PRIVATE_KEY_FILE {key_file}: cannot read"
                ) from error
        missing = [
            name
            for name, value in (
                ("DEPOT_APP_ID", app_id),
                ("DEPOT_APP_PRIVATE_KEY or DEPOT_APP_PRIVATE_KEY_FILE", key),
            )
            if not value
        ]
        if missing or app_id is None or key is None:
            raise ConfigError(
                "missing credentials in the environment: " + ", ".join(missing)
            )
        if not re.search(r"-----BEGIN [A-Z ]*PRIVATE KEY-----", key):
            try:
                key = base64.b64decode(key, validate=True).decode()
            except ValueError as error:
                raise ConfigError(
                    "DEPOT_APP_PRIVATE_KEY is neither a PEM nor base64 of one"
                ) from error
        return cls(app_id=app_id, private_key=key)
