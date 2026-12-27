from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from sf.accounts import UserStore
from sf.db import Pool
from sf.jobs.queue import JobQueue
from sf.orchestrator.feature import FeatureState, FeatureStore
from sf.orchestrator.notes import NoteStore
from sf.orchestrator.tasks import TaskState, TaskStore
from sf.web import bind, create_app, run_web
from sf.web.security import LoginThrottle

PASSWORD = "correct horse battery"
REPO = "o/r"


@pytest.fixture
async def client(pool: Pool) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(pool, repos=[REPO], throttle=LoginThrottle(per_user=3, per_ip=10))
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
    store = FeatureStore(pool)
    feature = await store.new(REPO, "Bulk export", created_by="alexander")
    await store.start(feature, actor="alexander")

    response = await log_in(client, next="/?tab=all")
    assert response.status_code == 303 and response.headers["location"] == "/?tab=all"
    cookie = response.headers["set-cookie"]
    assert "sf_session=" in cookie and "HttpOnly" in cookie and "SameSite=lax" in cookie

    home = await client.get("/")
    assert home.status_code == 200 and "Nothing is waiting on you" in home.text
    listed = (await client.get("/features")).text
    assert f"F-{feature.number}" in listed and "Bulk export" in listed
    assert "triage" in listed and 'href="/features/new"' in listed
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


# ---- features --------------------------------------------------------------------------


async def logged_in(pool: Pool, client: httpx.AsyncClient) -> str:
    """Log in as alexander; returns the session's CSRF token."""
    await UserStore(pool).create("alexander", PASSWORD)
    await log_in(client)
    return csrf_from((await client.get("/features/new")).text)


async def jobs(pool: Pool) -> list[tuple[str, dict[str, object]]]:
    return [(j.kind, j.payload) for j in await JobQueue(pool).list()]


async def test_create_a_draft_then_start_it(pool: Pool, client: httpx.AsyncClient) -> None:
    csrf = await logged_in(pool, client)
    form = {"title": "Bulk export", "description": "Export **all** notes.", "csrf_token": csrf}

    empty = await client.post("/features", data={**form, "title": "  "})
    assert empty.status_code == 400 and "Give the feature a title." in empty.text
    assert "Export **all** notes." in empty.text  # what was typed is kept

    saved = await client.post("/features", data=form)
    assert saved.status_code == 303
    number = int(saved.headers["location"].rsplit("/", 1)[1])
    feature = await FeatureStore(pool).by_number(number)
    assert feature and feature.state == FeatureState.DRAFT and feature.owner == "alexander"
    assert await jobs(pool) == []  # a draft waits

    page = await client.get(f"/features/{number}")
    assert page.status_code == 200
    assert "<strong>all</strong>" in page.text  # the description is rendered as Markdown
    assert "Start planning" in page.text and "Cancel feature" in page.text

    started = await client.post(f"/features/{number}/start", data={"csrf_token": csrf})
    assert started.headers["location"] == f"/features/{number}?queued=start"
    again = await client.post(f"/features/{number}/start", data={"csrf_token": csrf})
    assert again.status_code == 303  # a double click
    assert await jobs(pool) == [
        ("feature.start", {"repo": REPO, "number": number, "actor": "alexander"})
    ]  # one job: keyed by when the feature entered its state
    assert "Start planning requested" in (await client.get(f"/features/{number}?queued=start")).text


async def test_create_and_start_at_once(pool: Pool, client: httpx.AsyncClient) -> None:
    csrf = await logged_in(pool, client)
    data = {"title": "Tags", "then": "start", "csrf_token": csrf}
    await client.post("/features", data=data)
    [(kind, payload)] = await jobs(pool)
    assert kind == "feature.start" and payload["actor"] == "alexander"


async def test_actions_follow_the_state(pool: Pool, client: httpx.AsyncClient) -> None:
    csrf = await logged_in(pool, client)
    store = FeatureStore(pool)
    feature = await store.start(await store.new(REPO, "Tags", created_by="bob"), actor="bob")
    n = feature.number
    page = (await client.get(f"/features/{n}")).text
    assert f'action="/features/{n}/cancel"' in page
    assert (
        f'action="/features/{n}/start"' not in page and f'action="/features/{n}/retry"' not in page
    )
    refused = await client.post(f"/features/{n}/start", data={"csrf_token": csrf})
    assert refused.status_code == 409
    assert (
        await client.post(f"/features/{n}/frobnicate", data={"csrf_token": csrf})
    ).status_code == 409
    assert (await client.get("/features/999")).status_code == 404

    feature = await store.transition(feature, FeatureState.BLOCKED_HUMAN, reason="questions")
    await NoteStore(pool).post(REPO, n, "Which **format**?", kind="question")
    page = (await client.get(f"/features/{n}")).text
    assert f'action="/features/{n}/retry"' in page and "Which <strong>format</strong>?" in page
    await client.post(f"/features/{n}/retry", data={"csrf_token": csrf})
    assert [k for k, _ in await jobs(pool)] == ["feature.retry"]


async def test_edit_the_description(pool: Pool, client: httpx.AsyncClient) -> None:
    csrf = await logged_in(pool, client)
    store = FeatureStore(pool)
    feature = await store.new(REPO, "Tags", "old", created_by="alexander")
    n = feature.number
    form = {"title": "Tags v2", "description": "Answers: AND.", "csrf_token": csrf}
    assert (await client.post(f"/features/{n}/edit", data=form)).status_code == 303
    edited = await store.by_number(n)
    assert edited and (edited.title, edited.description) == ("Tags v2", "Answers: AND.")
    untitled = await client.post(f"/features/{n}/edit", data={**form, "title": ""})
    assert untitled.status_code == 400
    forged = await client.post(f"/features/{n}/edit", data={**form, "csrf_token": "x"})
    assert forged.status_code == 403

    await store.transition(edited, FeatureState.CANCELLED, reason="t")
    assert (await client.post(f"/features/{n}/edit", data=form)).status_code == 409


