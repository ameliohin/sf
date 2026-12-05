from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx
import pytest
import respx

from sf.github.auth import API_URL, GitHubAppAuth
from sf.github.client import GitHubClient
from sf.github.errors import GitHubError

from .test_github_auth import NOW, Clock


def make_client(private_key: str) -> GitHubClient:
    auth = GitHubAppAuth(
        42, private_key, client=httpx.AsyncClient(base_url=API_URL), clock=Clock(NOW)
    )
    respx.post(f"{API_URL}/app/installations/7/access_tokens").mock(
        return_value=httpx.Response(
            201,
            json={
                "token": "tok",
                "expires_at": (datetime.fromtimestamp(NOW, UTC) + timedelta(hours=1)).isoformat(),
            },
        )
    )
    return GitHubClient(auth, 7)


@respx.mock
async def test_etag_round_trip_and_304_is_not_counted(key_pair: tuple[str, str]) -> None:
    gh = make_client(key_pair[0])
    route = respx.get(f"{API_URL}/repos/o/r/issues").mock(
        side_effect=[
            httpx.Response(
                200,
                json=[{"number": 1}],
                headers={
                    "etag": 'W/"abc"',
                    "x-ratelimit-limit": "5000",
                    "x-ratelimit-remaining": "4999",
                    "x-ratelimit-reset": "1800003600",
                },
            ),
            httpx.Response(304),
        ]
    )
    first = await gh.get("/repos/o/r/issues")
    assert first.data == [{"number": 1}] and first.etag == 'W/"abc"'
    second = await gh.get("/repos/o/r/issues", etag=first.etag)
    assert second.not_modified and second.etag == 'W/"abc"'
    assert route.calls[1].request.headers["If-None-Match"] == 'W/"abc"'
    assert route.calls[1].request.headers["Authorization"] == "Bearer tok"
    assert (gh.stats.counted, gh.stats.not_modified) == (1, 1)
    assert gh.rate_limit and gh.rate_limit.remaining == 4999


@respx.mock
async def test_get_all_follows_next_links(key_pair: tuple[str, str]) -> None:
    gh = make_client(key_pair[0])
    respx.get(f"{API_URL}/repos/o/r/issues", params={"page": "2"}).mock(
        return_value=httpx.Response(200, json=[{"number": 2}])
    )
    respx.get(f"{API_URL}/repos/o/r/issues").mock(
        return_value=httpx.Response(
            200,
            json=[{"number": 1}],
            headers={"link": f'<{API_URL}/repos/o/r/issues?page=2>; rel="next"'},
        )
    )
    assert await gh.get_all("/repos/o/r/issues") == [{"number": 1}, {"number": 2}]


@respx.mock
async def test_errors_keep_status(key_pair: tuple[str, str]) -> None:
    gh = make_client(key_pair[0])
    respx.get(f"{API_URL}/repos/o/r").mock(
        return_value=httpx.Response(404, json={"message": "Not Found"})
    )
    with pytest.raises(GitHubError, match="404: Not Found") as info:
        await gh.get("/repos/o/r")
    assert info.value.status == 404
