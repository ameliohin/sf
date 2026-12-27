"""Features that need other features (roadmap 5.5, ARCHITECTURE.md §5.9).

A feature's spec and plan are written against the code on `main`, so a feature that builds
on another one is planned only once that one is *delivered*: all its tasks merged (it is
verifying or done, or stopped while verifying). Features that don't need each other still
run at the same time.

A draft marked *start when ready* starts by itself, as the person who asked, once its
needs are delivered: when a feature reaches `verifying`, and on every reconciler pass, so
a missed moment only delays it.
"""

from __future__ import annotations

import logging
from typing import Any

from sf.jobs.queue import Job, JobQueue
from sf.orchestrator.feature import Feature, FeatureState, FeatureStore

log = logging.getLogger(__name__)

S = FeatureState


def delivered(feature: Feature) -> bool:
    """Its code is on `main`: every task merged."""
    return feature.state in (S.VERIFYING, S.DONE) or feature.blocked_from == S.VERIFYING


async def unmet(store: FeatureStore, feature: Feature) -> list[Feature]:
    """The features it needs that aren't delivered yet."""
    found = await store.by_numbers(feature.needs)
    return [f for n in feature.needs if (f := found.get(n)) is not None and not delivered(f)]


def start_key(feature: Feature) -> str:
    """The job key of the Start button's job, so starting by itself and a click make one."""
    return f"feature.start:F-{feature.number}:{feature.updated_at.isoformat()}"


async def start(queue: JobQueue, feature: Feature, actor: str | None) -> None:
    await queue.enqueue(
        "feature.start", {"repo": feature.repo, "number": feature.number, "actor": actor},
        key=start_key(feature),
    )  # fmt: skip


async def start_ready(store: FeatureStore, queue: JobQueue, repo: str) -> list[int]:
    """Start the waiting drafts whose needs are all delivered."""
    started = []
    for feature in await store.waiting_to_start(repo):
        if not await unmet(store, feature):
            await start(queue, feature, feature.starts_when_ready_by)
            started.append(feature.number)
    if started:
        log.info("%s: starting %s, their needs are delivered", repo,
                 ", ".join(f"F-{n}" for n in started))  # fmt: skip
    return started


class Waiting:
    """`feature.start_ready`: queued when a feature is delivered, and by the reconciler."""

    def __init__(self, store: FeatureStore, queue: JobQueue) -> None:
        self.store, self.queue = store, queue

    async def start_ready(self, job: Job) -> dict[str, Any]:
        return {"started": await start_ready(self.store, self.queue, job.payload["repo"])}
