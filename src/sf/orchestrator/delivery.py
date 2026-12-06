"""Delivery flow: from a ready task to a merged PR (ARCHITECTURE.md §4.3, §8.3).

The scheduler starts ready tasks while path locks and the parallelism limit allow;
the coder job implements one; SF commits through the API and opens the task PR.
The reviewer agent reviews every head commit; failed CI, its blocking findings and
humans' change requests send the task back to the coder, up to the round limit.
`sf/approvals` reports the code gate. A merged task PR unblocks the tasks that
depended on it. If the change reaches packages the repo's CD deploys, the task is
`deployed` once every one of their environments has it; otherwise merged is final.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable
from decimal import Decimal
from typing import Any

import httpx
from psycopg.types.json import Jsonb

from sf.checks.approvals import REVIEW_CHECK, AgentReview
from sf.db import Pool
from sf.github.errors import GitHubError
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
    TaskConflict,
    TaskState,
    TaskStore,
)
from sf.pipelines.delivery.coder import Coder, CodeResult
from sf.pipelines.delivery.deploys import DeployTracker, EnvDeploy, ts
from sf.pipelines.delivery.reviewer import Reviewer, render_feedback, render_review
from sf.pipelines.planning.plan_md import parse_plan
from sf.policy.approvals import Verdict, latest_reviews
from sf.repo.paths import overlap

log = logging.getLogger(__name__)

T = TaskState
JOB_TRAILER = "Sf-Job"  # in commit messages: finds the commit a retried job already made
CI_FAILED = frozenset({"failure", "timed_out", "startup_failure", "action_required"})
CI_LOG_LINES = 80
_LOG_STAMP = re.compile(r"^\d{4}-\d\d-\d\dT[\d:.]+Z ")


def ci_log_tail(log_text: str, lines: int = CI_LOG_LINES, chars: int = 6000) -> str:
    """The end of a GitHub Actions job log, without timestamps and runner noise."""
    rows = [_LOG_STAMP.sub("", r) for r in log_text.splitlines()]
    rows = [r for r in rows if r.strip() and not r.startswith(("##[group]", "##[endgroup]"))]
    cut = next((i for i in range(len(rows) - 1, -1, -1)
                if rows[i].startswith("Post job cleanup")), len(rows))  # fmt: skip
    return "\n".join(rows[:cut][-lines:])[-chars:]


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


DEPLOY_ICONS = {"waiting": "⏳", "in_progress": "🔄", "success": "✅", "failure": "❌"}


def deploys(task: Task) -> dict[str, EnvDeploy]:
    """The task's deploy targets and where each stands ({} when no CD applies)."""
    return {env: EnvDeploy.model_validate(d) for env, d in task.data.get("deploy", {}).items()}


def delivered(task: Task) -> bool:
    """Finished: deployed, or merged when no CD applies to it."""
    if task.state == T.DEPLOYED:
        return True
    return task.state == T.MERGED and all(d.state == "success" for d in deploys(task).values())


