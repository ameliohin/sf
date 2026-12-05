"""Postgres-backed event log and poll state (the file-based versions live in sf.events)."""

from __future__ import annotations

from collections.abc import Iterable

from psycopg.types.json import Jsonb

from sf.db import Pool
from sf.events.models import Event
from sf.events.poller import PollState


class PgEventLog:
    def __init__(self, pool: Pool) -> None:
        self.pool = pool

    async def append(self, events: Iterable[Event]) -> list[Event]:
        new: list[Event] = []
        async with self.pool.connection() as conn, conn.transaction():
            for event in events:
                cur = await conn.execute(
                    "INSERT INTO events"
                    " (id, kind, source, repo, number, actor, occurred_at, payload)"
                    " VALUES (%s, %s, %s, %s, %s, %s, %s, %s)"
                    " ON CONFLICT (id) DO NOTHING RETURNING seq",
                    (
                        event.id,
                        event.kind.value,
                        event.source,
                        event.repo,
                        event.number,
                        event.actor,
                        event.occurred_at,
                        Jsonb(event.payload),
                    ),
                )
                if await cur.fetchone():
                    new.append(event)
        return new

    async def recent(self, limit: int = 50) -> list[Event]:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT id, kind, source, repo, number, actor, occurred_at, payload"
                " FROM events ORDER BY seq DESC LIMIT %s",
                (limit,),
            )
            rows = await cur.fetchall()
        return [Event.model_validate(row) for row in reversed(rows)]


class PgPollStateStore:
    def __init__(self, pool: Pool) -> None:
        self.pool = pool

    async def load(self, repo: str, branch: str = "main") -> PollState:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT state FROM poll_state WHERE repo = %s AND branch = %s", (repo, branch)
            )
            row = await cur.fetchone()
        if row is None:
            return PollState(repo=repo, branch=branch)
        return PollState.model_validate(row["state"])

    async def save(self, state: PollState) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                "INSERT INTO poll_state (repo, branch, state) VALUES (%s, %s, %s)"
                " ON CONFLICT (repo, branch)"
                " DO UPDATE SET state = EXCLUDED.state, updated_at = now()",
                (state.repo, state.branch, Jsonb(state.model_dump(mode="json"))),
            )
