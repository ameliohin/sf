from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator

import httpx
import pytest

from sf.accounts import UserStore
from sf.db import Pool
from sf.orchestrator.feature import FeatureStore
from sf.web import bind, create_app, run_web
from sf.web.security import LoginThrottle

PASSWORD = "correct horse battery"


@pytest.fixture
async def client(pool: Pool) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(pool, throttle=LoginThrottle(per_user=3, per_ip=10))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
        yield c


def csrf_from(html: str) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert match, "no CSRF field on the page"
    return match.group(1)


async def log_in(
    client: httpx.AsyncClient, username: str = "alexander", password: str = PASSWORD, **form: str
) -> httpx.Response:
    page = await client.get("/login")
    data = {"username": username, "password": password, "csrf_token": csrf_from(page.text)}
    return await client.post("/login", data={**data, **form})


async def test_no_accounts_page_explains_the_cli(client: httpx.AsyncClient) -> None:
    page = await client.get("/login")
    assert page.status_code == 200
    assert "sf user create &lt;name&gt; --admin" in page.text
    assert 'name="password"' not in page.text


async def test_pages_need_login(client: httpx.AsyncClient) -> None:
    page = await client.get("/?x=1")
    assert page.status_code == 303
    assert page.headers["location"] == "/login?next=/%3Fx%3D1"
    htmx = await client.get("/", headers={"HX-Request": "true"})
    assert htmx.status_code == 401 and htmx.headers["hx-redirect"].startswith("/login?next=")
    assert (await client.get("/healthz")).text == "ok"


async def test_login_logout_flow(pool: Pool, client: httpx.AsyncClient) -> None:
    await UserStore(pool).create("alexander", PASSWORD, display_name="Alexander", is_admin=True)
    await FeatureStore(pool).create("o/r", 7, "Bulk export", actor="alexander", reason="test")

    response = await log_in(client, next="/?tab=all")
    assert response.status_code == 303 and response.headers["location"] == "/?tab=all"
    cookie = response.headers["set-cookie"]
    assert "sf_session=" in cookie and "HttpOnly" in cookie and "SameSite=lax" in cookie

    home = await client.get("/")
    assert home.status_code == 200
    assert "F-7" in home.text and "Bulk export" in home.text and "triage" in home.text
    assert "Alexander" in home.text and "admin" in home.text
    assert home.headers["cache-control"] == "no-store"
    assert "frame-ancestors 'none'" in home.headers["content-security-policy"]

    # Logged in, /login goes straight on.
    again = await client.get("/login?next=/x")
    assert again.status_code == 303 and again.headers["location"] == "/x"

    out = await client.post("/logout", data={"csrf_token": csrf_from(home.text)})
    assert out.status_code == 303 and out.headers["location"] == "/login"
    assert (await client.get("/")).status_code == 303


async def test_wrong_password_then_throttled(pool: Pool, client: httpx.AsyncClient) -> None:
    await UserStore(pool).create("alexander", PASSWORD)
    for _ in range(3):
        response = await log_in(client, password="wrong password")
        assert response.status_code == 400 and "Wrong username or password" in response.text
        assert 'value="alexander"' in response.text  # the username is kept
    response = await log_in(client)  # the right password, but locked for now
    assert response.status_code == 429 and "Too many failed attempts" in response.text


async def test_login_rejects_offsite_next(pool: Pool, client: httpx.AsyncClient) -> None:
    await UserStore(pool).create("alexander", PASSWORD)
    response = await log_in(client, next="https://evil.example/")
    assert response.headers["location"] == "/"


async def test_csrf_is_required(pool: Pool, client: httpx.AsyncClient) -> None:
    await UserStore(pool).create("alexander", PASSWORD)
    await client.get("/login")  # sets the pre-login CSRF cookie
    data = {"username": "alexander", "password": PASSWORD}
    assert (await client.post("/login", data=data)).status_code == 403
    assert (await client.post("/login", data={**data, "csrf_token": "x"})).status_code == 403
    page = await client.get("/login")
    cross = await client.post(
        "/login",
        data={**data, "csrf_token": csrf_from(page.text)},
        headers={"Origin": "https://evil.example"},
    )
    assert cross.status_code == 403

    await log_in(client)
    assert (await client.post("/logout", data={})).status_code == 403
    assert (await client.get("/")).status_code == 200  # still logged in
    home = await client.get("/")
    by_header = await client.post("/logout", headers={"X-CSRF-Token": csrf_from(home.text)})
    assert by_header.status_code == 303


async def test_disabled_user_is_logged_out(pool: Pool, client: httpx.AsyncClient) -> None:
    users = UserStore(pool)
    await users.create("alexander", PASSWORD)
    await log_in(client)
    assert (await client.get("/")).status_code == 200
    await users.set_disabled("alexander", True)
    assert (await client.get("/")).status_code == 303


async def test_run_web_serves_and_stops(pool: Pool) -> None:
    sock = bind("127.0.0.1", 0)
    port = sock.getsockname()[1]
    stop = asyncio.Event()
    task = asyncio.create_task(run_web(create_app(pool), sock, stop=stop))
    async with httpx.AsyncClient() as http:
        for _ in range(50):
            try:
                response = await http.get(f"http://127.0.0.1:{port}/healthz")
                break
            except httpx.ConnectError:
                await asyncio.sleep(0.05)
        else:
            pytest.fail("the server did not start")
    assert response.text == "ok"
    stop.set()
    await asyncio.wait_for(task, timeout=5)


def test_bind_reports_a_port_in_use() -> None:
    first = bind("127.0.0.1", 0)
    first.listen()  # Linux lets two SO_REUSEADDR sockets bind while neither listens
    try:
        with pytest.raises(OSError):
            bind("127.0.0.1", first.getsockname()[1])
    finally:
        first.close()
