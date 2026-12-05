"""`sf serve`: poller → event log → router → job queue → workers, in one process."""

from __future__ import annotations

import asyncio
import logging

from sf.db import Pool, migrate
from sf.db.stores import PgEventLog, PgPollStateStore
from sf.events.models import Event
from sf.events.poller import RepoPoller, run_poller
from sf.github.client import GitHubClient
from sf.jobs.queue import JobQueue
from sf.jobs.worker import Worker, worker_name
from sf.orchestrator.handlers import make_handlers
from sf.orchestrator.router import route
from sf.settings import Settings

log = logging.getLogger(__name__)


async def dispatch(events: list[Event], queue: JobQueue) -> int:
    """Turn new events into jobs; returns how many jobs were created."""
    created = 0
    for event in events:
        for spec in route(event):
            job_id = await queue.enqueue(spec.kind, spec.payload, key=spec.key)
            if job_id is not None:
                created += 1
                log.info("event %s → job %s %s", event.id, job_id, spec.kind)
    return created


async def serve(
    settings: Settings,
    pool: Pool,
    gh: GitHubClient,
    repo: str,
    *,
    branch: str = "main",
    workers: int = 2,
    stop: asyncio.Event,
) -> None:
    for name in await migrate(pool):
        log.info("applied migration %s", name)
    event_log = PgEventLog(pool)
    states = PgPollStateStore(pool)
    queue = JobQueue(pool)
    state = await states.load(repo, branch)
    poller = RepoPoller(gh, state)
    if state.baseline_at is None:
        log.info("%s: first run, recording a baseline", repo)

    async def on_polled(events: list[Event]) -> None:
        await dispatch(events, queue)

    async def on_events(events: list[Event]) -> None:
        for event in events:
            log.info("event %s", event.summary())

    # State is saved after events are stored and routed, so a crash in between
    # re-polls the same changes and the idempotent log and queue drop the repeats.
    async def after_cycle() -> None:
        await states.save(poller.state)

    handlers = make_handlers(gh)
    tasks = [
        asyncio.create_task(
            run_poller(
                poller,
                event_log,
                active_interval_s=settings.poll_active_interval_s,
                idle_interval_s=settings.poll_idle_interval_s,
                on_polled=on_polled,
                on_events=on_events,
                after_cycle=after_cycle,
                stop=stop,
            ),
            name="poller",
        ),
        *(
            asyncio.create_task(
                Worker(queue, handlers, name=worker_name(i)).run(stop), name=f"w{i}"
            )
            for i in range(workers)
        ),
    ]
    log.info("serving %s with %d workers", repo, workers)
    await asyncio.gather(*tasks)
