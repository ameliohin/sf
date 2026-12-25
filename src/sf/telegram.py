"""Telegram, a notification channel besides the inbox (roadmap 5.4, ARCHITECTURE §8.7).

The factory has one bot. An admin creates it with @BotFather and saves its token to
`~/.config/sf/telegram-token` (chmod 600; `SF_TELEGRAM_TOKEN_PATH` moves it). Each person
links their own chat from the account page: SF makes a one-time code, valid 30 minutes,
and the person sends it to the bot (the page's link opens the bot with `/start <code>`).
`/stop` in the chat, or Disconnect on the account page, unlinks it.

SF reads the bot's messages by long polling, like it reads GitHub: no public address is
needed. Every notification made after a chat was linked is sent there: items new in the
inbox, reminders, escalations and the daily digest. A failed send is retried at the next
pass for a day, and the last failure shows on the account page.
"""

from __future__ import annotations

import asyncio
import contextlib
import html
import logging
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

from sf.db import Pool

log = logging.getLogger(__name__)

API = "https://api.telegram.org"
CODE_TTL = timedelta(minutes=30)
RETRY_FOR = timedelta(days=1)
_CODE = re.compile(r"^(?:/start\s+)?([A-Za-z0-9_-]{12,64})$")


class TelegramError(RuntimeError):
    pass


def read_token(path: Path) -> str | None:
    try:
        token = path.expanduser().read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return token or None


class Bot:
    """The few Bot API calls SF makes. The token is in the URL path, so it never goes to
    the log: errors are reported by method and description only."""

    def __init__(self, token: str, *, client: httpx.AsyncClient | None = None) -> None:
        self._base = f"{API}/bot{token}"
        self._client = client or httpx.AsyncClient(timeout=httpx.Timeout(40.0))

    async def call(self, method: str, **params: Any) -> Any:
        try:
            response = await self._client.post(f"{self._base}/{method}", json=params)
        except httpx.HTTPError as exc:
            raise TelegramError(f"{method}: {type(exc).__name__}") from None
        try:
            body = response.json()
        except ValueError:
            raise TelegramError(f"{method}: HTTP {response.status_code}") from None
        if not body.get("ok"):
            raise TelegramError(f"{method}: {body.get('description') or response.status_code}")
        return body.get("result")

    async def name(self) -> str:
        me = await self.call("getMe")
        return str(me.get("username") or "")

    async def updates(self, offset: int, *, timeout: int = 25) -> list[dict[str, Any]]:
        result = await self.call("getUpdates", offset=offset, timeout=timeout,
                                 allowed_updates=["message"])  # fmt: skip
        return list(result or [])

    async def send(self, chat_id: int, text: str) -> None:
        await self.call("sendMessage", chat_id=chat_id, text=text[:4096], parse_mode="HTML",
                        link_preview_options={"is_disabled": True})  # fmt: skip

    async def close(self) -> None:
        await self._client.aclose()


@dataclass(frozen=True)
class Link:
    username: str
    chat_id: int | None
    code: str | None
    code_until: datetime | None
    chat_name: str
    linked_at: datetime | None
    error: str | None

    @property
    def linked(self) -> bool:
        return self.chat_id is not None


