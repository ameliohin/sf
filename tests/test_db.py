from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from sf.db import Pool, bundled_migrations, migrate
from sf.db.stores import PgEventLog, PgPollStateStore
from sf.events.models import Event, EventKind
from sf.events.poller import IssueSnapshot, PollState
from sf.jobs.queue import Job, JobQueue, JobStatus, LeaseLost, backoff
from sf.jobs.worker import PermanentError, Worker
from sf.orchestrator.router import route
from sf.server import dispatch

T = datetime(2026, 12, 5, 10, 0, tzinfo=UTC)


def comment(body: str, *, actor: str = "ameliohin", assoc: str = "OWNER", cid: int = 1) -> Event:
    return Event(
        id=f"o/r:comment_created:{cid}",
        kind=EventKind.COMMENT_CREATED,
        source="poll",
        repo="o/r",
        number=4,
        actor=actor,
        occurred_at=T,
        payload={"body": body, "author_association": assoc, "comment_id": cid},
    )


# ---- migrations, event log, poll state -------------------------------------------


async def test_migrations_are_idempotent(pool: Pool) -> None:
    assert bundled_migrations()[0][1] == "0001_init.sql"
    assert await migrate(pool) == []  # the fixture already applied them


async def test_event_log_dedupes_by_id(pool: Pool) -> None:
    log = PgEventLog(pool)
    first, second = comment("a", cid=1), comment("b", cid=2)
    assert await log.append([first, second]) == [first, second]
    assert await log.append([second, first]) == []
    recent = await log.recent()
    assert [e.id for e in recent] == [first.id, second.id]
    assert recent[0].payload["body"] == "a" and recent[0].occurred_at == T


async def test_poll_state_round_trip(pool: Pool) -> None:
    store = PgPollStateStore(pool)
    assert (await store.load("o/r")).baseline_at is None
    state = PollState(repo="o/r", baseline_at=T, etags={"issues": 'W/"x"'})
    state.issues[3] = IssueSnapshot(is_pr=True, state="open", labels=["sf:task"], updated_at=T)
    await store.save(state)
    state.branch_sha = "abc"
    await store.save(state)
    assert await store.load("o/r") == state


# ---- queue -------------------------------------------------------------------------


async def test_enqueue_is_idempotent_per_key(pool: Pool) -> None:
    q = JobQueue(pool)
    job_id = await q.enqueue("ping", {"n": 1}, key="k1")
    assert job_id is not None
    assert await q.enqueue("ping", {"n": 2}, key="k1") is None
    assert await q.enqueue("ping") != await q.enqueue("ping")  # no key: always new


async def test_claim_order_delay_and_kinds(pool: Pool) -> None:
    q = JobQueue(pool)
    low = await q.enqueue("a")
    high = await q.enqueue("a", priority=5)
    await q.enqueue("a", priority=9, delay=timedelta(hours=1))
    other = await q.enqueue("b", priority=10)

    claimed = await q.claim("w", kinds=["a"])
    assert claimed and claimed.id == high and claimed.status == JobStatus.RUNNING
    assert claimed.attempts == 1 and claimed.locked_by == "w"
    nxt = await q.claim("w", kinds=["a"])
    assert nxt and nxt.id == low
    assert await q.claim("w", kinds=["a"]) is None  # the delayed one isn't due
    any_kind = await q.claim("w")
    assert any_kind and any_kind.id == other


async def test_concurrent_claims_never_double_claim(pool: Pool) -> None:
    q = JobQueue(pool)
    ids = [await q.enqueue("a", {"i": i}) or 0 for i in range(30)]

    async def drain(name: str) -> list[int]:
        got = []
        while job := await q.claim(name):
            got.append(job.id)
        return got

    results = await asyncio.gather(*(drain(f"w{i}") for i in range(8)))
    claimed = [i for r in results for i in r]
    assert sorted(claimed) == sorted(ids)  # each job exactly once
    assert sum(1 for r in results if r) > 1  # and the work was actually shared


async def test_fail_retries_with_backoff_then_dies(pool: Pool) -> None:
    q = JobQueue(pool)
    job_id = await q.enqueue("a", max_attempts=2)
    job = await q.claim("w")
    assert job
    assert await q.fail(job, "w", "boom 1") == JobStatus.QUEUED
    stored = await q.get(job_id or 0)
    assert stored and stored.last_error == "boom 1" and stored.locked_by is None
    assert stored.run_after > datetime.now(UTC) + timedelta(seconds=5)  # backed off
    assert await q.claim("w") is None

    await _make_due(pool, job_id)
    job = await q.claim("w")
    assert job and job.attempts == 2
    assert await q.fail(job, "w", "boom 2") == JobStatus.DEAD
    dead = await q.get(job.id)
    assert dead and dead.status == JobStatus.DEAD and dead.finished_at is not None


