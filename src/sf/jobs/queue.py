"""Postgres job queue (ARCHITECTURE.md §8.2).

- `enqueue` is idempotent per `key`: the same key never creates a second job.
- `claim` takes the best ready job with `FOR UPDATE SKIP LOCKED`, so any number of
  workers can claim concurrently without blocking each other or double-claiming.
- A claimed job holds a **lease** (`locked_until`). Workers extend it with
  `heartbeat`; if a worker dies, the lease runs out and another worker reclaims
  the job (counted as an attempt).
- `fail` retries with exponential backoff until `max_attempts`, then the job is `dead`.
"""

from __future__ import annotations

import random
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any

from psycopg.types.json import Jsonb
from pydantic import BaseModel

from sf.db import Pool

DEFAULT_LEASE = timedelta(minutes=5)
BACKOFF_BASE = timedelta(seconds=10)
BACKOFF_MAX = timedelta(hours=1)


class JobStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    DONE = "done"
    DEAD = "dead"


class Job(BaseModel):
    id: int
    kind: str
    key: str | None
    payload: dict[str, Any]
    status: JobStatus
    priority: int
    attempts: int
    max_attempts: int
    run_after: datetime
    locked_by: str | None
    locked_until: datetime | None
    last_error: str | None
    result: dict[str, Any] | None
    created_at: datetime
    finished_at: datetime | None
    started_at: datetime | None = None  # this attempt's claim


class LeaseLost(RuntimeError):
    """The job's lease expired and it was reclaimed (or finished) by someone else."""


def backoff(attempts: int, *, jitter: float = 0.2) -> timedelta:
    """10s, 20s, 40s, … capped at an hour, ±20% so retries don't line up."""
    delay = min(BACKOFF_BASE * 2 ** max(attempts - 1, 0), BACKOFF_MAX)
    return delay * (1 + random.uniform(-jitter, jitter))


_RECLAIMABLE = (
    "(status = 'queued' AND run_after <= now()) OR (status = 'running' AND locked_until < now())"
)


class JobQueue:
    def __init__(self, pool: Pool) -> None:
        self.pool = pool

    async def enqueue(
        self,
        kind: str,
        payload: dict[str, Any] | None = None,
        *,
        key: str | None = None,
        priority: int = 0,
        delay: timedelta | None = None,
        max_attempts: int = 5,
    ) -> int | None:
        """Add a job and return its id, or None if a job with this key already exists."""
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "INSERT INTO jobs (kind, key, payload, priority, max_attempts, run_after)"
                " VALUES (%s, %s, %s, %s, %s, now() + %s)"
                " ON CONFLICT (key) WHERE key IS NOT NULL DO NOTHING RETURNING id",
                (kind, key, Jsonb(payload or {}), priority, max_attempts, delay or timedelta()),
            )
            row = await cur.fetchone()
        return row["id"] if row else None

    async def claim(
        self, worker: str, *, kinds: list[str] | None = None, lease: timedelta = DEFAULT_LEASE
    ) -> Job | None:
        async with self.pool.connection() as conn, conn.transaction():
            # Jobs whose worker died on their last attempt can't be reclaimed: bury them.
            await conn.execute(
                "UPDATE jobs SET status = 'dead', finished_at = now(), updated_at = now(),"
                " last_error = coalesce(last_error || E'\\n', '') || 'lease expired',"
                " locked_by = NULL, locked_until = NULL"
                " WHERE status = 'running' AND locked_until < now() AND attempts >= max_attempts"
            )
            cur = await conn.execute(
                "UPDATE jobs SET status = 'running', attempts = attempts + 1,"
                " locked_by = %(worker)s, locked_until = now() + %(lease)s, updated_at = now(),"
                " started_at = now()"
                " WHERE id = ("
                f"   SELECT id FROM jobs WHERE ({_RECLAIMABLE})"
                "    AND (%(kinds)s::text[] IS NULL OR kind = ANY(%(kinds)s::text[]))"
                # A repo SF is off for: its jobs wait until it is on again.
                "    AND coalesce(payload->>'repo', '') <> ALL(SELECT repo FROM disabled_repos)"
                "   ORDER BY priority DESC, run_after, id"
                "   FOR UPDATE SKIP LOCKED LIMIT 1"
                " ) RETURNING *",
                {"worker": worker, "lease": lease, "kinds": kinds},
            )
            row = await cur.fetchone()
        return Job.model_validate(row) if row else None

    async def heartbeat(self, job: Job, worker: str, lease: timedelta = DEFAULT_LEASE) -> None:
        await self._update_owned(job, worker, "locked_until = now() + %(lease)s", {"lease": lease})

    async def complete(self, job: Job, worker: str, result: dict[str, Any] | None = None) -> None:
        await self._update_owned(
            job,
            worker,
            "status = 'done', result = %(result)s, finished_at = now(),"
            " locked_by = NULL, locked_until = NULL",
            {"result": Jsonb(result) if result is not None else None},
        )

    async def fail(self, job: Job, worker: str, error: str, *, retry: bool = True) -> JobStatus:
        """Record a failure: back to `queued` after a backoff, or `dead` when out of attempts."""
        final = not retry or job.attempts >= job.max_attempts
        status = JobStatus.DEAD if final else JobStatus.QUEUED
        await self._update_owned(
            job,
            worker,
            "status = %(status)s, last_error = %(error)s, run_after = now() + %(delay)s,"
            " finished_at = CASE WHEN %(final)s THEN now() END,"
            " locked_by = NULL, locked_until = NULL",
            {
                "status": status.value,
                "error": error[-4000:],
                "delay": timedelta() if final else backoff(job.attempts),
                "final": final,
            },
        )
        return status

    async def counts(self) -> dict[str, int]:
        async with self.pool.connection() as conn:
            cur = await conn.execute("SELECT status, count(*) AS n FROM jobs GROUP BY status")
            rows = await cur.fetchall()
        return {row["status"]: row["n"] for row in rows}

    async def by_key(self, key: str) -> Job | None:
        async with self.pool.connection() as conn:
            cur = await conn.execute("SELECT * FROM jobs WHERE key = %s", (key,))
            row = await cur.fetchone()
        return Job.model_validate(row) if row else None

    async def get(self, job_id: int) -> Job | None:
        async with self.pool.connection() as conn:
            cur = await conn.execute("SELECT * FROM jobs WHERE id = %s", (job_id,))
            row = await cur.fetchone()
        return Job.model_validate(row) if row else None

    async def list(self, *, limit: int = 50) -> list[Job]:
        async with self.pool.connection() as conn:
            cur = await conn.execute("SELECT * FROM jobs ORDER BY id DESC LIMIT %s", (limit,))
            rows = await cur.fetchall()
        return [Job.model_validate(row) for row in rows]

    async def latest(self, kind: str, repo: str) -> Job | None:
        """The newest job of `kind` for `repo`."""
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT * FROM jobs WHERE kind = %s AND payload->>'repo' = %s"
                " ORDER BY id DESC LIMIT 1",
                (kind, repo),
            )
            row = await cur.fetchone()
        return Job.model_validate(row) if row else None

    async def _update_owned(
        self, job: Job, worker: str, assignments: str, params: dict[str, Any]
    ) -> None:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                f"UPDATE jobs SET {assignments}, updated_at = now()"  # type: ignore[arg-type]
                " WHERE id = %(id)s AND status = 'running' AND locked_by = %(worker)s"
                " AND attempts = %(attempts)s",
                {**params, "id": job.id, "worker": worker, "attempts": job.attempts},
            )
            if cur.rowcount != 1:
                raise LeaseLost(f"job {job.id} is no longer held by {worker}")
