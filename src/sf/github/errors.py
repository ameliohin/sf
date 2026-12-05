"""Errors raised for failed GitHub API calls."""

from __future__ import annotations

import httpx


class GitHubError(RuntimeError):
    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class GitHubAuthError(GitHubError):
    pass


def raise_for_status(response: httpx.Response, error: type[GitHubError] = GitHubError) -> None:
    """Raise `error` with GitHub's own message unless the response succeeded (or is a 304)."""
    if response.is_success or response.status_code == 304:
        return
    try:
        message = response.json().get("message", response.text)
    except ValueError:
        message = response.text
    raise error(
        f"GitHub {response.request.method} {response.request.url.path} "
        f"→ {response.status_code}: {message}",
        status=response.status_code,
    )