async def test_expired_lease_is_reclaimed_and_fences_the_old_worker(pool: Pool) -> None:
    q = JobQueue(pool)
    await q.enqueue("a", max_attempts=2)
    stale = await q.claim("w1", lease=timedelta(seconds=-1))  # already expired
    assert stale
    fresh = await q.claim("w2")
    assert fresh and fresh.id == stale.id and fresh.attempts == 2 and fresh.locked_by == "w2"
    with pytest.raises(LeaseLost):
        await q.complete(stale, "w1")
    await q.complete(fresh, "w2", {"ok": True})
    done = await q.get(fresh.id)
    assert done and done.status == JobStatus.DONE and done.result == {"ok": True}


async def test_expired_lease_on_last_attempt_is_buried(pool: Pool) -> None:
    q = JobQueue(pool)
    job_id = await q.enqueue("a", max_attempts=1)
    assert await q.claim("w1", lease=timedelta(seconds=-1))
    assert await q.claim("w2") is None
    job = await q.get(job_id or 0)
    assert job and job.status == JobStatus.DEAD and "lease expired" in (job.last_error or "")


def test_backoff_grows_and_is_capped() -> None:
    assert backoff(1, jitter=0) == timedelta(seconds=10)
    assert backoff(3, jitter=0) == timedelta(seconds=40)
    assert backoff(30, jitter=0) == timedelta(hours=1)


async def _make_due(pool: Pool, job_id: int | None) -> None:
    async with pool.connection() as conn:
        await conn.execute("UPDATE jobs SET run_after = now() WHERE id = %s", (job_id,))


# ---- worker ------------------------------------------------------------------------


async def test_worker_records_success_failure_and_permanent_errors(pool: Pool) -> None:
    q = JobQueue(pool)
    calls: list[str] = []

    async def handler(job: Job) -> dict[str, Any] | None:
        calls.append(job.payload["mode"])
        if job.payload["mode"] == "crash":
            raise ValueError("handler crashed")
        if job.payload["mode"] == "give_up":
            raise PermanentError("bad input")
        return {"echo": job.payload["mode"]}

    ok = await q.enqueue("t", {"mode": "ok"}, priority=3)
    crash = await q.enqueue("t", {"mode": "crash"}, priority=2)
    give_up = await q.enqueue("t", {"mode": "give_up"}, priority=1)
    dead: list[tuple[int, str]] = []

    async def gave_up(job: Job, error: str) -> None:
        dead.append((job.id, error))

    worker = Worker(q, {"t": handler}, name="w", on_dead={"t": gave_up})
    for _ in range(3):
        assert await worker.run_one()
    assert await worker.run_one() is None
    assert calls == ["ok", "crash", "give_up"]

    jobs = {j.id: j for j in await q.list()}
    assert jobs[ok or 0].status == JobStatus.DONE and jobs[ok or 0].result == {"echo": "ok"}
    assert jobs[crash or 0].status == JobStatus.QUEUED
    assert "ValueError: handler crashed" in (jobs[crash or 0].last_error or "")
    assert jobs[give_up or 0].status == JobStatus.DEAD
    assert dead == [(give_up, "bad input")]  # only the job that gave up, not the retried one


# ---- routing -----------------------------------------------------------------------


def test_github_comments_and_reviews_make_no_jobs() -> None:
    # GitHub is only for code (§2): people talk and decide in the factory.
    assert route(comment("/sf ping")) == []
    review = comment("").model_copy(update={"kind": EventKind.REVIEW_SUBMITTED})
    assert route(review) == []


def test_a_push_to_main_is_watched() -> None:
    push = Event(id="o/r:push:main:b", kind=EventKind.PUSH, source="poll", repo="o/r",
                 occurred_at=datetime.now(UTC), payload={"before": "a", "after": "b"})  # fmt: skip
    [spec] = route(push)
    assert spec.kind == "main.watch" and spec.key == "main.watch:o/r:push:main:b"
    assert spec.payload == {"repo": "o/r", "before": "a", "after": "b"}


async def test_dispatch_twice_makes_one_job(pool: Pool) -> None:
    q = JobQueue(pool)
    closed = Event(id="o/r#4:pr_closed:x", kind=EventKind.PR_CLOSED, source="poll", repo="o/r",
                   number=4, occurred_at=datetime.now(UTC), payload={})  # fmt: skip
    events = [closed, comment("hello", cid=2)]
    assert await dispatch(events, q) == 1
    assert await dispatch(events, q) == 0
    [job] = await q.list()
    assert job.kind == "pr.closed" and job.payload == {"repo": "o/r", "number": 4,
                                                        "merged": False}  # fmt: skip
