"""Notifications and the daily digest (ARCHITECTURE.md §8.7, §6.7).

The inbox is computed from the state, so it is always right but says nothing about what is
*new*. A notification records that an item reached a person: the notifier diffs everyone's
inbox against what they were already told, level-triggered like everything else, so a
missed run loses nothing. A notification is read once the person opens it, visits the
page it points to, or the item leaves their inbox (someone else acted, the work moved on):
the unread badge counts only what still needs looking at. The daily digest lists what has
been waiting on each person, and flags what has waited past the escalation time: in solo
mode there is no one else to escalate to (§6.7).
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any, Literal

from pydantic import BaseModel

from sf.accounts import UserStore
from sf.db import Pool
from sf.jobs.queue import Job
from sf.orchestrator.inbox import Inbox, InboxItem

log = logging.getLogger(__name__)

Kind = Literal["waiting", "digest"]
ESCALATE_AFTER = timedelta(hours=72)  # policy.yaml's default `escalate_after`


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
                " AND read_at IS NULL AND kind = 'waiting'"
                " AND split_part(split_part(url, '#', 1), '?', 1) = %s",
                (username, path),
            )
            return cur.rowcount

    async def mark_gone(self, username: str, waiting: list[str]) -> int:
        """Mark read the item notifications whose item is no longer in the inbox
        (`waiting`: the keys of the items that are)."""
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "UPDATE notifications SET read_at = now() WHERE username = %s"
                " AND read_at IS NULL AND kind = 'waiting' AND NOT (key = ANY(%s))",
                (username, waiting),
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


class Notifier:
    def __init__(
        self,
        inbox: Inbox,
        users: UserStore,
        store: NotificationStore,
        *,
        escalate_after: timedelta = ESCALATE_AFTER,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.inbox, self.users, self.store = inbox, users, store
        self.escalate_after = escalate_after
        self._clock = clock or (lambda: datetime.now().astimezone())

    async def scan(self, job: Job | None = None) -> dict[str, Any]:
        """`notify.scan`: tell each person about the items new in their inbox."""
        sent = 0
        for user in await self.users.list():
            if user.disabled:
                continue
            keys = []
            for item in await self.inbox.for_user(user):
                if item.kind == "draft":  # their own unstarted drafts: nothing new
                    continue
                keys.append(f"item:{item.key}")
                sent += await self.store.add(
                    user.username, keys[-1], kind="waiting",
                    title=f"{item.ref} {item.what}", body=item.detail[:2000], url=item.url,
                )  # fmt: skip
            await self.store.mark_gone(user.username, keys)
        if sent:
            log.info("notified %d new inbox item(s)", sent)
        return {"notified": sent}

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
        return {"day": day, "digests": sent}
