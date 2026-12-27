"""Reconciler v0 (ARCHITECTURE.md §8.4).

Features only move when a job runs. If an event was missed (the server was down,
a job died, someone edited labels by hand), nothing would ever move them again.
Every few minutes, and at startup, the reconciler queues a `feature.advance` for
each active feature; `advance` is idempotent, so on a healthy feature this changes
nothing (it re-runs the gate of a revision waiting for approval or a commit PR waiting
on CI). It also re-checks how `main` is protected (§6.6), looks for new inbox items to
notify people about, starts the drafts waiting for features now delivered (§5.9), and
once a day queues the daily digest (from `digest_hour` on) and
the daily backup (from `backup_hour` on).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Callable
from datetime import datetime

from sf.jobs.queue import JobQueue
from sf.orchestrator.feature import FeatureStore

log = logging.getLogger(__name__)

RECONCILE_EVERY_S = 600


def tick(now: float | None = None, every_s: int = RECONCILE_EVERY_S) -> str:
    """The current reconcile window: one advance per feature per window."""
    return str(int((time.time() if now is None else now) // every_s))


async def reconcile_once(
    store: FeatureStore,
    queue: JobQueue,
    repos: list[str],
    *,
    window: str,
    digest_hour: int | None = None,
    backup_hour: int | None = None,
    now: datetime | None = None,
) -> int:
    """One pass over every served repo; the digest and the backup are for the whole
    factory."""
    queued = 0
    for repo in repos:
        for feature in await store.active(repo):
            job_id = await queue.enqueue(
                "feature.advance",
                {"repo": repo, "number": feature.number, "tick": window},
                key=f"feature.advance:{repo}#{feature.number}:{window}",
                priority=-1,  # behind work triggered by events
                max_attempts=2,
            )
            queued += job_id is not None
        await queue.enqueue(
            "main.protection", {"repo": repo}, key=f"main.protection:{repo}:{window}",
            priority=-1, max_attempts=2,
        )  # fmt: skip
        await queue.enqueue(
            "feature.start_ready", {"repo": repo}, key=f"feature.start_ready:{repo}:{window}",
            priority=-1, max_attempts=2,
        )  # fmt: skip
    await queue.enqueue("notify.scan", {}, key=f"notify.scan:{window}", priority=-1)
    local = (now or datetime.now()).astimezone()
    day = local.date().isoformat()
    if digest_hour is not None and local.hour >= digest_hour:
        await queue.enqueue("digest.daily", {"day": day}, key=f"digest.daily:{day}",
                            priority=-1, max_attempts=2)  # fmt: skip
    if backup_hour is not None and local.hour >= backup_hour:
        await queue.enqueue("backup.daily", {"day": day}, key=f"backup.daily:{day}",
                            priority=-1, max_attempts=2)  # fmt: skip
    return queued


async def run_reconciler(
    store: FeatureStore,
    queue: JobQueue,
    repos: Callable[[], list[str]],
    *,
    stop: asyncio.Event,
    every_s: int = RECONCILE_EVERY_S,
    digest_hour: int | Callable[[], int] | None = None,
    backup_hour: int | None = None,
) -> None:
    """`digest_hour` may be a callable: the factory settings in force at each pass."""
    started = f"start-{int(time.time())}"  # a startup pass even inside a seen window
    window = started
    while not stop.is_set():
        try:
            hour = digest_hour() if callable(digest_hour) else digest_hour
            queued = await reconcile_once(store, queue, repos(), window=window,
                                          digest_hour=hour,
                                          backup_hour=backup_hour)  # fmt: skip
            if queued:
                log.info("reconciler: %d feature(s) to re-check", queued)
        except Exception:
            log.exception("reconciler pass failed")
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=every_s)
        window = tick(every_s=every_s)
