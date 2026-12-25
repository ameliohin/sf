"""Notifications and the daily digest (ARCHITECTURE.md §8.7, §6.7).

The inbox is computed from the state, so it is always right but says nothing about what is
*new*. A notification records that an item reached a person: the notifier diffs everyone's
inbox against what they were already told, level-triggered like everything else, so a
missed run loses nothing. A notification is read once the person opens it, visits the
page it points to, or the item leaves their inbox (someone else acted, the work moved on):
the unread badge counts only what still needs looking at. The daily digest lists what has
been waiting on each person, and flags what has waited past the escalation time: in solo
mode there is no one else to escalate to (§6.7).

Reminders (roadmap 4.5): an item that has waited past the repo's `reminders.remind_after`
(24 h by default) gets a second notification, a reminder. One past `escalate_after` (72 h)
is escalated: every other active admin is told what waits on whom. With no other admin
(solo mode) the digest's overdue flag is the escalation. Reminders and escalations turn
read like the item's own notification.

Channels (roadmap 5.4): after each pass, `deliver` sends what is new to the people who
linked a chat (Telegram).
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Any, Literal

from pydantic import BaseModel

from sf.accounts import UserStore
from sf.db import Pool
from sf.jobs.queue import Job
from sf.orchestrator.inbox import Inbox, InboxItem

log = logging.getLogger(__name__)

Kind = Literal["waiting", "reminder", "escalation", "done", "digest"]
ITEM_KINDS = ("waiting", "reminder", "escalation")
"""Notifications about one inbox item: read when the item is visited or leaves."""
ESCALATE_AFTER = timedelta(hours=72)  # policy.yaml's default `escalate_after`
REMIND_AFTER = timedelta(hours=24)  # policy.yaml's default `remind_after`
NO_REMINDERS = ("draft", "paused")  # waiting on nobody but their owner's choice
VISITED_KINDS = (*ITEM_KINDS, "done")
"""Read when the page they point to is visited."""
DONE_WITHIN = timedelta(days=1)
"""A feature done longer ago than this isn't announced (so a first scan doesn't flood)."""


class Notification(BaseModel):
    id: int
    username: str
    key: str
    kind: Kind
    title: str
    body: str
    url: str
    created_at: datetime
    read_at: datetime | None = None


class NotificationStore:
    def __init__(self, pool: Pool) -> None:
        self.pool = pool

    async def add(
        self, username: str, key: str, *, kind: Kind, title: str, body: str = "", url: str = "/"
    ) -> bool:
        """False when this person already had it."""
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "INSERT INTO notifications (username, key, kind, title, body, url)"
                " VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (username, key) DO NOTHING"
                " RETURNING id",
                (username, key, kind, title[:300], body, url),
            )
            return await cur.fetchone() is not None

    async def unread(self, username: str) -> int:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT count(*) AS n FROM notifications WHERE username = %s AND read_at IS NULL",
                (username,),
            )
            row = await cur.fetchone()
        return row["n"] if row else 0

    async def recent(self, username: str, *, limit: int = 100) -> list[Notification]:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT * FROM notifications WHERE username = %s"
                " ORDER BY created_at DESC, id DESC LIMIT %s",
                (username, limit),
            )
            rows = await cur.fetchall()
        return [Notification.model_validate(r) for r in rows]

    async def get(self, username: str, id: int) -> Notification | None:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT * FROM notifications WHERE username = %s AND id = %s", (username, id)
            )
            row = await cur.fetchone()
        return Notification.model_validate(row) if row else None

    async def latest_digest(self, username: str) -> Notification | None:
        """Today's digest while it is unread: the inbox shows it on top."""
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT * FROM notifications WHERE username = %s AND kind = 'digest'"
                " AND read_at IS NULL ORDER BY created_at DESC LIMIT 1",
                (username,),
            )
            row = await cur.fetchone()
        return Notification.model_validate(row) if row else None

    async def mark_read(self, username: str, id: int | None = None) -> int:
        """Mark one notification read, or all of them."""
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "UPDATE notifications SET read_at = now() WHERE username = %(u)s"
                " AND read_at IS NULL AND (%(id)s::bigint IS NULL OR id = %(id)s)",
                {"u": username, "id": id},
            )
            return cur.rowcount

    async def mark_visited(self, username: str, path: str) -> int:
        """Mark read the item notifications that point to this page (query and anchor
        aside). The digest stays: it points to the inbox, and is read when opened."""
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "UPDATE notifications SET read_at = now() WHERE username = %s"
                " AND read_at IS NULL AND kind = ANY(%s)"
                " AND split_part(split_part(url, '#', 1), '?', 1) = %s",
                (username, list(VISITED_KINDS), path),
            )
            return cur.rowcount

    async def mark_gone(self, username: str, waiting: list[str]) -> int:
        """Mark read the item notifications whose item is no longer in the inbox
        (`waiting`: the keys of the items that are)."""
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "UPDATE notifications SET read_at = now() WHERE username = %s"
                " AND read_at IS NULL AND kind = ANY(%s) AND NOT (key = ANY(%s))",
                (username, list(ITEM_KINDS), waiting),
            )
            return cur.rowcount

    async def purge(self, *, older_than: timedelta = timedelta(days=90)) -> int:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "DELETE FROM notifications WHERE read_at IS NOT NULL AND created_at < %s",
                (datetime.now().astimezone() - older_than,),
            )
            return cur.rowcount


