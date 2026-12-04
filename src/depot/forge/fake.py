"""`FakeForge`: the Forge held as domain facts in memory, for every core test."""

from collections.abc import Callable
from datetime import datetime, timedelta

from depot.forge.base import AppNotInstalledError, GateReport, Scope, Token

WRITE_PERMISSIONS = {
    "contents": "write",
    "pull_requests": "write",
    "issues": "write",
    "checks": "read",
    "metadata": "read",
}
SANDBOX_PERMISSIONS = {"issues": "read", "contents": "read"}


class FakeForge:
    """In-memory Forge. Facts are set with `add_repo`; a repo not added has no App."""

    def __init__(self, clock: Callable[[], datetime]) -> None:
        """Hold no repos yet; `clock` stamps token expiry."""
        self._clock = clock
        self._depot_tomls: dict[str, str | None] = {}
        self._gate_problems: dict[str, tuple[str, ...]] = {}
        self._minted = 0

    def add_repo(
        self,
        repo: str,
        depot_toml: str | None = None,
        gate_problems: tuple[str, ...] = (),
    ) -> None:
        """Install the App on `repo` with the given `depot.toml` and Gate problems."""
        self._depot_tomls[repo] = depot_toml
        self._gate_problems[repo] = gate_problems

    def _require_installed(self, repo: str) -> None:
        if repo not in self._depot_tomls:
            raise AppNotInstalledError(repo)

    def _mint(self, repo: str, permissions: dict[str, str]) -> Token:
        self._require_installed(repo)
        self._minted += 1
        return Token(
            value=f"fake-token-{self._minted}",
            expires_at=self._clock() + timedelta(hours=1),
            repositories=(repo.split("/")[1],),
            permissions=permissions,
        )

    def write_token(self, repo: str) -> Token:
        """Mint a write token for an installed repo."""
        return self._mint(repo, WRITE_PERMISSIONS)

    def sandbox_token(self, repo: str) -> Token:
        """Mint a read-only token for an installed repo."""
        return self._mint(repo, SANDBOX_PERMISSIONS)

    def read_depot_toml(self, repo: str) -> str | None:
        """Return the repo's `depot.toml` text, if it has one."""
        self._require_installed(repo)
        return self._depot_tomls[repo]

    def verify_gate_config(self, repo: str) -> GateReport:
        """Report the Gate problems set for the repo."""
        self._require_installed(repo)
        return GateReport(problems=self._gate_problems[repo])

    def remote_url(self, repo: str, scope: Scope) -> str:
        """A fake remote URL carrying a fake credential of `scope`."""
        token = (
            self.write_token(repo) if scope is Scope.WRITE else self.sandbox_token(repo)
        )
        return f"https://x-access-token:{token.value}@fake.example/{repo}.git"
