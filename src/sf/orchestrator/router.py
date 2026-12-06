"""Map events to jobs (ARCHITECTURE.md §8.2).

Phase 0 only knows `/sf ping`. The feature and task state machines plug in here
in Phase 1. Job keys derive from event ids, so an event routed twice (a restart,
or a webhook and a poll of the same change) still makes one job.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from sf.events.models import Event, EventKind

# Who may give the factory commands. Repo roles come later with the policy (§6.2).
TRUSTED_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})


@dataclass(frozen=True)
class JobSpec:
    kind: str
    key: str
    payload: dict[str, Any] = field(default_factory=dict)
    max_attempts: int = 5


def parse_command(body: str) -> tuple[str, str] | None:
    """`/sf <command> [args]` on the first non-blank line → (command, args)."""
    for line in body.strip().splitlines()[:1]:
        parts = line.strip().split(maxsplit=2)
        if len(parts) >= 2 and parts[0] == "/sf":
            return parts[1].lower(), parts[2] if len(parts) == 3 else ""
    return None


def route(event: Event) -> list[JobSpec]:
    if (
        event.kind == EventKind.LABEL_ADDED
        and event.payload.get("label") == "sf:feature"
        and not event.payload.get("is_pr")
    ):
        # Who added the label isn't in polled data: the handler checks it.
        return [_feature_job("feature.start", event, via="label")]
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
            # A new commit makes earlier approvals stale: recompute `sf/approvals`.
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
    if event.kind == EventKind.REVIEW_SUBMITTED:
        return [
            JobSpec(
                kind="pr.review",
                key=f"pr.review:{event.id}",
                payload={"repo": event.repo, "number": event.number},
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
    if event.kind != EventKind.COMMENT_CREATED:
        return []
    if not event.actor or event.actor.endswith("[bot]"):
        return []  # never react to bots, including ourselves
    if event.payload.get("author_association") not in TRUSTED_ASSOCIATIONS:
        return []
    command = parse_command(event.payload.get("body", ""))
    if command is None:
        return []
    name, args = command
    if name == "start":
        return [_feature_job("feature.start", event, via="command")]
    if name == "cancel":
        return [_feature_job("feature.cancel", event, via="command")]
    if name == "retry":
        return [_feature_job("feature.retry", event, via="command")]
    if name == "ping":
        return [
            JobSpec(
                kind="ping",
                key=f"ping:{event.id}",
                max_attempts=3,
                payload={
                    "repo": event.repo,
                    "number": event.number,
                    "comment_id": event.payload.get("comment_id"),
                    "actor": event.actor,
                    "args": args,
                    "event_id": event.id,
                },
            )
        ]
    return []


def _feature_job(kind: str, event: Event, *, via: str) -> JobSpec:
    return JobSpec(
        kind=kind,
        key=f"{kind}:{event.id}",
        payload={
            "repo": event.repo,
            "number": event.number,
            "actor": event.actor if via == "command" else None,
            "via": via,
            "event_id": event.id,
        },
    )
