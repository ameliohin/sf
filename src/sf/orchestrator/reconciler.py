"""Reconciler v0 (ARCHITECTURE.md §8.4).

Features only move when a job runs. If an event was missed (the server was down,
a job died, someone edited labels by hand), nothing would ever move them again.
Every few minutes, and at startup, the reconciler queues a `feature.advance` for
each active feature; `advance` is idempotent, so on a healthy feature this only
re-syncs the labels and status block (and recomputes approvals).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time

from sf.jobs.queue import JobQueue
from sf.orchestrator.feature import FeatureStore

log = logging.getLogger(__name__)

RECONCILE_EVERY_S = 600


def tick(now: float | None = None, every_s: int = RECONCILE_EVERY_S) -> str:
    """The current reconcile window: one advance per feature per window."""
    return str(int((time.time() if now is None else now) // every_s))


async def reconcile_once(store: FeatureStore, queue: JobQueue, repo: str, *, window: str) -> int:
    queued = 0
    for feature in await store.active(repo):
        job_id = await queue.enqueue(
            "feature.advance",
            {"repo": repo, "number": feature.number, "tick": window},
            key=f"feature.advance:{repo}#{feature.number}:{window}",
            priority=-1,  # behind work triggered by events
            max_attempts=2,
        )
        queued += job_id is not None
    return queued


async def run_reconciler(
    store: FeatureStore,
    queue: JobQueue,
    repo: str,
    *,
    stop: asyncio.Event,
    every_s: int = RECONCILE_EVERY_S,
) -> None:
    started = f"start-{int(time.time())}"  # a startup pass even inside a seen window
    window = started
    while not stop.is_set():
        try:
            queued = await reconcile_once(store, queue, repo, window=window)
            if queued:
                log.info("reconciler: %d feature(s) to re-check", queued)
        except Exception:
            log.exception("reconciler pass failed")
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=every_s)
        window = tick(every_s=every_s)
