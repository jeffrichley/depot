"""What every piece of the GitHub adapter shares: the request type and paging.

`GitHubForge._call` is passed to the collaborators beside it (`github_reverts`,
`github_resolver`, `github_pause`) as a `Call`, and every list read goes through `paged`,
so the page size and the stop rule live here once. Timestamps need no helper: from
Python 3.11 `datetime.fromisoformat` reads GitHub's trailing `Z`.
"""

from collections.abc import Iterator
from typing import Any, Protocol

import httpx

PAGE = 100


class Call(Protocol):
    """`GitHubForge._call`: one write-token request that raises on an unexpected status."""

    def __call__(  # noqa: PLR0913 - mirrors GitHubForge._call
        self,
        method: str,
        repo: str,
        path: str,
        action: str,
        *,
        json: dict[str, Any] | None = None,
        ok_statuses: tuple[int, ...] = (),
    ) -> httpx.Response:
        """Make the request; raise `ForgeError` unless the status is fine."""
        ...


def paged(call: Call, repo: str, path: str, action: str) -> Iterator[dict[str, Any]]:
    """Every item of a GitHub list endpoint, page by page, as it is read.

    Lazy: a caller that stops early stops requesting.
    """
    sep = "&" if "?" in path else "?"
    page = 1
    while True:
        batch: list[dict[str, Any]] = call(
            "GET", repo, f"{path}{sep}per_page={PAGE}&page={page}", action
        ).json()
        yield from batch
        if len(batch) < PAGE:
            return
        page += 1
