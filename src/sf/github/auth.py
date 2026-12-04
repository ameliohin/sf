"""GitHub App authentication: app JWTs and installation tokens (ARCHITECTURE.md §8.1).

The app JWT (signed with the App's private key) identifies the App itself and
is only used to mint installation tokens. Installation tokens act on the
repos the App is installed on and expire after an hour; they are cached and
refreshed shortly before they expire.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import jwt
from pydantic import BaseModel

API_URL = "https://api.github.com"
API_HEADERS = {
    "Accept": "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
    "User-Agent": "software-factory",
}
_JWT_BACKDATE_S = 60  # tolerate clock drift between us and GitHub
_JWT_LIFETIME_S = 9 * 60  # GitHub allows at most 10 minutes
_TOKEN_REFRESH_MARGIN = timedelta(minutes=5)


class GitHubAuthError(RuntimeError):
    pass


class InstallationToken(BaseModel):
    token: str
    expires_at: datetime

    def fresh(self, now: datetime) -> bool:
        return now < self.expires_at - _TOKEN_REFRESH_MARGIN


class GitHubAppAuth:
    def __init__(
        self,
        app_id: int,
        private_key: str,
        *,
        client: httpx.AsyncClient | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.app_id = app_id
        self._private_key = private_key
        self._client = client or httpx.AsyncClient(base_url=API_URL, headers=API_HEADERS)
        self._clock = clock
        self._tokens: dict[int, InstallationToken] = {}
        self._lock = asyncio.Lock()

    @classmethod
    def from_key_file(cls, app_id: int, path: Path, **kwargs: Any) -> GitHubAppAuth:
        return cls(app_id, path.expanduser().read_text(encoding="utf-8"), **kwargs)

    def app_jwt(self) -> str:
        now = int(self._clock())
        payload = {
            "iat": now - _JWT_BACKDATE_S,
            "exp": now + _JWT_LIFETIME_S,
            "iss": str(self.app_id),
        }
        return jwt.encode(payload, self._private_key, algorithm="RS256")

    async def installation_token(self, installation_id: int) -> str:
        now = datetime.fromtimestamp(self._clock(), UTC)
        async with self._lock:
            cached = self._tokens.get(installation_id)
            if cached and cached.fresh(now):
                return cached.token
            data = await self._app_request(
                "POST", f"/app/installations/{installation_id}/access_tokens"
            )
            token = InstallationToken.model_validate(data)
            self._tokens[installation_id] = token
            return token.token

    async def get_app(self) -> dict[str, Any]:
        return await self._app_request("GET", "/app")

    async def list_installations(self) -> list[dict[str, Any]]:
        return await self._app_request("GET", "/app/installations")

    async def installation_repositories(self, installation_id: int) -> list[dict[str, Any]]:
        token = await self.installation_token(installation_id)
        response = await self._client.get(
            "/installation/repositories", headers={"Authorization": f"Bearer {token}"}
        )
        _raise_for_status(response)
        return response.json()["repositories"]

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _app_request(self, method: str, url: str) -> Any:
        response = await self._client.request(
            method, url, headers={"Authorization": f"Bearer {self.app_jwt()}"}
        )
        _raise_for_status(response)
        return response.json()


def _raise_for_status(response: httpx.Response) -> None:
    if response.is_success:
        return
    try:
        message = response.json().get("message", response.text)
    except ValueError:
        message = response.text
    raise GitHubAuthError(
        f"GitHub {response.request.method} {response.request.url.path} "
        f"→ {response.status_code}: {message}"
    )
