"""Live updates, notifications and the daily digest (roadmap 3.9)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from sf.accounts import UserStore
from sf.db import Pool
from sf.jobs.queue import JobQueue
from sf.live import Changes, listen
from sf.orchestrator.feature import FeatureState, FeatureStore
from sf.orchestrator.inbox import Inbox
from sf.orchestrator.notes import NoteStore
from sf.orchestrator.notify import NotificationStore, Notifier, digest_body
from sf.orchestrator.reconciler import reconcile_once
from sf.orchestrator.tasks import TaskStore
from sf.web import create_app
from tests.db_fixtures import new_feature
from tests.test_feature_actions import put
from tests.test_main_and_pulls import job
from tests.test_web import PASSWORD, csrf_from, log_in

S = FeatureState
REPO = "o/r"


# ---- the change feed -------------------------------------------------------------------


async def test_the_hub_fans_out_and_closes() -> None:
    hub = Changes(backlog=2)
    async with hub.subscribe() as a, hub.subscribe() as b:
        assert hub.subscribers == 2
        for table in ("features", "tasks", "notes"):  # b is slow: the third one is dropped
            hub.publish(table)
        assert [a.get_nowait(), a.get_nowait()] == ["features", "tasks"]
        assert b.qsize() == 2
    assert hub.subscribers == 0
    hub.close()
    async with hub.subscribe() as late:
        assert late.get_nowait() == ""  # subscribing after close ends at once


async def test_database_changes_reach_the_hub(pool: Pool, database_url: str) -> None:
    hub, stop = Changes(), asyncio.Event()
    async with hub.subscribe() as updates:
        listener = asyncio.create_task(listen(database_url, hub, stop))
        seen: set[str] = set()
        for i in range(50):  # until the listener is up: then the insert is seen
            await new_feature(pool, 100 + i, started=False)
            try:
                seen.add(await asyncio.wait_for(updates.get(), timeout=0.2))
                break
            except TimeoutError:
                continue
        assert seen == {"features"}
        await NoteStore(pool).say(REPO, 100, "hello", author="alexander")
        assert await asyncio.wait_for(updates.get(), timeout=5) == "notes"
        # An update that changes nothing (a page marking its notifications read) is no
        # change: else every open page reloads, marks again, and wakes the others.
        assert await NotificationStore(pool).mark_visited("alexander", "/features/100") == 0
        await NoteStore(pool).say(REPO, 100, "again", author="alexander")
        assert await asyncio.wait_for(updates.get(), timeout=5) == "notes"
        stop.set()
        await asyncio.wait_for(listener, timeout=5)
        assert hub.closed and await updates.get() == ""


# ---- notifications and the digest ------------------------------------------------------


async def setup(pool: Pool) -> tuple[Notifier, NotificationStore, UserStore]:
    users, store = UserStore(pool), NotificationStore(pool)
    await users.create("alexander", PASSWORD)
    inbox = Inbox(FeatureStore(pool), TaskStore(pool), NoteStore(pool), users)
    return Notifier(inbox, users, store), store, users


async def test_new_inbox_items_notify_once(pool: Pool) -> None:
    notifier, store, _ = await setup(pool)
    await new_feature(pool, 2, started=False)  # a draft: nothing new for anyone
    assert (await notifier.scan())["notified"] == 0
    feature = await put(pool, await new_feature(pool, 3), S.NEEDS_INFO)
    await NoteStore(pool).post(REPO, 3, "Which tags?", kind="question")
    assert (await notifier.scan())["notified"] == 1
    assert (await notifier.scan())["notified"] == 0  # already told
    [n] = await store.recent("alexander")
    assert n.title == "F-3 Tags: The factory has questions" and n.url == "/features/3"
    assert n.body == "Which tags?" and await store.unread("alexander") == 1

    # It leaves the inbox: read, nothing to look at. It comes back: that is news again.
    await put(pool, feature, S.SPEC_DRAFTING)
    assert (await notifier.scan())["notified"] == 0
    assert await store.unread("alexander") == 0
    await asyncio.sleep(0.01)
    await put(pool, feature, S.NEEDS_INFO)
    assert (await notifier.scan())["notified"] == 1
    assert await store.mark_read("alexander") == 1 and await store.unread("alexander") == 0


def test_digest_body_flags_what_waited_too_long() -> None:
    from sf.orchestrator.inbox import InboxItem

    now = datetime(2026, 12, 23, 8, tzinfo=UTC)
    old = InboxItem(kind="review", feature=3, title="Tags", what="The spec waits for review",
                    since=now - timedelta(days=4), url="/features/3/spec")  # fmt: skip
    new = InboxItem(kind="question", feature=4, title="X", what="The factory has questions",
                    since=now - timedelta(minutes=5), url="/features/4")  # fmt: skip
    assert digest_body([new, old], now, timedelta(hours=72)).splitlines() == [
        "- [F-3](/features/3/spec) Tags: The spec waits for review, waiting 4 days **overdue**",
        "- [F-4](/features/4) X: The factory has questions, waiting less than an hour",
    ]


def test_a_headline_names_what_waits_once() -> None:
    from sf.orchestrator.inbox import InboxItem

    now = datetime(2026, 12, 23, 8, tzinfo=UTC)

    def item(**kw: object) -> InboxItem:
        return InboxItem.model_validate({"kind": "review", "since": now, "url": "/"} | kw)

    pull = item(feature=None, pr=28, repo="o/r", title="Policy change",
                what="Pull request waits for your review")  # fmt: skip
    assert pull.headline == "#28 Policy change: Pull request waits for your review"
    task = item(feature=3, task_key="T1", title="Tags", what="T1 waits for review")
    assert task.headline == "F-3/T1 Tags: Waits for review"
    stopped = item(kind="task", feature=3, task_key="T2", title="Tags", what="T2 stopped: CI")
    assert stopped.headline == "F-3/T2 Tags: Stopped: CI"
    admin = item(kind="admin", feature=None, repo="o/r", title="Main isn't protected",
                 what="SF stopped merging in this repo")  # fmt: skip
    assert admin.headline == "Main isn't protected: SF stopped merging in this repo"


async def test_the_daily_digest(pool: Pool) -> None:
    notifier, store, users = await setup(pool)
    await users.create("dana", PASSWORD)  # nothing waits on dana: no digest
    await put(pool, await new_feature(pool, 3), S.NEEDS_INFO)
    assert await notifier.digest(job("digest.daily", day="2026-12-23")) == {
        "day": "2026-12-23", "digests": 1, "delivered": 0}  # fmt: skip
    assert (await notifier.digest(job("digest.daily", day="2026-12-23")))["digests"] == 0
    digest = await store.latest_digest("alexander")
    assert digest and digest.title == "Daily digest: 1 item waiting on you"
    assert "[F-3](/features/3)" in digest.body
    assert await store.latest_digest("dana") is None


async def test_the_reconciler_queues_the_scan_and_one_digest_a_day(pool: Pool) -> None:
    queue, features = JobQueue(pool), FeatureStore(pool)
    early = datetime(2026, 12, 23, 6).astimezone()
    await reconcile_once(features, queue, [REPO], window="1", digest_hour=8, now=early)
    kinds = [j.kind for j in await queue.list()]
    assert "notify.scan" in kinds and "digest.daily" not in kinds
    later = early.replace(hour=9)
    await reconcile_once(features, queue, [REPO], window="2", digest_hour=8, now=later)
    await reconcile_once(features, queue, [REPO], window="3", digest_hour=8, now=later)
    digests = [j for j in await queue.list() if j.kind == "digest.daily"]
    assert [j.payload for j in digests] == [{"day": early.date().isoformat()}]


# ---- the screens -----------------------------------------------------------------------


@pytest.fixture
async def live(pool: Pool) -> AsyncIterator[tuple[httpx.AsyncClient, Changes]]:
    hub = Changes()
    app = create_app(pool, repos=[REPO], changes=hub, heartbeat_s=0.05)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
        yield c, hub


async def test_notifications_page_and_digest_on_the_inbox(
    pool: Pool, live: tuple[httpx.AsyncClient, Changes]
) -> None:
    client, _ = live
    _, store, _ = await setup(pool)
    await log_in(client, "alexander")
    await store.add("alexander", "item:x", kind="waiting", title="F-3 The spec waits",
                    url="/features/3/spec")  # fmt: skip
    await store.add(
        "alexander",
        "digest:2026-12-23",
        kind="digest",
        title="Daily digest: 1 item waiting on you",
        body="- [F-3](/features/3) x",
    )
    home = await client.get("/")
    assert "Daily digest: 1 item waiting on you" in home.text
    assert 'data-live="/events"' in home.text and "/static/live.js" in home.text
    assert 'Notifications <span class="badge">2</span>' in home.text

    page = (await client.get("/notifications")).text
    [first, digest] = await store.recent("alexander")
    assert first.kind == "digest" and f'href="/notifications/{digest.id}"' in page
    opened = await client.get(f"/notifications/{digest.id}")
    assert opened.status_code == 303 and opened.headers["location"] == "/features/3/spec"
    assert await store.unread("alexander") == 1
    csrf = csrf_from(page)
    await client.post("/notifications/read", data={"csrf_token": csrf})
    assert await store.unread("alexander") == 0
    assert "Daily digest" not in (await client.get("/")).text  # read: off the inbox
    assert (await client.get("/notifications/999")).status_code == 404


async def test_visiting_the_page_a_notification_points_to_reads_it(
    pool: Pool, live: tuple[httpx.AsyncClient, Changes]
) -> None:
    client, _ = live
    _, store, _ = await setup(pool)
    await log_in(client, "alexander")
    await put(pool, await new_feature(pool, 3), S.NEEDS_INFO)
    await store.add("alexander", "item:a", kind="waiting", title="F-3 questions",
                    url="/features/3")  # fmt: skip
    await store.add("alexander", "item:b", kind="waiting", title="F-3 the spec",
                    url="/features/3/spec#review")  # fmt: skip
    await store.add("alexander", "digest:2026-12-24", kind="digest", title="Daily digest",
                    url="/")  # fmt: skip
    page = (await client.get("/features/3")).text
    assert 'Notifications <span class="badge">2</span>' in page  # counted after reading
    unread = {n.key for n in await store.recent("alexander") if n.read_at is None}
    assert unread == {"item:b", "digest:2026-12-24"}
    assert await store.mark_visited("alexander", "/features/3/spec") == 1  # anchor aside
    await client.get("/")
    assert await store.unread("alexander") == 1  # the digest waits until it is opened


async def test_the_event_stream(pool: Pool, live: tuple[httpx.AsyncClient, Changes]) -> None:
    client, hub = live
    assert (await client.get("/events")).status_code in (303, 401)  # login first
    await UserStore(pool).create("alexander", PASSWORD)
    await log_in(client, "alexander")
    request = asyncio.create_task(client.get("/events"))
    for _ in range(100):
        if hub.subscribers:
            break
        await asyncio.sleep(0.01)
    hub.publish("features")
    await asyncio.sleep(0.12)  # a heartbeat or two
    hub.close()
    response = await asyncio.wait_for(request, timeout=5)
    assert response.headers["content-type"].startswith("text/event-stream")
    body = response.text
    assert body.startswith("retry: 5000\n\n") and "event: change\ndata: features\n\n" in body
    assert ": ping\n\n" in body


async def test_without_a_feed_the_stream_says_so(pool: Pool) -> None:
    app = create_app(pool, repos=[REPO])
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await UserStore(pool).create("alexander", PASSWORD)
        await log_in(client, "alexander")
        assert (await client.get("/events")).status_code == 204
        assert "live.js" not in (await client.get("/")).text
