"""Workers: claim jobs, run their handler, keep the lease alive, record the outcome."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import socket
import traceback
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any

from sf.jobs.queue import DEFAULT_LEASE, Job, JobQueue, LeaseLost

log = logging.getLogger(__name__)

Handler = Callable[[Job], Awaitable[dict[str, Any] | None]]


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
    ) -> None:
        self.queue = queue
        self.handlers = handlers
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

    async def _heartbeat(self, job: Job) -> None:
        interval = self.lease.total_seconds() / 3
        while True:
            await asyncio.sleep(interval)
            try:
                await self.queue.heartbeat(job, self.name, self.lease)
            except LeaseLost:
                log.warning("job %s: heartbeat found the lease lost", job.id)
                return
