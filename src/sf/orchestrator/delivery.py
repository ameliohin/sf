"""Delivery flow: from a ready task to a merged PR (ARCHITECTURE.md §4.3, §8.3).

The scheduler starts ready tasks while path locks and the parallelism limit allow;
the coder job implements one; SF commits through the API and opens the task PR.
A merged task PR unblocks the tasks that depended on it. Reviewer agents, the
code gate and the CI loop are roadmap 2.4-2.5.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from decimal import Decimal
from typing import Any

from psycopg.types.json import Jsonb

from sf.db import Pool
from sf.github.issues import Issues
from sf.github.repo import FileChange, Repo
from sf.jobs.queue import Job, JobQueue
from sf.models.plan import PlannedTask, TaskPlan
from sf.orchestrator.feature import FeatureState, FeatureStore
from sf.orchestrator.planning import ALREADY_MERGEABLE, PlanningFlow
from sf.orchestrator.tasks import (
    BUSY,
    DONE,
    Task,
    TaskState,
    TaskStore,
)
from sf.pipelines.delivery.coder import Coder, CodeResult
from sf.pipelines.planning.plan_md import parse_plan
from sf.policy.approvals import latest_reviews
from sf.repo.paths import overlap

log = logging.getLogger(__name__)

T = TaskState
JOB_TRAILER = "Sf-Job"  # in commit messages: finds the commit a retried job already made


class TaskRunStore:
    def __init__(self, pool: Pool) -> None:
        self.pool = pool

    async def save(self, task: Task, job_id: int, result: CodeResult, commit: str | None) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                "INSERT INTO task_runs (repo, feature, key, job_id, status, summary, base_sha,"
                " commit_sha, changed, tests, problems, attempts, cost_usd, transcripts)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
                " ON CONFLICT (job_id) DO NOTHING",
                (
                    task.repo, task.feature, task.key, job_id, result.status, result.summary,
                    result.base_sha, commit, Jsonb(result.changed),
                    Jsonb(result.tests.model_dump()), Jsonb(result.problems), result.attempts,
                    result.cost_usd, Jsonb(result.transcripts),
                ),
            )  # fmt: skip

    async def for_job(self, job_id: int) -> dict[str, Any] | None:
        async with self.pool.connection() as conn:
            cur = await conn.execute("SELECT * FROM task_runs WHERE job_id = %s", (job_id,))
            return await cur.fetchone()


def render_task_status(task: Task) -> str:
    pr = f"#{task.pr}" if task.pr else "—"
    return (
        "<!-- sf:status -->\n"
        f"**State:** {task.state.display}\n"
        f"**Feature:** #{task.feature}\n"
        f"**PR:** {pr}\n"
        f"**Attempts:** {task.attempts} · **Cost:** ${task.cost_usd:.2f}\n\n"
        "<sub>Software Factory status. Edits inside this block are overwritten.</sub>\n"
        "<!-- /sf:status -->"
    )


def render_task_pr_body(task: Task, planned: PlannedTask, result: CodeResult) -> str:
    tests = result.tests
    if tests.skipped:
        ran = f"none ({tests.skipped})"
    else:
        ran = f"`{' '.join(tests.command)}` passed in the sandbox"
    files = "\n".join(f"- `{f}`" for f in result.changed)
    tries = f"{result.attempts} attempt{'s' if result.attempts > 1 else ''}"
    return (
        f"Closes #{task.issue_number} · Part of #{task.feature} · Plan key {task.key}\n\n"
        f"> {result.summary}\n\n"
        f"**Changed files** (all within the task's allowed paths "
        f"{', '.join(f'`{t}`' for t in planned.touches)}):\n{files}\n\n"
        f"**Tests:** {ran}\n\n"
        "Review this PR as usual. Merging it marks the task done and starts the tasks "
        "that depend on it.\n\n"
        f"<sub>coder: {tries} · ${result.cost_usd:.2f} · based on `{result.base_sha[:7]}`</sub>"
        f"\n\n<!-- sf:artifact task-pr feature={task.feature} key={task.key} -->"
    )


class DeliveryFlow:
    def __init__(
        self,
        features: FeatureStore,
        tasks: TaskStore,
        runs: TaskRunStore,
        queue: JobQueue,
        issues: Callable[[str], Issues],
        repos: Callable[[str], Repo],
        *,
        planning: PlanningFlow,
        coder: Coder | None = None,
        max_parallel: int = 1,
        max_task_attempts: int = 3,
    ) -> None:
        self.features = features
        self.tasks = tasks
        self.runs = runs
        self.queue = queue
        self.issues = issues
        self.repos = repos
        self.planning = planning
        self.coder = coder
        self.max_parallel = max_parallel
        self.max_task_attempts = max_task_attempts
        self._plans: dict[tuple[str, int, str], TaskPlan] = {}

    # ---- scheduling --------------------------------------------------------------------

    async def schedule(self, job: Job) -> dict[str, Any]:
        """`task.schedule`: start ready tasks while path locks and limits allow."""
        repo = job.payload["repo"]
        busy = await self.tasks.in_states(repo, set(BUSY))
        for t in busy:  # re-check PRs under review, in case an event was missed
            if t.state == T.IN_REVIEW and t.pr:
                await self.queue.enqueue(
                    "pr.review", {"repo": repo, "number": t.pr},
                    key=f"pr.review:{repo}#{t.pr}:{job.key or job.id}",
                )  # fmt: skip
        locks = [(t, await self._planned(t)) for t in busy]
        started, waiting = [], {}
        for task in await self.tasks.in_states(repo, {T.READY}):
            if len(locks) >= self.max_parallel:
                waiting[task.key] = "parallel limit"
                continue
            feature = await self.features.get(task.repo, task.feature)
            if feature is None or feature.state != FeatureState.IN_DELIVERY:
                continue
            policy = await self.planning.policy(repo)
            if feature.cost_usd >= Decimal(str(policy.limits.budget_usd_per_feature)):
                waiting[task.key] = "feature budget used up"
                continue
            planned = await self._planned(task)
            held = [t.key for t, p in locks if overlap(p.touches, planned.touches)]
            if held:
                waiting[task.key] = f"paths locked by {', '.join(held)}"
                continue
            task = await self.tasks.move(task, T.IN_PROGRESS, attempts=task.attempts + 1)
            await self.queue.enqueue(
                "task.code",
                {"repo": repo, "issue": task.issue_number},
                key=f"task.code:{repo}#{task.issue_number}:{task.attempts}",
                max_attempts=2,
            )
            log.info("task #%s (%s of #%s) started", task.issue_number, task.key, task.feature)
            locks.append((task, planned))
            started.append(task.issue_number)
            await self.sync_task(task)
        return {"started": started, "waiting": waiting}

    async def enqueue_schedule(self, repo: str, *, reason: str) -> None:
        await self.queue.enqueue(
            "task.schedule", {"repo": repo}, key=f"task.schedule:{repo}:{reason}", priority=1
        )

    # ---- coding ------------------------------------------------------------------------

    async def code(self, job: Job) -> dict[str, Any]:
        """`task.code`: implement the task, commit it and open (or update) its PR."""
        assert self.coder is not None, "no coder configured"
        p = job.payload
        task = await self.tasks.by_issue(p["repo"], p["issue"])
        if task is None or task.state != T.IN_PROGRESS:
            return {"ignored": f"not in progress ({task.state if task else 'untracked'})"}
        feature = await self.features.get(task.repo, task.feature)
        assert feature is not None
        repo = self.repos(task.repo)
        planned = await self._planned(task)
        branch = task.branch or f"sf/task-{task.issue_number}"

        # A retried job finds the commit its earlier attempt made instead of redoing it.
        commit = await self._commit_of_job(repo, branch, job.id)
        result: CodeResult | None = None
        if commit is None:
            spec_path = feature.data["spec_draft"]["path"]
            spec = await repo.file(spec_path, feature.data["spec_approved"]["merge_sha"])
            ref = f"refs/heads/{branch}" if await repo.branch_sha(branch) else "main"
            result = await self.coder.run(
                task.repo, feature=task.feature, task=planned, spec_path=spec_path,
                spec_text=spec[0] if spec else "", ref=ref,
                feedback=task.data.get("feedback"),
            )  # fmt: skip
            task = await self.tasks.update(task, cost_usd=result.cost_usd)
            await self.features.add_cost(feature, result.cost_usd)
            if result.status == "done":
                files: dict[str, FileChange | None] = dict(result.files)
                message = (
                    f"{result.commit_message}\n\n{result.summary}\n\n"
                    f"Task #{task.issue_number} ({task.key} of #{task.feature})\n"
                    f"{JOB_TRAILER}: {job.id}"
                )
                commit = await repo.commit_files(
                    branch, parent=result.base_sha, files=files, message=message
                )
            await self.runs.save(task, job.id, result, commit)

        if commit is None:
            assert result is not None
            return await self._not_done(task, result)

        pr = await repo.find_pull(branch)
        if pr is None:
            run = await self.runs.for_job(job.id)
            assert run is not None
            if result is None:  # resumed after the commit: rebuild what the PR needs
                result = CodeResult.model_validate(
                    {**run, "commit_message": "", "notes": "", "tests": run["tests"]}
                )
            pr = await repo.open_pull(
                head=branch,
                base="main",
                title=f"{planned.title} (#{task.feature} {task.key})",
                body=render_task_pr_body(task, planned, result),
            )
        auto_merge = task.data.get("auto_merge")
        if auto_merge is None and "node_id" in pr:
            # GitHub merges once the ruleset's reviews and checks pass; SF never merges.
            auto_merge = await repo.enable_auto_merge(pr["node_id"]) or "enabled"
        task = await self.tasks.move(
            task, T.IN_REVIEW, pr=pr["number"], branch=branch,
            data={"feedback": None, "auto_merge": auto_merge},
        )  # fmt: skip
        await self.issues(task.repo).comment(
            task.issue_number,
            f"🛠️ Implemented in #{pr['number']}"
            + (f": {result.summary}" if result and result.summary else ".")
            + f"\n\n<!-- sf:artifact task-pr pr={pr['number']} job={job.id} -->",
        )
        await self.sync_task(task)
        await self._sync_feature(task)
        return {"state": task.state.value, "pr": pr["number"], "commit": commit}

    async def _not_done(self, task: Task, result: CodeResult) -> dict[str, Any]:
        issues = self.issues(task.repo)
        if result.status == "spec_problem":
            task = await self.tasks.move(
                task, T.SPEC_CHANGE_REQUESTED, data={"spec_problem": result.notes}
            )
            await issues.comment(
                task.issue_number,
                f"⚠️ The coder found a problem with the spec:\n\n> {result.notes}\n\n"
                "Changing the spec means a new spec PR (`/sf spec-change`, not built yet). Until "
                "then, fix the spec or plan by hand, or comment `/sf retry` to try again.",
            )
        else:
            why = result.notes if result.status == "blocked" else (
                "\n".join(f"- {p.splitlines()[0]}" for p in result.problems[-3:]) or "unknown"
            )  # fmt: skip
            task = await self.tasks.move(
                task, T.BLOCKED_HUMAN, data={"blocked_from": T.READY.value, "blocked": why}
            )
            await issues.comment(
                task.issue_number,
                f"The coder couldn't finish this task in {result.attempts} attempts "
                f"(${result.cost_usd:.2f}):\n\n{why}\n\nClarify the task or the code, then "
                "comment `/sf retry`.",
            )
        await self.sync_task(task)
        await self._sync_feature(task)
        await self.enqueue_schedule(
            task.repo, reason=f"freed-{task.issue_number}-{time.time():.0f}"
        )
        return {
            "state": task.state.value,
            "status": result.status,
            "cost_usd": float(result.cost_usd),
        }

    async def _commit_of_job(self, repo: Repo, branch: str, job_id: int) -> str | None:
        head = await repo.branch_sha(branch)
        if head is None:
            return None
        commit = (await repo.gh.get(f"{repo.base}/git/commits/{head}")).data
        return head if f"{JOB_TRAILER}: {job_id}" in commit.get("message", "") else None

    # ---- task PRs ----------------------------------------------------------------------

    async def owns_pr(self, repo: str, pr: int) -> bool:
        return await self.tasks.by_pr(repo, pr) is not None

    async def pr_review(self, job: Job) -> dict[str, Any]:
        """`pr.review` on a task PR: make sure an approved PR gets merged.

        Auto-merge is armed when the PR opens. If it is off (the PR predates it, or
        was closed and reopened) GitHub won't arm it on a PR that is already
        mergeable; then SF merges through the API, which enforces the same ruleset,
        but only at a head commit a writer approved. Review loops are roadmap 2.4.
        """
        p = job.payload
        task = await self.tasks.by_pr(p["repo"], p["number"])
        if task is None or task.state != T.IN_REVIEW:
            return {"ignored": f"task is {task.state if task else 'untracked'}"}
        repo = self.repos(task.repo)
        pr = await repo.pull(p["number"])
        if pr["state"] != "open" or pr.get("auto_merge") is not None:
            return {"ignored": "closed, or auto-merge is on"}
        state = task.data.get("auto_merge")
        if state not in (None, "enabled") and ALREADY_MERGEABLE not in state:
            return {"ignored": f"auto-merge unavailable: {state}"}
        if state == "enabled":
            by = await repo.auto_merge_disabled_by(pr["number"])
            if by is None or not by.endswith("[bot]"):
                return {"ignored": "auto-merge was turned off by a person"}
        error = await repo.enable_auto_merge(pr["node_id"])
        if error and ALREADY_MERGEABLE in error:
            head = pr["head"]["sha"]
            issues = self.issues(task.repo)
            approvers = [
                u for u, r in latest_reviews(await repo.reviews(pr["number"])).items()
                if r["state"] == "APPROVED" and r.get("commit_id") == head
                and not u.endswith("[bot]") and await issues.can_write(u)
            ]  # fmt: skip
            if not approvers:
                return {"waiting": "no approval of the head commit yet"}
            error = await repo.merge(pr["number"], head)
            log.info(
                "task PR #%s merged via the API%s", pr["number"], f": {error}" if error else ""
            )
            if error is None:
                return {"merged": True, "approvers": approvers}
        await self.tasks.update(task, data={"auto_merge": error or "enabled"})
        return {"auto_merge": error or "enabled"}

    async def pr_closed(self, job: Job) -> dict[str, Any]:
        """A task PR merged: the task is done and its dependents may start."""
        p = job.payload
        task = await self.tasks.by_pr(p["repo"], p["number"])
        if task is None:
            return {"ignored": "not a task PR"}
        if task.state != T.IN_REVIEW:
            return {"ignored": f"task is {task.state}"}
        if not p.get("merged"):
            task = await self.tasks.move(
                task, T.BLOCKED_HUMAN,
                data={"blocked_from": T.READY.value, "blocked": f"PR #{task.pr} closed"},
            )  # fmt: skip
            await self.issues(task.repo).comment(
                task.issue_number,
                f"#{task.pr} was closed without merging. Comment `/sf retry` to have the task "
                "implemented again from scratch, or close this issue.",
            )
            await self.sync_task(task)
            await self._sync_feature(task)
            return {"state": task.state.value}

        task = await self.tasks.move(task, T.MERGED)
        await self.sync_task(task)
        unblocked = await self._unblock(task)
        await self._sync_feature(task, finished=True)
        await self.enqueue_schedule(task.repo, reason=f"merged-{task.pr}")
        return {"state": task.state.value, "unblocked": unblocked}

    async def _unblock(self, done: Task) -> list[int]:
        siblings = await self.tasks.for_feature(done.repo, done.feature)
        state = {t.key: t.state for t in siblings}
        out = []
        for task in siblings:
            if task.state != T.BLOCKED:
                continue
            planned = await self._planned(task)
            if all(state.get(d) in DONE for d in planned.depends_on):
                task = await self.tasks.move(task, T.READY)
                await self.sync_task(task)
                out.append(task.issue_number)
        return out

    async def retry(self, job: Job) -> dict[str, Any]:
        """`/sf retry` on a task issue: back to where it was blocked."""
        p = job.payload
        task = await self.tasks.by_issue(p["repo"], p["number"])
        if task is None or task.state not in (T.BLOCKED_HUMAN, T.SPEC_CHANGE_REQUESTED):
            return {"ignored": "not a blocked task"}
        back = T(task.data.get("blocked_from", T.READY.value))
        if task.state == T.BLOCKED_HUMAN:
            task = await self.tasks.force(task, back)
        else:
            task = await self.tasks.move(task, T.READY)
        await self.sync_task(task)
        await self.enqueue_schedule(task.repo, reason=f"retry-{p.get('event_id', time.time())}")
        return {"state": task.state.value}

    # ---- mirroring -------------------------------------------------------------------------

    async def sync_task(self, task: Task) -> None:
        issues = self.issues(task.repo)
        issue = await issues.get(task.issue_number)
        await issues.set_state_label(issue, task.state.label)
        if task.state in (T.BLOCKED_HUMAN, T.SPEC_CHANGE_REQUESTED):
            await issues.add_labels(issue, ["sf:human"])
        else:
            await issues.remove_label(issue, "sf:human")
        await issues.set_status_block(issue, render_task_status(task))

    async def _sync_feature(self, task: Task, *, finished: bool = False) -> None:
        feature = await self.features.get(task.repo, task.feature)
        if feature is None:
            return
        if finished and feature.state == FeatureState.IN_DELIVERY:
            live = [t for t in await self.tasks.for_feature(task.repo, task.feature)
                    if t.state != T.CANCELLED]  # fmt: skip
            if live and all(t.state in DONE for t in live):
                feature = await self.features.transition(
                    feature, FeatureState.VERIFYING,
                    reason=f"all {len(live)} tasks merged (the verifier isn't built yet)",
                )  # fmt: skip
        await self.planning.sync(feature)

    async def _planned(self, task: Task) -> PlannedTask:
        """The task as the approved plan describes it."""
        cache_key = (task.repo, task.feature, str(task.plan_revision))
        if cache_key not in self._plans:
            feature = await self.features.get(task.repo, task.feature)
            assert feature is not None
            approved = feature.data["plan_approved"]
            found = await self.repos(task.repo).file(
                feature.data["plan_draft"]["path"], approved["merge_sha"]
            )
            if found is None:
                raise LookupError(f"#{task.feature}: the merged plan is missing")
            self._plans[cache_key] = parse_plan(found[0])
        planned = self._plans[cache_key].task(task.key)
        if planned is None:
            raise LookupError(f"{task.key} is not in plan rev {task.plan_revision}")
        return planned
