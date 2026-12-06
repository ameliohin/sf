"""REST client acting as one App installation, with conditional requests (ARCHITECTURE.md §8.5).

`get(..., etag=...)` sends `If-None-Match`; a `304 Not Modified` answer comes back as
`Page(not_modified=True)` and does not count against the rate limit.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx

from sf.github.auth import GitHubAppAuth
from sf.github.errors import raise_for_status

_NEXT_LINK = re.compile(r'<([^>]+)>;\s*rel="next"')


@dataclass(frozen=True)
class RateLimit:
    limit: int
    remaining: int
    reset_at: datetime

    @classmethod
    def from_headers(cls, headers: httpx.Headers) -> RateLimit | None:
        try:
            return cls(
                limit=int(headers["x-ratelimit-limit"]),
                remaining=int(headers["x-ratelimit-remaining"]),
                reset_at=datetime.fromtimestamp(int(headers["x-ratelimit-reset"]), UTC),
            )
        except (KeyError, ValueError):
            return None


@dataclass
class Page:
    status: int
    data: Any = None
    etag: str | None = None
    next_url: str | None = None

    @property
    def not_modified(self) -> bool:
        return self.status == 304


@dataclass
class CallStats:
    """Counts since the client was created: `counted` calls use rate limit, 304s don't."""

    counted: int = 0
    not_modified: int = 0
    by_path: dict[str, int] = field(default_factory=dict)


class GitHubClient:
    def __init__(self, auth: GitHubAppAuth, installation_id: int) -> None:
        self._auth = auth
        self.installation_id = installation_id
        self.rate_limit: RateLimit | None = None
        self.stats = CallStats()

    async def token(self) -> str:
        """The installation token (for git over HTTPS). Never pass it to an agent."""
        return await self._auth.installation_token(self.installation_id)

    async def request(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        json: Any = None,
        etag: str | None = None,
    ) -> Page:
        token = await self._auth.installation_token(self.installation_id)
        headers = {"Authorization": f"Bearer {token}"}
        if etag:
            headers["If-None-Match"] = etag
        response = await self._auth.http.request(
            method, url, params=params, json=json, headers=headers
        )
        self._record(response)
        raise_for_status(response)
        if response.status_code == 304:
            return Page(status=304, etag=etag)
        match = _NEXT_LINK.search(response.headers.get("link", ""))
        return Page(
            status=response.status_code,
            data=response.json() if response.content else None,
            etag=response.headers.get("etag"),
            next_url=match.group(1) if match else None,
        )

    async def get(
        self, url: str, *, params: dict[str, Any] | None = None, etag: str | None = None
    ) -> Page:
        return await self.request("GET", url, params=params, etag=etag)

    async def get_all(self, url: str, *, params: dict[str, Any] | None = None) -> list[Any]:
        """Follow `Link: rel="next"` and return every item of a list endpoint."""
        items: list[Any] = []
        page = await self.get(url, params={"per_page": 100, **(params or {})})
        items.extend(page.data)
        while page.next_url:
            page = await self.get(page.next_url)
            items.extend(page.data)
        return items

    async def download(self, url: str, *, max_bytes: int = 5_000_000) -> bytes:
        """A file the API serves through a redirect (e.g. a job's log). The token goes
        only to the API: the redirect target is a signed URL fetched without it."""
        token = await self._auth.installation_token(self.installation_id)
        response = await self._auth.http.get(url, headers={"Authorization": f"Bearer {token}"})
        self._record(response)
        if response.status_code in (301, 302, 303, 307, 308):
            response = await self._auth.http.get(response.headers["location"])
        raise_for_status(response)
        return response.content[-max_bytes:]

    async def post(self, url: str, json: Any) -> Any:
        return (await self.request("POST", url, json=json)).data

    def _record(self, response: httpx.Response) -> None:
        if response.status_code == 304:
            self.stats.not_modified += 1
        else:
            self.stats.counted += 1
            path = response.request.url.path
            self.stats.by_path[path] = self.stats.by_path.get(path, 0) + 1
        self.rate_limit = RateLimit.from_headers(response.headers) or self.rate_limit
