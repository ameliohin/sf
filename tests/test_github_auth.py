from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import jwt
import pytest
import respx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from sf.github.auth import API_URL, GitHubAppAuth, GitHubAuthError
from sf.settings import load_settings

NOW = 1_800_000_000.0


@pytest.fixture(scope="module")
def key_pair() -> tuple[str, str]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    public = (
        key.public_key()
        .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        .decode()
    )
    return private, public


class Clock:
    def __init__(self, now: float) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def make_auth(private_key: str, clock: Clock) -> GitHubAppAuth:
    client = httpx.AsyncClient(base_url=API_URL)
    return GitHubAppAuth(42, private_key, client=client, clock=clock)


def token_response(token: str, expires_in: timedelta) -> httpx.Response:
    expires = datetime.fromtimestamp(NOW, UTC) + expires_in
    return httpx.Response(201, json={"token": token, "expires_at": expires.isoformat()})


def test_app_jwt_claims(key_pair: tuple[str, str]) -> None:
    private, public = key_pair
    auth = make_auth(private, Clock(NOW))
    claims = jwt.decode(
        auth.app_jwt(),
        public,
        algorithms=["RS256"],
        options={"verify_exp": False, "verify_iat": False},
    )
    assert claims == {"iat": int(NOW) - 60, "exp": int(NOW) + 540, "iss": "42"}


@respx.mock
async def test_installation_token_is_cached_until_near_expiry(key_pair: tuple[str, str]) -> None:
    clock = Clock(NOW)
    route = respx.post(f"{API_URL}/app/installations/7/access_tokens").mock(
        side_effect=[
            token_response("tok-1", timedelta(hours=1)),
            token_response("tok-2", timedelta(hours=2)),
        ]
    )
    auth = make_auth(key_pair[0], clock)

    assert await auth.installation_token(7) == "tok-1"
    clock.now = NOW + 50 * 60  # 10 minutes before expiry: still fresh
    assert await auth.installation_token(7) == "tok-1"
    assert route.call_count == 1

    clock.now = NOW + 56 * 60  # inside the 5-minute refresh margin
    assert await auth.installation_token(7) == "tok-2"
    assert route.call_count == 2
    assert route.calls[0].request.headers["Authorization"].startswith("Bearer ey")


@respx.mock
async def test_errors_carry_github_message(key_pair: tuple[str, str]) -> None:
    respx.get(f"{API_URL}/app").mock(
        return_value=httpx.Response(401, json={"message": "A JSON web token could not be decoded"})
    )
    auth = make_auth(key_pair[0], Clock(NOW))
    with pytest.raises(GitHubAuthError, match=r"GET /app → 401: A JSON web token"):
        await auth.get_app()


@respx.mock
async def test_installation_repositories_use_installation_token(
    key_pair: tuple[str, str],
) -> None:
    respx.post(f"{API_URL}/app/installations/7/access_tokens").mock(
        return_value=token_response("tok-1", timedelta(hours=1))
    )
    repos = respx.get(f"{API_URL}/installation/repositories").mock(
        return_value=httpx.Response(200, json={"repositories": [{"full_name": "o/r"}]})
    )
    auth = make_auth(key_pair[0], Clock(NOW))
    assert await auth.installation_repositories(7) == [{"full_name": "o/r"}]
    assert repos.calls[0].request.headers["Authorization"] == "Bearer tok-1"


def test_settings_from_env_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for var in ("SF_GITHUB_APP_ID", "SF_GITHUB_INSTALLATION_ID", "SF_EVENT_SOURCE"):
        monkeypatch.delenv(var, raising=False)
    env = tmp_path / "env"
    env.write_text(
        "# comment\nSF_GITHUB_APP_ID=6064859\nSF_GITHUB_INSTALLATION_ID='189178627'\n"
        "SF_GITHUB_PRIVATE_KEY_PATH=~/key.pem\n"
    )
    settings = load_settings(env)
    assert settings.github_app_id == 6064859
    assert settings.github_installation_id == 189178627
    assert settings.github_private_key_path == Path("~/key.pem").expanduser()
    assert settings.event_source == "poll"

    monkeypatch.setenv("SF_EVENT_SOURCE", "both")
    assert load_settings(env).event_source == "both"
