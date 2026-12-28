"""Workers: claim jobs, run their handler, keep the lease alive, record the outcome."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import socket
import traceback
from collections.abc import Awaitable, Callable, Mapping
from datetime import timedelta
from typing import Any

from sf.jobs.queue import DEFAULT_LEASE, Job, JobQueue, JobStatus, LeaseLost

log = logging.getLogger(__name__)

Handler = Callable[[Job], Awaitable[dict[str, Any] | None]]
DeadHandler = Callable[[Job, str], Awaitable[None]]  # a job out of attempts, and its error


class PermanentError(Exception):
    """Raised by a handler when retrying can't help: the job goes straight to `dead`."""


def worker_name(suffix: str | int = 0) -> str:
    return f"{socket.gethostname()}:{os.getpid()}:{suffix}"


class Worker:
    def __init__(
        self,
        queue: JobQueue,
        handlers: dict[str, Handler],
        *,
        name: str | None = None,
        lease: timedelta = DEFAULT_LEASE,
        idle_sleep_s: float = 1.0,
        on_dead: Mapping[str, DeadHandler] | None = None,
    ) -> None:
        self.queue = queue
        self.handlers = handlers
        self.on_dead = on_dead or {}
        self.name = name or worker_name()
        self.lease = lease
        self.idle_sleep_s = idle_sleep_s

    async def run_one(self) -> Job | None:
        """Claim and run one job. Returns the job, or None if nothing was ready."""
        job = await self.queue.claim(self.name, kinds=list(self.handlers), lease=self.lease)
        if job is None:
            return None
        log.info("job %s %s: attempt %d/%d", job.id, job.kind, job.attempts, job.max_attempts)
        beat = asyncio.create_task(self._heartbeat(job))
        try:
            result = await self.handlers[job.kind](job)
        except PermanentError as exc:
            await self._record_failure(job, f"{exc}", retry=False)
        except LeaseLost:
            log.warning("job %s: lease lost, dropping the result", job.id)
        except Exception:
            await self._record_failure(job, traceback.format_exc(), retry=True)
        else:
            try:
                await self.queue.complete(job, self.name, result)
                log.info("job %s %s: done", job.id, job.kind)
            except LeaseLost:
                log.warning("job %s: lease lost before completion", job.id)
        finally:
            beat.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await beat
        return job

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                job = await self.run_one()
            except Exception:
                log.exception("worker %s: queue error", self.name)
                job = None
            if job is None:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), timeout=self.idle_sleep_s)

    async def _record_failure(self, job: Job, error: str, *, retry: bool) -> None:
        try:
            status = await self.queue.fail(job, self.name, error, retry=retry)
            log.warning("job %s %s failed (%s): %s", job.id, job.kind, status, error.strip()[-300:])
        except LeaseLost:
            log.warning("job %s: lease lost before recording the failure", job.id)
            return
        if status == JobStatus.DEAD and (hook := self.on_dead.get(job.kind)):
            # The work it was for mustn't look busy forever: its owner hears it gave up.
            try:
                await hook(job, error)
            except Exception:
                log.exception("job %s: the gave-up hook failed", job.id)

    async def _heartbeat(self, job: Job) -> None:
        interval = self.lease.total_seconds() / 3
        while True:
            await asyncio.sleep(interval)
            try:
                await self.queue.heartbeat(job, self.name, self.lease)
            except LeaseLost:
                log.warning("job %s: heartbeat found the lease lost", job.id)
                return


async def run_workers(
    queue: JobQueue,
    handlers: dict[str, Handler],
    size: Callable[[], int],
    stop: asyncio.Event,
    *,
    check_s: float = 5.0,
    idle_sleep_s: float = 1.0,
    on_dead: Mapping[str, DeadHandler] | None = None,
) -> None:
    """As many workers as `size()` says (the factory settings in force), checked every
    `check_s`. A worker that is no longer wanted finishes its job, then stops."""
    running: list[tuple[asyncio.Task[None], asyncio.Event]] = []
    started = 0
    while not stop.is_set():
        running = [(t, e) for t, e in running if not t.done()]
        active = [(t, e) for t, e in running if not e.is_set()]
        want = max(1, size())
        if len(active) != want and started:
            log.info("workers: %d → %d", len(active), want)
        while len(active) < want:
            leave = asyncio.Event()
            worker = Worker(queue, handlers, name=worker_name(started), idle_sleep_s=idle_sleep_s,
                            on_dead=on_dead)  # fmt: skip
            task = asyncio.create_task(worker.run(leave), name=f"w{started}")
            started += 1
            active.append((task, leave))
            running.append((task, leave))
        for _, leave in active[want:]:
            leave.set()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=check_s)
    for _, leave in running:
        leave.set()
    await asyncio.gather(*(t for t, _ in running), return_exceptions=True)
