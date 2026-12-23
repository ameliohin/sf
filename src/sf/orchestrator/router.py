"""Map GitHub events to jobs (ARCHITECTURE.md §8.2).

People work in the factory UI, which enqueues its jobs itself; GitHub events only concern
code: pull requests, CI, deployments and the main branch. Job keys derive from event ids,
so an event routed twice (a restart, or a webhook and a poll of the same change) still
makes one job.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from sf.events.models import Event, EventKind


@dataclass(frozen=True)
class JobSpec:
    kind: str
    key: str
    payload: dict[str, Any] = field(default_factory=dict)
    max_attempts: int = 5


def route(event: Event) -> list[JobSpec]:
    if event.kind == EventKind.PR_SYNCHRONIZED:
        # Every head commit of every PR gets `sf/validate`, whoever pushed it (us included).
        sha = event.payload["head_sha"]
        pr = {"repo": event.repo, "number": event.number}
        return [
            JobSpec(
                kind="pr.validate",
                key=f"pr.validate:{event.repo}#{event.number}:{sha}",
                payload=pr | {"head_sha": sha},
            ),
            # A new head commit: approvals of the old one no longer count. Re-check the gate.
            JobSpec(
                kind="pr.review", key=f"pr.review:{event.repo}#{event.number}:{sha}", payload=pr
            ),
        ]
    if event.kind == EventKind.CHECKS_COMPLETED:
        # CI finished on a PR's head: a task PR whose CI failed goes back to the coder.
        return [
            JobSpec(
                kind="pr.review",
                key=f"pr.review:{event.id}",
                payload={"repo": event.repo, "number": event.number},
            )
        ]
    if event.kind == EventKind.DEPLOYMENT_FINISHED:
        # The repo's CD finished a deployment: merged tasks it carries may be deployed.
        return [
            JobSpec(
                kind="task.deployments",
                key=f"task.deployments:{event.id}",
                payload={"repo": event.repo},
            )
        ]
    if event.kind == EventKind.PUSH:
        # A new commit on main: every one must have come through the merge path (§8.4).
        return [
            JobSpec(
                kind="main.watch",
                key=f"main.watch:{event.id}",
                payload={
                    "repo": event.repo,
                    "before": event.payload.get("before"),
                    "after": event.payload.get("after"),
                },
            )
        ]
    if event.kind in (EventKind.PR_MERGED, EventKind.PR_CLOSED):
        return [
            JobSpec(
                kind="pr.closed",
                key=f"pr.closed:{event.id}",
                payload={
                    "repo": event.repo,
                    "number": event.number,
                    "merged": event.kind == EventKind.PR_MERGED,
                },
            )
        ]
    return []
