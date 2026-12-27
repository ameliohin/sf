"""Job handlers. Each takes a claimed job and returns a small result dict.

GitHub events about a pull request go to whoever owns it: the delivery flow (a task PR),
the planning flow (the PR that commits an approved spec or plan) or the pulls flow (a PR a
person opened).
"""

from __future__ import annotations

from typing import Any

from sf.backup import Backups
from sf.checks.validate import Validator
from sf.gate.watch import MainWatch
from sf.jobs.queue import Job
from sf.jobs.worker import Handler
from sf.orchestrator.delivery import DeliveryFlow
from sf.orchestrator.notify import Notifier
from sf.orchestrator.planning import PlanningFlow
from sf.orchestrator.pulls import PullFlow
from sf.orchestrator.waiting import Waiting


def make_handlers(
    *,
    planning: PlanningFlow | None = None,
    validator: Validator | None = None,
    delivery: DeliveryFlow | None = None,
    pulls: PullFlow | None = None,
    watch: MainWatch | None = None,
    notifier: Notifier | None = None,
    backups: Backups | None = None,
) -> dict[str, Handler]:
    handlers: dict[str, Handler] = {}
    if backups is not None:
        handlers["backup.daily"] = backups.run
    if notifier is not None:
        handlers["notify.scan"] = notifier.scan
        handlers["digest.daily"] = notifier.digest
    if watch is not None:
        handlers["main.watch"] = watch.watch
        handlers["main.protection"] = watch.protection_job
    if planning is not None:
        handlers |= {
            "feature.start": planning.start,
            "feature.cancel": planning.cancel,
            "feature.retry": planning.retry,
            "feature.pause": planning.pause,
            "feature.resume": planning.resume,
            "feature.answer": planning.answer,
            "feature.replan": planning.replan,
            "feature.split": planning.split,
            "feature.spec_change": planning.spec_change,
            "feature.start_ready": Waiting(planning.store, planning.queue).start_ready,
        }
        if planning.writer is not None:
            handlers["spec.draft"] = planning.draft_spec
        if planning.decomposer is not None:
            handlers["plan.draft"] = planning.draft_plan
        if planning.gatekeeper is not None:
            handlers["gate.check"] = planning.gate_check
            handlers["spec.edit"] = planning.edit
            handlers["plan.edit"] = planning.edit
        if planning.critic is not None:
            handlers["doc.critique"] = planning.critique
        if planning.tasks is not None:
            handlers["plan.apply"] = planning.apply_plan
        if planning.verifier is not None:
            handlers["feature.verify"] = planning.verify
        handlers["feature.advance"] = planning.advance_job
    if validator is not None:
        handlers["pr.validate"] = validator.handle
    if delivery is not None and planning is not None:
        handlers["task.schedule"] = delivery.schedule
        if delivery.coder is not None:
            handlers["task.code"] = delivery.code
        if delivery.reviewer is not None:
            handlers["task.review"] = delivery.review
        if delivery.deploys is not None:
            handlers["task.deployments"] = delivery.deployments
        planning_retry = handlers["feature.retry"]

        async def retry(job: Job) -> dict[str, Any] | None:
            if job.payload.get("key"):  # a task's Retry button
                return await delivery.retry(job)
            return await planning_retry(job)

        handlers["feature.retry"] = retry

    async def owner(job: Job) -> str | None:
        repo, number = job.payload["repo"], job.payload["number"]
        if delivery is not None and await delivery.owns_pr(repo, number):
            return "task"
        if planning is not None and await planning.store.by_doc_pr(repo, number):
            return "doc"
        return "pull" if pulls is not None else None

    async def pr_review(job: Job) -> dict[str, Any] | None:
        match await owner(job):
            case "task":
                assert delivery is not None
                return await delivery.pr_review(job)
            case "doc":
                assert planning is not None
                return await planning.pr_review(job)
            case "pull":
                assert pulls is not None
                return await pulls.review(job)
        return {"ignored": "nobody handles this pull request"}

    async def pr_closed(job: Job) -> dict[str, Any] | None:
        match await owner(job):
            case "task":
                assert delivery is not None
                return await delivery.pr_closed(job)
            case "doc":
                assert planning is not None
                return await planning.pr_closed(job)
            case "pull":
                assert pulls is not None
                return await pulls.closed(job)
        return {"ignored": "nobody handles this pull request"}

    if planning is not None or delivery is not None or pulls is not None:
        handlers["pr.review"], handlers["pr.closed"] = pr_review, pr_closed
    return handlers
