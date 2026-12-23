"""Live updates (ARCHITECTURE.md §8.7): what changed in the database, as it happens.

Triggers on the tables the UI shows send `NOTIFY sf_changes, '<table>'` (migration 0011).
One connection per process listens and hands each change to every subscriber: the SSE
streams of open browser pages, and the server's notifier. Subscribers that fall behind
lose changes, never block the others: a change only means "look again".
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator

import psycopg

log = logging.getLogger(__name__)

CHANNEL = "sf_changes"
_CLOSED = ""  # the sentinel a subscriber gets when the hub closes


class Changes:
    def __init__(self, *, backlog: int = 100) -> None:
        self.backlog = backlog
        self._subscribers: set[asyncio.Queue[str]] = set()
        self.closed = False

    def publish(self, table: str) -> None:
        for queue in list(self._subscribers):
            with contextlib.suppress(asyncio.QueueFull):
                queue.put_nowait(table)

    def close(self) -> None:
        self.closed = True
        for queue in list(self._subscribers):
            with contextlib.suppress(asyncio.QueueFull):
                queue.put_nowait(_CLOSED)

    @contextlib.asynccontextmanager
    async def subscribe(self) -> AsyncIterator[asyncio.Queue[str]]:
        """A queue of table names; it yields `""` once when the hub closes."""
        queue: asyncio.Queue[str] = asyncio.Queue(self.backlog)
        if self.closed:
            queue.put_nowait(_CLOSED)
        self._subscribers.add(queue)
        try:
            yield queue
        finally:
            self._subscribers.discard(queue)

    @property
    def subscribers(self) -> int:
        return len(self._subscribers)


async def listen(conninfo: str, hub: Changes, stop: asyncio.Event, *, retry_s: float = 5) -> None:
    """LISTEN on its own connection (a pooled one would be returned mid-LISTEN) until
    `stop`; reconnects after a lost connection, and then reports one change so pages
    catch up on what they missed meanwhile."""
    first = True
    while not stop.is_set():
        try:
            async with await psycopg.AsyncConnection.connect(conninfo, autocommit=True) as conn:
                await conn.execute(f"LISTEN {CHANNEL}")
                if not first:
                    hub.publish("*")
                first = False
                notifies = conn.notifies()
                waiter = asyncio.ensure_future(stop.wait())
                try:
                    while not stop.is_set():
                        nxt = asyncio.ensure_future(anext(notifies))
                        first_done = asyncio.FIRST_COMPLETED
                        done, _ = await asyncio.wait({nxt, waiter}, return_when=first_done)
                        if nxt not in done:
                            nxt.cancel()
                            with contextlib.suppress(asyncio.CancelledError, StopAsyncIteration):
                                await nxt
                            break
                        hub.publish(nxt.result().payload)
                finally:
                    waiter.cancel()
        except (psycopg.Error, OSError, StopAsyncIteration) as exc:
            log.warning("live updates: lost the database (%s); retrying in %ss", exc, retry_s)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=retry_s)
    hub.close()