class TelegramStore:
    def __init__(self, pool: Pool) -> None:
        self.pool = pool

    async def bot_name(self) -> str:
        """The bot's @name once `sf serve` has reached it; "": Telegram isn't set up."""
        async with self.pool.connection() as conn:
            cur = await conn.execute("SELECT bot_name FROM telegram_state WHERE id = 1")
            row = await cur.fetchone()
        return row["bot_name"] if row else ""

    async def set_bot(self, name: str) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                "INSERT INTO telegram_state (id, bot_name) VALUES (1, %s)"
                " ON CONFLICT (id) DO UPDATE SET bot_name = excluded.bot_name"
                " WHERE telegram_state.bot_name IS DISTINCT FROM excluded.bot_name",
                (name,),
            )

    async def offset(self) -> int:
        async with self.pool.connection() as conn:
            cur = await conn.execute("SELECT offset_id FROM telegram_state WHERE id = 1")
            row = await cur.fetchone()
        return int(row["offset_id"]) if row else 0

    async def set_offset(self, offset: int) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                "INSERT INTO telegram_state (id, offset_id) VALUES (1, %s)"
                " ON CONFLICT (id) DO UPDATE SET offset_id = excluded.offset_id",
                (offset,),
            )

    async def get(self, username: str) -> Link | None:
        async with self.pool.connection() as conn:
            cur = await conn.execute("SELECT * FROM telegram_links WHERE username = %s",
                                     (username,))  # fmt: skip
            row = await cur.fetchone()
        return Link(**row) if row else None

    async def new_code(self, username: str) -> str:
        """A one-time code for the bot. A chat already linked stays linked until the code
        is used: then the new chat replaces it."""
        code = secrets.token_urlsafe(18)
        async with self.pool.connection() as conn:
            await conn.execute(
                "INSERT INTO telegram_links (username, code, code_until) VALUES (%s, %s, %s)"
                " ON CONFLICT (username) DO UPDATE SET code = excluded.code,"
                " code_until = excluded.code_until",
                (username, code, datetime.now().astimezone() + CODE_TTL),
            )
        return code

    async def use_code(self, code: str, chat_id: int, chat_name: str) -> str | None:
        """Link the chat to whoever made the code; their username, or None."""
        async with self.pool.connection() as conn, conn.transaction():
            # One chat, one person: a chat linked to someone else moves.
            cur = await conn.execute(
                "UPDATE telegram_links SET chat_id = %s, chat_name = %s, linked_at = now(),"
                " code = NULL, code_until = NULL, error = NULL"
                " WHERE code = %s AND code_until > now() RETURNING username",
                (chat_id, chat_name[:200], code),
            )
            row = await cur.fetchone()
            if row is None:
                return None
            await conn.execute(
                "UPDATE telegram_links SET chat_id = NULL, linked_at = NULL"
                " WHERE chat_id = %s AND username <> %s",
                (chat_id, row["username"]),
            )
        return str(row["username"])

    async def unlink(self, *, username: str | None = None, chat_id: int | None = None) -> int:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "DELETE FROM telegram_links WHERE username = %s OR chat_id = %s",
                (username, chat_id),
            )
            return cur.rowcount

    async def unsent(self, *, now: datetime | None = None) -> list[dict[str, Any]]:
        """Notifications to send: made after their person linked a chat, not yet sent,
        and less than a day old."""
        since = (now or datetime.now().astimezone()) - RETRY_FOR
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT n.id, n.username, n.kind, n.title, n.body, n.url, l.chat_id"
                " FROM notifications n JOIN telegram_links l ON l.username = n.username"
                " JOIN users u ON u.username = n.username"
                " WHERE n.sent_at IS NULL AND n.read_at IS NULL AND l.chat_id IS NOT NULL"
                " AND n.created_at >= l.linked_at AND n.created_at >= %s AND NOT u.disabled"
                " ORDER BY n.created_at, n.id LIMIT 200",
                (since,),
            )
            return list(await cur.fetchall())

    async def sent(self, id: int, error: str | None = None) -> None:
        async with self.pool.connection() as conn:
            if error is None:
                await conn.execute(
                    "UPDATE notifications SET sent_at = now(), send_error = NULL WHERE id = %s",
                    (id,),
                )
            else:
                await conn.execute(
                    "UPDATE notifications SET send_error = %s WHERE id = %s", (error[:500], id)
                )

    async def set_error(self, username: str, error: str | None) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE telegram_links SET error = %s WHERE username = %s"
                " AND error IS DISTINCT FROM %s",
                (error, username, error),
            )


_LINK = re.compile(r"\[([^\]]+)\]\(([^)\s]+)\)")
_BOLD = re.compile(r"\*\*(.+?)\*\*")
_CODE_SPAN = re.compile(r"`([^`]+)`")


def to_html(markdown: str, base_url: str | None) -> str:
    """The little Markdown notifications use, as Telegram HTML: links, bold, code."""
    text = html.escape(markdown, quote=False)

    def link(m: re.Match[str]) -> str:
        url = html.unescape(m[2])
        if base_url and url.startswith("/"):
            return f'<a href="{html.escape(base_url + url)}">{m[1]}</a>'
        if url.startswith("https://"):
            return f'<a href="{html.escape(url)}">{m[1]}</a>'
        return m[1]

    text = _LINK.sub(link, text)
    text = _BOLD.sub(r"<b>\1</b>", text)
    return _CODE_SPAN.sub(r"<code>\1</code>", text)


ICONS = {"waiting": "📥", "reminder": "⏰", "escalation": "⚠️", "done": "✅", "digest": "🗞"}


def message(note: dict[str, Any], base_url: str | None, local_url: str | None = None) -> str:
    """A notification as a Telegram message: title, body, and where to act. Links only
    with a public address (`SF_WEB_PUBLIC_URL`); otherwise the local address as text."""
    body = note["body"] or ""
    if len(body) > 1500:
        body = body[:1500] + "…"
    parts = [f"{ICONS.get(note['kind'], '')} <b>{html.escape(note['title'])}</b>".strip()]
    if body.strip():
        parts.append(to_html(body, base_url))
    if base_url:
        url = html.escape(base_url + note["url"])
        parts.append(f'<a href="{url}">Open in the factory</a>')
    else:
        where = (local_url.rstrip("/") if local_url else "") + note["url"]
        parts.append(f"In the factory: {html.escape(where)}")
    return "\n\n".join(parts)