async def test_feature_buttons_need_csrf(pool: Pool, client: httpx.AsyncClient) -> None:
    await logged_in(pool, client)
    feature = await FeatureStore(pool).new(REPO, "Tags", created_by="alexander")
    assert (await client.post("/features", data={"title": "x"})).status_code == 403
    assert (await client.post(f"/features/{feature.number}/start", data={})).status_code == 403
    assert await jobs(pool) == []


async def test_retry_a_blocked_task(pool: Pool, client: httpx.AsyncClient) -> None:
    csrf = await logged_in(pool, client)
    store, tasks = FeatureStore(pool), TaskStore(pool)
    feature = await store.start(await store.new(REPO, "Tags", created_by="a"), actor="a")
    n = feature.number
    await tasks.record(REPO, n, "T1", title="Core", state=TaskState.READY, plan_revision=1)
    await tasks.record(REPO, n, "T2", title="CLI", state=TaskState.BLOCKED, plan_revision=1)
    t1 = await tasks.get(REPO, n, "T1")
    assert t1
    await tasks.move(t1, TaskState.BLOCKED_HUMAN, data={"blocked_from": "ready"})

    page = (await client.get(f"/features/{n}")).text
    assert f"/features/{n}/tasks/T1/retry" in page and f"/features/{n}/tasks/T2/retry" not in page
    url = f"/features/{n}/tasks/T1/retry"
    assert (await client.post(url, data={"csrf_token": csrf})).status_code == 303
    assert (await client.post(url, data={"csrf_token": csrf})).status_code == 303
    assert await jobs(pool) == [("feature.retry", {
        "repo": REPO, "number": n, "actor": "alexander", "feature": n, "key": "T1",
    })]  # fmt: skip
    blocked = await client.post(f"/features/{n}/tasks/T2/retry", data={"csrf_token": csrf})
    assert blocked.status_code == 409
    missing = await client.post(f"/features/{n}/tasks/T9/retry", data={"csrf_token": csrf})
    assert missing.status_code == 404

    # Allow more files: filled in with what the coder said it needs, then retried.
    t1 = await tasks.get(REPO, n, "T1")
    assert t1
    await tasks.update(t1, data={"blocked": "Both edits need `svc/tests/test_api.py`."})
    async with pool.connection() as conn:
        await conn.execute("UPDATE features SET state = 'in_delivery' WHERE number = %s", (n,))
    page = (await client.get(f"/features/{n}/tasks/T1")).text
    assert f'action="/features/{n}/tasks/T1/allow"' in page
    assert ">svc/tests/test_api.py</textarea>" in page
    allow = f"/features/{n}/tasks/T1/allow"
    bad = await client.post(allow, data={"csrf_token": csrf, "paths": "../x"})
    assert bad.status_code == 400
    ok = await client.post(allow, data={"csrf_token": csrf, "paths": "svc/tests/test_api.py"})
    assert ok.status_code == 303
    assert ("feature.retry", {
        "repo": REPO, "number": n, "actor": "alexander", "feature": n, "key": "T1",
        "allow": ["svc/tests/test_api.py"],
    }) in await jobs(pool)  # fmt: skip


def test_paths_a_person_allows_stay_in_the_repo() -> None:
    from sf.web.app import mentioned_files, repo_globs

    assert repo_globs(" `a/b.py`\n\nc/**, a/b.py ") == ["a/b.py", "c/**"]
    for bad in ("/etc/passwd", "a/../../x", "**", "", "~/x"):
        with pytest.raises(ValueError):
            repo_globs(bad)
    note = ("Both fixes need `services/api/tests/test_api.py` and `pkg/core/x.py`; "
            "`services` and `notes_core` aren't files.")  # fmt: skip
    assert mentioned_files(note, ["pkg/core/**"]) == ["services/api/tests/test_api.py"]


async def test_without_a_repo_features_cannot_be_created(pool: Pool) -> None:
    app = create_app(pool)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        csrf = await logged_in(pool, client)
        assert 'href="/features/new"' not in (await client.get("/")).text
        refused = await client.post("/features", data={"title": "x", "csrf_token": csrf})
        assert refused.status_code == 409


def test_times_are_utc_for_the_browser_to_show_in_its_zone() -> None:
    from datetime import UTC, datetime, timedelta, timezone

    from sf.web.app import server_time, when

    cet = timezone(timedelta(hours=1))
    at = datetime(2026, 12, 27, 15, 10, 30, tzinfo=cet)
    assert (
        str(when(at))
        == '<time class="when" datetime="2026-12-27T14:10:30Z">2026-12-27 14:10 UTC</time>'
    )
    assert when(at.replace(tzinfo=None)) == when(datetime(2026, 12, 27, 15, 10, 30, tzinfo=UTC))
    assert str(when(None)) == ""
    assert server_time(at).startswith("2026-12-27 ") and server_time(None) == ""


def test_open_pages_know_the_release_they_came_from(tmp_path: Path, monkeypatch: Any) -> None:
    """Every page carries one hash of the static files (7.6): `release.js` reloads a tab
    in full once a swapped-in page has another one."""
    from sf.web import app as web

    (tmp_path / "static").mkdir()
    (tmp_path / "static" / "style.css").write_text("a {}")
    monkeypatch.setattr(web, "HERE", tmp_path)
    before = web.assets_version()
    assert len(before) == 10 and web.assets_version() == before
    (tmp_path / "static" / "style.css").write_text("a { color: red }")
    assert web.assets_version() != before