def _age(since: datetime, now: datetime) -> str:
    hours = int((now - since).total_seconds() // 3600)
    if hours < 1:
        return "less than an hour"
    if hours < 48:
        return f"{hours} hour{'s' if hours > 1 else ''}"
    return f"{hours // 24} days"


def digest_body(items: list[InboxItem], now: datetime, escalate_after: timedelta) -> str:
    """The digest in Markdown: what has waited longest first, overdue items flagged."""
    lines = []
    for item in sorted(items, key=lambda i: i.since):
        overdue = now - item.since >= escalate_after
        flag = " **overdue**" if overdue else ""
        lines.append(f"- [{item.ref}]({item.url}) {item.what}: waiting "
                     f"{_age(item.since, now)}{flag}")  # fmt: skip
    return "\n".join(lines)


class Times(BaseModel):
    """When a repo's waiting items are reminded and escalated (`reminders` in its policy)."""

    remind_after: timedelta = REMIND_AFTER
    escalate_after: timedelta = ESCALATE_AFTER


class Notifier:
    def __init__(
        self,
        inbox: Inbox,
        users: UserStore,
        store: NotificationStore,
        *,
        escalate_after: timedelta = ESCALATE_AFTER,
        times: Callable[[str], Awaitable[Times]] | None = None,
        deliver: Callable[[], Awaitable[int]] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        """`times(repo)`: the repo's reminder times (its policy); without it, the defaults.
        `deliver()`: sends new notifications to linked chats after each pass."""
        self.inbox, self.users, self.store = inbox, users, store
        self.escalate_after = escalate_after
        self.times = times
        self.deliver = deliver
        self._clock = clock or (lambda: datetime.now().astimezone())

    async def _times(self, repo: str, cache: dict[str, Times]) -> Times:
        if repo not in cache:
            try:
                cache[repo] = await self.times(repo) if self.times and repo else Times()
            except Exception:
                log.exception("couldn't read the reminder times of %s: using the defaults", repo)
                cache[repo] = Times()
        return cache[repo]

    async def scan(self, job: Job | None = None) -> dict[str, Any]:
        """`notify.scan`: tell each person about the items new in their inbox, remind
        them of what waited too long, and escalate what is overdue to the other admins."""
        now = self._clock()
        sent = reminded = escalated = 0
        active = [u for u in await self.users.list() if not u.disabled]
        admins = [u.username for u in active if u.is_admin]
        keys: dict[str, list[str]] = {u.username: [] for u in active}
        escalations: list[tuple[str, str, InboxItem, str]] = []  # (to, key, item, on whom)
        times: dict[str, Times] = {}
        for user in active:
            name = user.username
            for item in await self.inbox.for_user(user):
                if item.kind == "draft":  # their own unstarted drafts: nothing new
                    continue
                keys[name].append(f"item:{item.key}")
                sent += await self.store.add(
                    name, keys[name][-1], kind="waiting",
                    title=f"{item.ref} {item.what}", body=item.detail[:2000], url=item.url,
                )  # fmt: skip
                if item.kind in NO_REMINDERS:
                    continue
                t = await self._times(item.repo, times)
                waited = now - item.since
                if waited >= t.remind_after:
                    keys[name].append(f"remind:{item.key}")
                    reminded += await self.store.add(
                        name, keys[name][-1], kind="reminder",
                        title=f"Reminder: {item.ref} {item.what}",
                        body=f"Waiting on you for {_age(item.since, now)}.", url=item.url,
                    )  # fmt: skip
                if waited >= t.escalate_after:
                    for admin in admins:
                        if admin != name:
                            escalations.append((admin, f"escalate:{item.key}:{name}", item, name))
        for admin, key, item, whom in escalations:
            keys[admin].append(key)
            escalated += await self.store.add(
                admin, key, kind="escalation",
                title=f"Overdue: {item.ref} {item.what}",
                body=f"Waiting on {whom} for {_age(item.since, now)}.", url=item.url,
            )  # fmt: skip
        for name, waiting in keys.items():
            await self.store.mark_gone(name, waiting)
        done = await self._done(now, active)
        if sent or reminded or escalated or done:
            log.info("notified %d new inbox item(s), %d reminder(s), %d escalation(s), "
                     "%d done", sent, reminded, escalated, done)  # fmt: skip
        delivered = await self._deliver()
        return {"notified": sent, "reminded": reminded, "escalated": escalated, "done": done,
                "delivered": delivered}  # fmt: skip

    async def _done(self, now: datetime, active: list[Any]) -> int:
        """Tell each finished feature's owner it is done (admins, if it has no active
        owner), once."""
        names = {u.username for u in active}
        admins = [u.username for u in active if u.is_admin]
        sent = 0
        for feature, at in await self.inbox.features.finished_since(now - DONE_WITHIN):
            to = [feature.owner] if feature.owner and feature.owner in names else admins
            for name in to:
                sent += await self.store.add(
                    name, f"done:F-{feature.number}:{at.isoformat()}", kind="done",
                    title=f"{feature.ref} {feature.title} is done",
                    body=f"Every acceptance criterion is met. It cost ${feature.cost_usd:.2f}.",
                    url=f"/features/{feature.number}",
                )  # fmt: skip
        return sent

    async def _deliver(self) -> int:
        if self.deliver is None:
            return 0
        try:
            return await self.deliver()
        except Exception:  # a chat being down must not stop notifications
            log.exception("couldn't deliver notifications to chats")
            return 0

    async def digest(self, job: Job) -> dict[str, Any]:
        """`digest.daily`: one digest per person with something waiting, once a day."""
        day = job.payload["day"]
        now, sent = self._clock(), 0
        for user in await self.users.list():
            if user.disabled:
                continue
            items = [i for i in await self.inbox.for_user(user) if i.kind != "draft"]
            if not items:
                continue
            overdue = sum(now - i.since >= self.escalate_after for i in items)
            title = (f"Daily digest: {len(items)} item{'s' if len(items) > 1 else ''} "
                     f"waiting on you") + (f", {overdue} overdue" if overdue else "")  # fmt: skip
            sent += await self.store.add(
                user.username, f"digest:{day}", kind="digest", title=title,
                body=digest_body(items, now, self.escalate_after), url="/",
            )  # fmt: skip
        await self.store.purge()
        return {"day": day, "digests": sent, "delivered": await self._deliver()}