class Telegram:
    """The bot's two jobs: link chats from their messages, send notifications."""

    def __init__(
        self,
        bot: Bot,
        store: TelegramStore,
        *,
        base_url: str | None,
        local_url: str | None = None,
    ) -> None:
        self.bot, self.store = bot, store
        self.base_url = base_url.rstrip("/") if base_url else None
        self.local_url = local_url
        self._sending = asyncio.Lock()

    async def deliver(self) -> int:
        """Send every unsent notification of the people with a linked chat."""
        async with self._sending:  # a scan and the digest at once: each message once
            sent = 0
            failed: dict[str, str] = {}
            for note in await self.store.unsent():
                if note["username"] in failed:
                    continue  # one failure per person per pass: their chat may be gone
                try:
                    await self.bot.send(
                        note["chat_id"], message(note, self.base_url, self.local_url)
                    )
                except TelegramError as exc:
                    failed[note["username"]] = str(exc)
                    await self.store.sent(note["id"], error=str(exc))
                    log.warning("Telegram: couldn't send to %s: %s", note["username"], exc)
                    continue
                await self.store.sent(note["id"])
                await self.store.set_error(note["username"], None)
                sent += 1
            for username, error in failed.items():
                await self.store.set_error(username, error)
            if sent:
                log.info("Telegram: sent %d notification(s)", sent)
            return sent

    async def test(self, username: str) -> bool:
        link = await self.store.get(username)
        if link is None or link.chat_id is None:
            return False
        try:
            await self.bot.send(link.chat_id, "✅ Software Factory can reach you here.")
        except TelegramError as exc:
            await self.store.set_error(username, str(exc))
            return False
        await self.store.set_error(username, None)
        return True

    async def handle(self, update: dict[str, Any]) -> None:
        msg = update.get("message") or {}
        chat = msg.get("chat") or {}
        text = str(msg.get("text") or "").strip()
        chat_id = chat.get("id")
        if not isinstance(chat_id, int) or chat.get("type") != "private" or not text:
            return
        name = str(chat.get("username") or chat.get("first_name") or "")
        if text == "/stop":
            if await self.store.unlink(chat_id=chat_id):
                await self._reply(chat_id, "Disconnected. Software Factory won't write here.")
            return
        if m := _CODE.match(text):
            username = await self.store.use_code(m[1], chat_id, name)
            if username:
                log.info("Telegram: %s linked a chat", username)
                await self._reply(
                    chat_id,
                    f"Connected: you get <b>{html.escape(username)}</b>"
                    "'s factory notifications here. /stop to disconnect.",
                )
                return
            await self._reply(
                chat_id,
                "That code isn't valid (they last 30 minutes). Make a "
                "new one on your account page in the factory.",
            )
            return
        log.info(
            "Telegram: a message without a code (%s)", "/start" if text == "/start" else "text"
        )
        await self._reply(
            chat_id,
            "I need your code to know who you are. On your account page in the factory, "
            "press Connect Telegram, then send me the message it shows "
            "(<code>/start</code> and the code), or paste just the code.",
        )

    async def _reply(self, chat_id: int, text: str) -> None:
        with contextlib.suppress(TelegramError):
            await self.bot.send(chat_id, text)

    async def run(self, stop: asyncio.Event) -> None:
        """Read the bot's messages until `stop` is set; back off while Telegram fails."""
        delay = 5.0
        while not stop.is_set():
            try:
                await self.store.set_bot(await self.bot.name())
                offset = await self.store.offset()
                while not stop.is_set():
                    poll = asyncio.create_task(self.bot.updates(offset))
                    stopping = asyncio.create_task(stop.wait())
                    done, _ = await asyncio.wait({poll, stopping},
                                                 return_when=asyncio.FIRST_COMPLETED)  # fmt: skip
                    stopping.cancel()
                    if poll not in done:
                        poll.cancel()
                        return
                    for update in poll.result():
                        offset = max(offset, int(update.get("update_id", 0)) + 1)
                        try:
                            await self.handle(update)
                        except Exception:
                            log.exception("Telegram: couldn't handle a message")
                        await self.store.set_offset(offset)
                    delay = 5.0
            except TelegramError as exc:
                log.warning("Telegram: %s; trying again in %.0f s", exc, delay)
            except Exception:
                log.exception("Telegram: the bot loop failed; trying again in %.0f s", delay)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=delay)
            delay = min(delay * 2, 300.0)