def render_task_status(task: Task) -> str:
    pr = f"#{task.pr}" if task.pr else "—"
    targets = deploys(task)
    deploy = (
        "**Deploys:** "
        + " · ".join(f"{d.link(env)} {DEPLOY_ICONS[d.state]}" for env, d in targets.items())
        + "\n"
        if targets
        else ""
    )
    return (
        "<!-- sf:status -->\n"
        f"**State:** {task.state.display}\n"
        f"**Feature:** #{task.feature}\n"
        f"**PR:** {pr}\n"
        f"{deploy}"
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
        reviewer: Reviewer | None = None,
        deploys: DeployTracker | None = None,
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
        self.reviewer = reviewer
        self.deploys = deploys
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
        if any(not delivered(t) for t in await self.tasks.in_states(repo, {T.MERGED})):
            await self.enqueue_deployments(repo, reason=str(job.key or job.id))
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
        rework, replies = bool(task.data.get("feedback")), task.data.get("reply_to") or []
        task = await self.tasks.move(
            task, T.IN_REVIEW, pr=pr["number"], branch=branch,
            data={"feedback": None, "reply_to": [], "auto_merge": auto_merge},
        )  # fmt: skip
        summary = f": {result.summary}" if result and result.summary else "."
        if rework:
            await self.issues(task.repo).comment(
                pr["number"],
                f"🛠️ Pushed {commit[:7]}{summary}\n\n"
                f"<!-- sf:artifact task-fix pr={pr['number']} job={job.id} -->",
            )
            for comment_id in replies:
                try:
                    await repo.reply_to_review_comment(
                        pr["number"], comment_id, f"Addressed in {commit[:7]}."
                    )
                except GitHubError as exc:  # the comment was deleted, or its thread resolved
                    log.info("can't answer review comment %s: %s", comment_id, exc)
        else:
            await self.issues(task.repo).comment(
                task.issue_number,
                f"🛠️ Implemented in #{pr['number']}{summary}"
                f"\n\n<!-- sf:artifact task-pr pr={pr['number']} job={job.id} -->",
            )
        if self.reviewer is not None:
            await self.queue.enqueue(
                "task.review", {"repo": task.repo, "number": pr["number"], "sha": commit},
                key=f"task.review:{task.repo}#{pr['number']}:{commit}", max_attempts=2,
            )  # fmt: skip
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
            # A rework that failed leaves the PR as it was: retrying resends the feedback.
            back = T.IN_REVIEW if task.pr else T.READY
            task = await self.tasks.move(
                task, T.BLOCKED_HUMAN,
                data={"blocked_from": back.value, "blocked": why,
                      "pending_feedback": task.data.get("feedback")},
            )  # fmt: skip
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
        """`pr.review` on a task PR: reconcile it with everything that happened.

        Level-triggered, so any event (a push, a review, CI finishing, the scheduler's
        re-check) can run it:
        1. New feedback (failed CI, the reviewer agent's blocking findings, a human's
           "changes requested") sends the task back to the coder, all in one round.
           After `max_review_rounds` rounds the factory stops and asks a human.
        2. A head commit the reviewer agent hasn't seen gets reviewed.
        3. `sf/approvals` reports the code gate on the head commit.
        4. Auto-merge stays armed; when GitHub can't arm it on an already mergeable PR,
           SF merges through the API at the head commit, only once the gate passes.
        """
        p = job.payload
        task = await self.tasks.by_pr(p["repo"], p["number"])
        if task is None or task.state != T.IN_REVIEW:
            return {"ignored": f"task is {task.state if task else 'untracked'}"}
        repo = self.repos(task.repo)
        pr = await repo.pull(p["number"])
        if pr["state"] != "open":
            return {"ignored": "closed"}
        head = pr["head"]["sha"]
        policy = await self.planning.policy(task.repo)

        if not task.data.get("stalled"):
            parts, handled, replies = await self._new_feedback(task, repo, pr)
            if parts:
                return await self._send_back(
                    task, pr, parts, handled=handled, replies=replies, policy=policy, job=job
                )

        review = task.data.get("review") or {}
        if self.reviewer is not None and review.get("sha") != head:
            await self.queue.enqueue(
                "task.review", {"repo": task.repo, "number": pr["number"], "sha": head},
                key=f"task.review:{task.repo}#{pr['number']}:{head}", max_attempts=2,
            )  # fmt: skip

        verdict = await self._report_gate(task, pr)
        result: dict[str, Any] = {"gate": verdict.title() if verdict else "unchecked"}
        return result | await self._keep_auto_merge(task, repo, pr, verdict)

    def _agent_review(self, task: Task, head: str) -> AgentReview:
        review = task.data.get("review") or {}
        if self.reviewer is None:
            return "approved"  # no reviewer configured: the gate is the humans' alone
        if review.get("sha") == head and review.get("verdict") == "approve":
            return "approved"
        if task.data.get("stalled"):
            return "exhausted"
        if review.get("sha") == head:
            return "changes_requested"
        return "pending"

    async def _report_gate(
        self, task: Task, pr: dict[str, Any], *, merged: bool = False
    ) -> Verdict | None:
        approvals = self.planning.approvals
        if approvals is None:
            return None
        feature = await self.features.get(task.repo, task.feature)
        assert feature is not None
        planned = await self._planned(task)
        gate = await approvals.code_gate(
            task.repo, pr, feature, await self.issues(task.repo).get(task.feature),
            packages=[planned.package], files=await self.repos(task.repo).pull_files(pr["number"]),
            agent=self._agent_review(task, pr["head"]["sha"]),
        )  # fmt: skip
        await approvals.report(task.repo, pr["head"]["sha"], gate.verdict, merged=merged)
        return gate.verdict

    async def _keep_auto_merge(
        self, task: Task, repo: Repo, pr: dict[str, Any], verdict: Verdict | None
    ) -> dict[str, Any]:
        if pr.get("auto_merge") is not None:
            return {"auto_merge": "on"}
        state = task.data.get("auto_merge")
        if state not in (None, "enabled") and ALREADY_MERGEABLE not in state:
            return {"auto_merge": f"unavailable: {state}"}
        if state == "enabled":
            by = await repo.auto_merge_disabled_by(pr["number"])
            if by is None or not by.endswith("[bot]"):
                return {"auto_merge": "turned off by a person"}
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
            if verdict is not None and not verdict.approved:
                return {"waiting": f"sf/approvals: {verdict.title()}"}
            error = await repo.merge(pr["number"], head)
            log.info(
                "task PR #%s merged via the API%s", pr["number"], f": {error}" if error else ""
            )
            if error is None:
                return {"merged": True, "approvers": approvers}
        await self.tasks.update(task, data={"auto_merge": error or "enabled"})
        return {"auto_merge": error or "enabled"}

    # ---- the review loop ----------------------------------------------------------------

    async def _new_feedback(
        self, task: Task, repo: Repo, pr: dict[str, Any]
    ) -> tuple[list[str], list[str], list[int]]:
        """Feedback on the head commit not yet sent to the coder: (texts, keys that
        mark it handled, review comment ids to answer once it's addressed)."""
        head = pr["head"]["sha"]
        handled = set(task.data.get("handled") or [])
        parts, keys, replies = [], [], []

        if f"ci:{head}" not in handled:
            runs = [r for r in await repo.all_check_runs(head) if not r["name"].startswith("sf/")]
            if runs and all(r["status"] == "completed" for r in runs):
                failed = [r for r in runs if r.get("conclusion") in CI_FAILED]
                if failed:
                    parts.append(await self._ci_feedback(repo, head, failed))
                    keys.append(f"ci:{head}")

        review = task.data.get("review") or {}
        if (
            review.get("sha") == head and review.get("verdict") == "request_changes"
            and f"agent:{head}" not in handled and review.get("feedback")
        ):  # fmt: skip
            parts.append(review["feedback"])
            keys.append(f"agent:{head}")

        issues = self.issues(task.repo)
        for user, r in latest_reviews(await repo.reviews(pr["number"])).items():
            key = f"human:{r['id']}"
            if r["state"] != "CHANGES_REQUESTED" or key in handled or user.endswith("[bot]"):
                continue
            if not await issues.can_write(user):
                continue
            comments = await repo.review_comments(pr["number"], r["id"])
            lines = [f"@{user} requested changes:"]
            if (r.get("body") or "").strip():
                lines.append(r["body"].strip())
            for c in comments:
                lines.append(f"- {c.get('path')}:{c.get('line') or c.get('original_line') or ''}: "
                             f"{(c.get('body') or '').strip()}")  # fmt: skip
                replies.append(c["id"])
            parts.append("\n".join(lines))
            keys.append(key)
        return parts, keys, replies

    async def _ci_feedback(self, repo: Repo, head: str, failed: list[dict[str, Any]]) -> str:
        out = [f"CI failed on commit {head[:12]}:"]
        for run in failed:
            out.append(f"\n### {run['name']} ({run.get('conclusion')})")
            try:
                notes = await repo.check_annotations(run["id"])
            except GitHubError:
                notes = []
            for a in notes[:20]:
                out.append(f"- {a.get('path')}:{a.get('start_line')}: {a.get('message', '')[:300]}")
            try:
                tail = ci_log_tail(await repo.job_log(run["id"]))
            except (GitHubError, httpx.HTTPError):
                tail = ""  # not a GitHub Actions job, or the log expired
            if tail:
                out.append(f"\nLog, last lines:\n```\n{tail}\n```")
        return "\n".join(out)

    async def _send_back(
        self,
        task: Task,
        pr: dict[str, Any],
        parts: list[str],
        *,
        handled: list[str],
        replies: list[int],
        policy: Any,
        job: Job,
    ) -> dict[str, Any]:
        """Back to `in_progress` with the feedback, or stop after the round limit."""
        rounds = int(task.data.get("rounds") or 0) + 1
        limit = policy.limits.max_review_rounds
        feedback = "\n\n".join(parts)
        done = [*(task.data.get("handled") or []), *handled]
        what = ", ".join(sorted({k.split(":")[0] for k in handled}))
        reasons = what.replace("ci", "failed CI").replace("agent", "the code reviewer").replace(
            "human", "a review requesting changes")  # fmt: skip
        try:
            if rounds > limit:
                task = await self.tasks.update(
                    task, data={"stalled": True, "handled": done, "pending_feedback": feedback}
                )
            else:
                task = await self.tasks.move(
                    task, T.IN_PROGRESS,
                    data={"feedback": feedback, "rounds": rounds, "handled": done,
                          "reply_to": replies},
                )  # fmt: skip
        except TaskConflict:
            return {"ignored": "the task moved meanwhile"}
        issues = self.issues(task.repo)
        if task.data.get("stalled"):
            await issues.comment(
                pr["number"],
                f"⏸️ Still not passing after {limit} rounds ({reasons}). The factory stops "
                "here: fix the branch yourself, approve the PR as it is (your approval stands in "
                f"for the code reviewer's), or comment `/sf retry` on #{task.issue_number} for "
                f"{limit} more rounds.\n\n<details><summary>Open feedback</summary>\n\n"
                f"{feedback}\n\n</details>",
            )
            await self.sync_task(task)
            await self._report_gate(task, pr)
            return {"stalled": True, "rounds": rounds - 1}
        await self.queue.enqueue(
            "task.code", {"repo": task.repo, "issue": task.issue_number},
            key=f"task.code:{task.repo}#{task.issue_number}:fix-{job.id}", max_attempts=2,
        )  # fmt: skip
        await issues.comment(
            pr["number"],
            f"🔁 Back to the coder ({reasons}), round {rounds} of {limit}.\n\n<details>"
            f"<summary>Feedback</summary>\n\n{feedback}\n\n</details>",
        )
        await self.sync_task(task)
        return {"state": task.state.value, "round": rounds, "because": handled}

    async def review(self, job: Job) -> dict[str, Any]:
        """`task.review`: the reviewer agent reviews a task PR's head commit."""
        assert self.reviewer is not None, "no reviewer configured"
        p = job.payload
        task = await self.tasks.by_pr(p["repo"], p["number"])
        if task is None or task.state != T.IN_REVIEW:
            return {"ignored": f"task is {task.state if task else 'untracked'}"}
        sha = p["sha"]
        if (task.data.get("review") or {}).get("sha") == sha:
            return {"ignored": "already reviewed"}
        repo = self.repos(task.repo)
        pr = await repo.pull(p["number"])
        if pr["state"] != "open" or pr["head"]["sha"] != sha:
            return {"ignored": "not the head commit any more"}
        feature = await self.features.get(task.repo, task.feature)
        assert feature is not None
        planned = await self._planned(task)
        spec_path = feature.data["spec_draft"]["path"]
        spec = await repo.file(spec_path, feature.data["spec_approved"]["merge_sha"])
        await repo.report_check_run(
            name=REVIEW_CHECK, sha=sha, conclusion=None, title="Reviewing",
            summary="The reviewer agent is reviewing this commit.",
        )  # fmt: skip
        result = await self.reviewer.review(
            task.repo, feature=task.feature, task=planned, spec_path=spec_path,
            spec_text=spec[0] if spec else "", branch=pr["head"]["ref"], head_sha=sha,
            files=await repo.pull_files(pr["number"]),
        )  # fmt: skip
        if result is None:
            return {"ignored": "the branch moved on during the review"}
        await self.features.add_cost(feature, result.cost_usd)
        marker = f"<!-- sf:review sha={sha} -->"
        if not any(marker in (r.get("body") or "") for r in await repo.reviews(pr["number"])):
            await repo.post_review(
                pr["number"], sha=sha, body=render_review(result, marker=marker),
                comments=[{"path": f.path, "line": f.line, "side": "RIGHT",
                           "body": f"**{f.severity}**: {f.body.strip()}"} for f in result.inline],
            )  # fmt: skip
        blocking = len(result.blocking)
        await repo.report_check_run(
            name=REVIEW_CHECK, sha=sha,
            conclusion="success" if result.verdict == "approve" else "failure",
            title="No blocking issues" if not blocking else
            f"{blocking} blocking issue{'s' if blocking > 1 else ''}",
            summary=result.summary + "".join(
                f"\n- **{f.severity}** `{f.path}:{f.line}`: {f.body.strip()}"
                for f in result.findings
            ),
        )  # fmt: skip
        await self.tasks.update(
            task, cost_usd=result.cost_usd,
            data={"review": {
                "sha": sha, "verdict": result.verdict, "blocking": blocking,
                "findings": len(result.findings), "cost_usd": float(result.cost_usd),
                "feedback": render_feedback(result) if blocking else None,
            }},
        )  # fmt: skip
        await self.queue.enqueue(
            "pr.review", {"repo": task.repo, "number": pr["number"]},
            key=f"pr.review:{task.repo}#{pr['number']}:reviewed-{sha}",
        )  # fmt: skip
        return {"verdict": result.verdict, "blocking": blocking, "cost_usd": float(result.cost_usd)}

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

        assert task.pr is not None
        pr = await self.repos(task.repo).pull(task.pr)
        merge_sha, merged_at = pr.get("merge_commit_sha"), pr.get("merged_at")
        data: dict[str, Any] = {"merge_sha": merge_sha, "merged_at": merged_at}
        targets: list[str] = []
        if self.deploys is not None and merge_sha and merged_at:
            files = await self.repos(task.repo).pull_files(task.pr)
            changed = [f["filename"] for f in files] + [
                f["previous_filename"] for f in files if f.get("previous_filename")
            ]
            targets = await self.deploys.targets(task.repo, merge_sha, changed)
            data["deploy"] = {env: EnvDeploy().model_dump(exclude_none=True) for env in targets}
        task = await self.tasks.move(task, T.MERGED, data=data)
        await self._finish_gate(task)
        await self.sync_task(task)
        unblocked = await self._unblock(task)
        await self._sync_feature(task, finished=True)
        await self.enqueue_schedule(task.repo, reason=f"merged-{task.pr}")
        if targets:
            await self.enqueue_deployments(task.repo, reason=f"merged-{task.pr}")
        return {"state": task.state.value, "unblocked": unblocked, "deploy_targets": targets}

    # ---- deployments -----------------------------------------------------------------------

    async def enqueue_deployments(self, repo: str, *, reason: str) -> None:
        await self.queue.enqueue(
            "task.deployments", {"repo": repo}, key=f"task.deployments:{repo}:{reason}"
        )

    async def deployments(self, job: Job) -> dict[str, Any]:
        """`task.deployments`: move merged tasks whose deploy targets all have them to
        `deployed` (level-triggered: a deployment event, a merge or the reconciler)."""
        repo = job.payload["repo"]
        out: dict[str, Any] = {}
        for task in await self.tasks.in_states(repo, {T.MERGED}):
            if deploys(task) and not delivered(task):
                out[task.key] = await self._check_deploys(task)
        return {"tasks": out}

    async def _check_deploys(self, task: Task) -> dict[str, str]:
        assert self.deploys is not None
        repo = self.repos(task.repo)
        merged_at = ts(task.data["merged_at"])
        before = deploys(task)
        now = dict(before)
        for env, old in before.items():
            if old.state != "success":
                now[env] = await self.deploys.status(repo, env, task.data["merge_sha"], merged_at)
        failed = [
            env for env, d in now.items()
            if d.state == "failure" and (before[env].state, before[env].deployment)
            != ("failure", d.deployment)
        ]  # fmt: skip
        states = {env: d.state for env, d in now.items()}
        if now == before:
            return states
        data = {"deploy": {env: d.model_dump(exclude_none=True) for env, d in now.items()}}
        issues = self.issues(task.repo)
        if all(d.state == "success" for d in now.values()):
            try:
                task = await self.tasks.move(task, T.DEPLOYED, data=data)
            except TaskConflict:
                return states
            links = ", ".join(d.link(env) for env, d in now.items())
            await issues.comment(task.issue_number, f"🚀 Deployed to {links}.")
            log.info("task #%s (%s) deployed to %s", task.issue_number, task.key, ", ".join(now))
            await self.sync_task(task)
            await self._sync_feature(task, finished=True)
            return states
        task = await self.tasks.update(task, data=data)
        for env in failed:
            await issues.comment(
                task.issue_number,
                f"❌ The deployment of this change to {now[env].link(env)} failed. The task "
                f"stays merged; it counts as deployed once a later deployment to `{env}` "
                "that includes it succeeds.",
            )
        await self.sync_task(task)
        return states

    async def _finish_gate(self, task: Task) -> None:
        """A merged PR's `sf/approvals` must not stay pending (`neutral` if the gate
        hadn't passed: the ruleset let it merge without the factory's approval)."""
        if task.pr is not None:
            await self._report_gate(task, await self.repos(task.repo).pull(task.pr), merged=True)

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
        stalled = task is not None and task.state == T.IN_REVIEW and task.data.get("stalled")
        if task is None or not (
            stalled or task.state in (T.BLOCKED_HUMAN, T.SPEC_CHANGE_REQUESTED)
        ):
            return {"ignored": "not a blocked task"}
        back = T(task.data.get("blocked_from", T.READY.value))
        if stalled:
            back = T.IN_REVIEW
        elif task.state == T.BLOCKED_HUMAN:
            task = await self.tasks.force(task, back)
        else:
            task = await self.tasks.move(task, T.READY)
        if back == T.IN_REVIEW and (number := task.pr):
            # More rounds: the open feedback on the head commit counts as new again.
            pending = task.data.get("pending_feedback")
            task = await self.tasks.update(
                task, data={"stalled": False, "rounds": 0, "pending_feedback": None}
            )
            if pending:
                repo = self.repos(task.repo)
                pr = await repo.pull(number)
                return await self._send_back(
                    task, pr, [pending], handled=[], replies=[],
                    policy=await self.planning.policy(task.repo), job=job,
                )  # fmt: skip
            await self.queue.enqueue(
                "pr.review", {"repo": task.repo, "number": number},
                key=f"pr.review:{task.repo}#{number}:retry-{job.id}",
            )  # fmt: skip
        await self.sync_task(task)
        await self.enqueue_schedule(task.repo, reason=f"retry-{p.get('event_id', time.time())}")
        return {"state": task.state.value}

    # ---- mirroring -------------------------------------------------------------------------

    async def sync_task(self, task: Task) -> None:
        issues = self.issues(task.repo)
        issue = await issues.get(task.issue_number)
        await issues.set_state_label(issue, task.state.label)
        if task.state in (T.BLOCKED_HUMAN, T.SPEC_CHANGE_REQUESTED) or task.data.get("stalled"):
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
            if live and all(delivered(t) for t in live):
                feature = await self.features.transition(
                    feature, FeatureState.VERIFYING,
                    reason=f"all {len(live)} tasks delivered (the verifier isn't built yet)",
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
