"""Reminders and escalation (roadmap 4.5) and the Telegram channel (5.4)."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import httpx

from sf.accounts import UserStore
from sf.db import Pool
from sf.orchestrator.feature import FeatureState, FeatureStore
from sf.orchestrator.inbox import Inbox
from sf.orchestrator.notes import NoteStore
from sf.orchestrator.notify import NotificationStore, Notifier, Times
from sf.orchestrator.tasks import TaskStore
from sf.telegram import Bot, Telegram, TelegramError, TelegramStore, message, to_html
from sf.web import create_app
from tests.db_fixtures import new_feature
from tests.test_feature_actions import put
from tests.test_web import PASSWORD, csrf_from, log_in

S = FeatureState
REPO = "o/r"


async def notifier_at(
    pool: Pool, now: datetime, *, times: Times | None = None, deliver: Any = None
) -> Notifier:
    users = UserStore(pool)
    inbox = Inbox(FeatureStore(pool), TaskStore(pool), NoteStore(pool), users)

    async def repo_times(repo: str) -> Times:
        assert repo == REPO
        return times or Times()

    return Notifier(inbox, users, NotificationStore(pool), times=repo_times, deliver=deliver,
                    clock=lambda: now)  # fmt: skip


async def waiting_since(pool: Pool, hours: float) -> datetime:
    """F-3 has a question for alexander since `hours` ago; returns now."""
    feature = await put(pool, await new_feature(pool, 3), S.NEEDS_INFO)
    return feature.updated_at + timedelta(hours=hours)


async def test_a_long_wait_is_reminded_once_then_escalated(pool: Pool) -> None:
    users, store = UserStore(pool), NotificationStore(pool)
    await users.create("alexander", PASSWORD, is_admin=True)
    await users.create("dana", PASSWORD, is_admin=True)
    now = await waiting_since(pool, 1)
    assert (await (await notifier_at(pool, now)).scan())["reminded"] == 0

    later = now + timedelta(hours=24)
    result = await (await notifier_at(pool, later)).scan()
    assert (result["reminded"], result["escalated"]) == (1, 0)
    assert (await (await notifier_at(pool, later)).scan())["reminded"] == 0  # once
    reminder = next(n for n in await store.recent("alexander") if n.kind == "reminder")
    assert reminder.title == "Reminder: F-3 Tags: The factory has questions"
    assert reminder.body == "Waiting on you for 25 hours." and reminder.url == "/features/3"

    overdue = now + timedelta(hours=72)
    assert (await (await notifier_at(pool, overdue)).scan())["escalated"] == 1
    [escalation] = [n for n in await store.recent("dana") if n.kind == "escalation"]
    assert escalation.title == "Overdue: F-3 Tags: The factory has questions"
    assert escalation.body == "Waiting on alexander for 3 days."

    # Dana visits the feature: her escalation is read. The item leaves: all are read.
    assert await store.mark_visited("dana", "/features/3") == 1
    await put(pool, await FeatureStore(pool).by_number(3), S.SPEC_DRAFTING)  # type: ignore[arg-type]
    await (await notifier_at(pool, overdue)).scan()
    assert await store.unread("alexander") == 0


async def test_solo_mode_has_no_one_to_escalate_to_and_times_come_from_policy(
    pool: Pool,
) -> None:
    await UserStore(pool).create("alexander", PASSWORD, is_admin=True)
    now = await waiting_since(pool, 5)
    quick = Times(remind_after=timedelta(hours=4), escalate_after=timedelta(hours=5))
    result = await (await notifier_at(pool, now, times=quick)).scan()
    assert (result["reminded"], result["escalated"]) == (1, 0)


async def test_drafts_and_paused_features_get_no_reminders(pool: Pool) -> None:
    await UserStore(pool).create("alexander", PASSWORD)
    draft = await new_feature(pool, 2, started=False)
    later = draft.updated_at + timedelta(days=5)
    result = await (await notifier_at(pool, later)).scan()
    assert result == {"notified": 0, "reminded": 0, "escalated": 0, "done": 0, "delivered": 0}


async def test_a_finished_feature_tells_its_owner_once(pool: Pool) -> None:
    users, store = UserStore(pool), NotificationStore(pool)
    await users.create("alexander", PASSWORD)
    await users.create("dana", PASSWORD, is_admin=True)
    feature = await new_feature(pool, 3)
    await FeatureStore(pool).set_owner(feature, "alexander")
    async with pool.connection() as conn:  # done now, through the transitions log
        await conn.execute("UPDATE features SET state = 'done', cost_usd = 4.5 WHERE number = 3")
        await conn.execute(
            "INSERT INTO feature_transitions (repo, number, from_state, to_state, reason)"
            " VALUES (%s, 3, 'verifying', 'done', 'verified')",
            (REPO,),
        )
    now = datetime.now().astimezone()
    assert (await (await notifier_at(pool, now)).scan())["done"] == 1
    assert (await (await notifier_at(pool, now)).scan())["done"] == 0  # once
    [n] = await store.recent("alexander")
    assert (n.kind, n.title, n.url) == ("done", "F-3 Tags is done", "/features/3")
    assert n.body == "Every acceptance criterion is met. It cost $4.50."
    assert await store.recent("dana") == []  # the owner is told, not the admins
    assert await store.mark_visited("alexander", "/features/3") == 1
    # A day later a first scan says nothing about it.
    later = now + timedelta(days=2)
    await users.create("erin", PASSWORD, is_admin=True)
    await FeatureStore(pool).set_owner(feature, "erin")
    assert (await (await notifier_at(pool, later)).scan())["done"] == 0


# ---- Telegram --------------------------------------------------------------------------


class FakeBot(Bot):
    def __init__(self, *, fail: bool = False) -> None:
        self.sent: list[tuple[int, str]] = []
        self.fail = fail

    async def call(self, method: str, **params: Any) -> Any:
        if method == "sendMessage":
            if self.fail:
                raise TelegramError("sendMessage: Forbidden: bot was blocked by the user")
            self.sent.append((params["chat_id"], params["text"]))
            return {}
        if method == "getMe":
            return {"username": "sf_test_bot"}
        raise AssertionError(method)


def from_chat(text: str, chat_id: int = 42) -> dict[str, Any]:
    return {"update_id": 1, "message": {"text": text, "chat": {
        "id": chat_id, "type": "private", "username": "alex"}}}  # fmt: skip


async def test_linking_a_chat_with_a_one_time_code(pool: Pool) -> None:
    await UserStore(pool).create("alexander", PASSWORD)
    store, bot = TelegramStore(pool), FakeBot()
    tg = Telegram(bot, store, base_url=None)
    code = await store.new_code("alexander")
    await tg.handle(from_chat("/start wrongcode-wrongcode"))
    assert "isn't valid" in bot.sent[-1][1]
    await tg.handle(from_chat(f"/start {code}"))
    link = await store.get("alexander")
    assert link and link.chat_id == 42 and link.chat_name == "alex" and link.code is None
    assert "Connected" in bot.sent[-1][1]
    await tg.handle(from_chat(f"/start {code}", chat_id=7))  # used once
    assert (await store.get("alexander")).chat_id == 42  # type: ignore[union-attr]
    await tg.handle(from_chat("/stop"))
    assert await store.get("alexander") is None


async def test_notifications_go_to_the_linked_chat(pool: Pool) -> None:
    await UserStore(pool).create("alexander", PASSWORD)
    store, bot = TelegramStore(pool), FakeBot()
    tg = Telegram(bot, store, base_url="https://sf.example.com")
    notes = NotificationStore(pool)
    await notes.add("alexander", "before", kind="waiting", title="Old news")
    await tg.handle(from_chat(f"/start {await store.new_code('alexander')}"))
    bot.sent.clear()
    now = await waiting_since(pool, 1)
    notifier = await notifier_at(pool, now, deliver=tg.deliver)
    assert (await notifier.scan())["delivered"] == 1  # only what came after linking
    [(chat, text)] = bot.sent
    assert chat == 42 and "<b>F-3 Tags: The factory has questions</b>" in text
    assert '<a href="https://sf.example.com/features/3">Open in the factory</a>' in text
    assert (await notifier.scan())["delivered"] == 0  # sent once

    failing = Telegram(FakeBot(fail=True), store, base_url=None)
    await notes.add("alexander", "new", kind="waiting", title="New")
    assert await failing.deliver() == 0
    assert "blocked" in ((await store.get("alexander")).error or "")  # type: ignore[union-attr]
    assert await tg.deliver() == 1  # retried, and the error cleared
    assert (await store.get("alexander")).error is None  # type: ignore[union-attr]


def test_messages_escape_and_link() -> None:
    assert to_html("- [F-3](/features/3) waits **4 days** <b>", "https://x") == (
        '- <a href="https://x/features/3">F-3</a> waits <b>4 days</b> &lt;b&gt;'
    )
    assert to_html("[F-3](/features/3)", None) == "F-3"
    text = message({"kind": "digest", "title": "Digest <1>", "body": "", "url": "/"}, None,
                   "http://127.0.0.1:8780")  # fmt: skip
    assert "Digest &lt;1&gt;" in text and "In the factory: http://127.0.0.1:8780/" in text


async def test_the_account_page_connects_telegram(pool: Pool) -> None:
    await UserStore(pool).create("alexander", PASSWORD)
    app = create_app(pool, repos=[REPO])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://t") as client:  # fmt: skip
        await log_in(client)
        page = (await client.get("/account")).text
        assert "Not set up in this factory" in page
        await TelegramStore(pool).set_bot("sf_test_bot")
        page = (await client.get("/account")).text
        csrf = csrf_from(page)
        assert "Connect Telegram" in page
        await client.post("/account/telegram/connect", data={"csrf_token": csrf})
        page = (await client.get("/account")).text
        code = (await TelegramStore(pool).get("alexander")).code  # type: ignore[union-attr]
        assert f"https://t.me/sf_test_bot?start={code}" in page
        await Telegram(FakeBot(), TelegramStore(pool), base_url=None).handle(
            from_chat(f"/start {code}")
        )
        page = (await client.get("/account")).text
        assert "Connected to <strong>alex</strong>" in page
        await client.post("/account/telegram/test", data={"csrf_token": csrf})
        async with pool.connection() as conn:
            cur = await conn.execute("SELECT kind, payload FROM jobs")
            assert [(r["kind"], r["payload"]) for r in await cur.fetchall()] == [
                ("telegram.test", {"username": "alexander"})
            ]
        await client.post("/account/telegram/disconnect", data={"csrf_token": csrf})
        assert await TelegramStore(pool).get("alexander") is None
