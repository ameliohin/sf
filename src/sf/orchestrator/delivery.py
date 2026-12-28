"""Delivery flow: from a ready task to a merged PR (ARCHITECTURE.md §4.3, §8.3).

The scheduler starts ready tasks while path locks and the parallelism limit allow;
the coder job implements one; SF commits through the API and opens the task PR.
The reviewer agent reviews every head commit; failed CI, its blocking findings and
people's change requests (on the task screen) send the task back to the coder, up to the
round limit. The gate (§6.1) decides on the head commit: `sf/gate` reports it, and once
it passes and CI is green SF merges, pinned to that commit. A merged task unblocks the
tasks that depended on it. If the change reaches packages the repo's CD deploys, the
task is `deployed` once every one of their environments has it; otherwise merged is final.

Tasks live in the factory (`F-<n>/T<k>`). People review the code on the task screen; the
PR only carries the change, and GitHub runs CI on it.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import httpx
from psycopg.types.json import Jsonb

from sf.db import Pool
from sf.gate.evaluator import AGENT, Verdict
from sf.gate.keeper import AgentReview, Gatekeeper
from sf.gate.store import Item, SnapshotStore, Thread, ThreadStore
from sf.github.errors import GitHubError
from sf.github.repo import FileChange, Repo
from sf.jobs.queue import Job, JobQueue, JobStatus
from sf.models.plan import PlannedTask, TaskPlan
from sf.orchestrator.feature import PLANNING, FeatureState, FeatureStore
from sf.orchestrator.notes import NoteStore
from sf.orchestrator.planning import PlanningFlow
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
from sf.pipelines.delivery.reviewer import (
    OpenFinding,
    Reviewer,
    ReviewResult,
    render_feedback,
    render_review,
)
from sf.pipelines.planning.plan_md import parse_plan
from sf.repo.graph import shown
from sf.repo.paths import overlap
from sf.supersede import Supersession, breaking, gate_reasons, merge, withdraw

log = logging.getLogger(__name__)

T = TaskState
JOB_TRAILER = "Sf-Job"  # in commit messages: finds the commit a retried job already made
CI_FAILED = frozenset({"failure", "timed_out", "startup_failure", "action_required"})
CI_LOG_LINES = 80
_LOG_STAMP = re.compile(r"^\d{4}-\d\d-\d\dT[\d:.]+Z ")
REVIEW_CHECK = "sf/review"  # the reviewer agent's verdict on a head commit, shown on GitHub


def ci_state(runs: list[dict[str, Any]]) -> str:
    """CI on a head commit, from its check runs (SF's own `sf/*` checks aside):
    `none`, `pending`, `failed` or `passed`."""
    runs = [r for r in runs if not r["name"].startswith("sf/")]
    if not runs:
        return "none"
    if any(r.get("status") != "completed" for r in runs):
        return "pending"
    ok = ("success", "neutral", "skipped")
    return "passed" if all(r.get("conclusion") in ok for r in runs) else "failed"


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

    async def latest(self, task: Task) -> dict[str, Any] | None:
        """The task's last coder run that committed."""
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT * FROM task_runs WHERE repo = %s AND feature = %s AND key = %s"
                " AND commit_sha IS NOT NULL ORDER BY id DESC LIMIT 1",
                (task.repo, task.feature, task.key),
            )
            return await cur.fetchone()


def deploys(task: Task) -> dict[str, EnvDeploy]:
    """The task's deploy targets and where each stands ({} when no CD applies)."""
    return {env: EnvDeploy.model_validate(d) for env, d in task.data.get("deploy", {}).items()}


REVIEW_JOBS_PER_HEAD = 3  # review jobs for one head commit, retries of each aside


def delivered(task: Task) -> bool:
    """Finished: deployed, or merged when no CD applies to it."""
    if task.state == T.DEPLOYED:
        return True
    return task.state == T.MERGED and all(d.state == "success" for d in deploys(task).values())


def render_task_pr_body(task: Task, planned: PlannedTask, result: CodeResult) -> str:
    tests = result.tests
    if tests.skipped:
        ran = f"none ({tests.skipped})"
    else:
        ran = f"`{shown(tests.command)}` passed in the sandbox"
    files = "\n".join(f"- `{f}`" for f in result.changed)
    tries = f"{result.attempts} attempt{'s' if result.attempts > 1 else ''}"
    within = (
        "within the task's allowed paths" if not result.supersedes
        else "within the task's allowed paths, and the tests of superseded criteria"
    )  # fmt: skip
    superseded = "".join(
        f"- {s.label()}: {s.why or 'see the spec'}"
        f"{' (' + ', '.join(f'`{f}`' for f in s.files) + ')' if s.files else ''}\n"
        for s in result.supersedes
    )
    return (
        f"Task {task.ref}: {task.title}\n\n"
        f"> {result.summary}\n\n"
        f"**Changed files** ({within} "
        f"{', '.join(f'`{t}`' for t in planned.touches)}):\n{files}\n\n"
        + (
            f"**Supersedes** earlier features' acceptance criteria (a newer feature wins):\n"
            f"{superseded}\n"
            if superseded
            else ""
        )
        + f"**Tests:** {ran}\n\n"
        "Review this change on the task's screen in the factory, not here: SF merges it "
        "when the gate passes and CI is green. Merging marks the task done and starts the "
        "tasks that depend on it.\n\n"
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
        notes: NoteStore,
        repos: Callable[[str], Repo],
        *,
        planning: PlanningFlow,
        gatekeeper: Gatekeeper | None = None,
        threads: ThreadStore | None = None,
        snapshots: SnapshotStore | None = None,
        coder: Coder | None = None,
        reviewer: Reviewer | None = None,
        deploys: DeployTracker | None = None,
        max_parallel: int | Callable[[], int] = 1,
        max_task_attempts: int = 3,
    ) -> None:
        self.features = features
        self.tasks = tasks
        self.runs = runs
        self.queue = queue
        self.notes = notes
        self.repos = repos
        self.planning = planning
        self.gatekeeper = gatekeeper
        self.threads = threads
        self.snapshots = snapshots
        self.coder = coder
        self.reviewer = reviewer
        self.deploys = deploys
        self._max_parallel = max_parallel
        self.max_task_attempts = max_task_attempts
        self._plans: dict[tuple[str, int, str], TaskPlan] = {}
        self._scheduling = asyncio.Lock()  # one scheduler pass at a time: no double-booked slot
        self._turns: dict[str, int] = {}  # repo → when it last started a task (a counter)

    @property
    def max_parallel(self) -> int:
        """Coder runs at the same time: a callable reads the factory settings in force."""
        limit = self._max_parallel
        return limit() if callable(limit) else limit

    # ---- scheduling --------------------------------------------------------------------

    async def schedule(self, job: Job) -> dict[str, Any]:
        """`task.schedule`: start ready tasks while path locks and limits allow.

        The parallel limit is for the whole factory (§8.6): it protects the agents' quota,
        so every repo's ready tasks compete for it. The repo with the fewest busy tasks
        goes first; between equals, the one that started a task longest ago. Within a
        repo, the oldest ready task. So one busy repo can't starve another.
        Path locks hold within a repo only. The job's own repo also gets its PRs under
        review and its deployments re-checked."""
        repo = job.payload["repo"]
        reason = str(job.key or job.id)
        for t in await self.tasks.in_states(repo, {T.IN_REVIEW}):  # in case an event was missed
            if t.pr:
                await self.queue.enqueue(
                    "pr.review", {"repo": repo, "number": t.pr},
                    key=f"pr.review:{repo}#{t.pr}:{reason}",
                )  # fmt: skip
        if any(not delivered(t) for t in await self.tasks.in_states(repo, {T.MERGED})):
            await self.enqueue_deployments(repo, reason=reason)
        async with self._scheduling:
            return await self._start_ready()

    async def _start_ready(self) -> dict[str, Any]:
        busy = await self.tasks.in_states(None, set(BUSY))
        locks = [(t, await self._planned(t)) for t in busy]
        load: dict[str, int] = {}
        for t in busy:
            load[t.repo] = load.get(t.repo, 0) + 1
        queues: dict[str, list[Task]] = {}
        for t in await self.tasks.in_states(None, {T.READY}):
            queues.setdefault(t.repo, []).append(t)
        started: list[str] = []
        waiting: dict[str, str] = {}
        while queues:
            repo = min(queues, key=lambda r: (load.get(r, 0), self._turns.get(r, -1), r))
            task = queues[repo].pop(0)
            if not queues[repo]:
                del queues[repo]
            if len(locks) >= self.max_parallel:
                waiting[task.ref] = "parallel limit"
                continue
            why = await self._why_not(task, locks)
            if why:
                if why != "-":
                    waiting[task.ref] = why
                continue
            task = await self.tasks.move(task, T.IN_PROGRESS, attempts=task.attempts + 1)
            await self.queue.enqueue(
                "task.code",
                task.job_payload,
                key=f"task.code:{task.repo}:{task.ref}:{task.attempts}",
                max_attempts=2,
            )
            log.info("task %s of %s started", task.ref, task.repo)
            locks.append((task, await self._planned(task)))
            load[repo] = load.get(repo, 0) + 1
            self._turns[repo] = max(self._turns.values(), default=0) + 1
            started.append(task.ref)
        return {"started": started, "waiting": waiting}

    async def _why_not(self, task: Task, locks: list[tuple[Task, PlannedTask]]) -> str | None:
        """Why a ready task can't start now; "-" when its feature isn't delivering at all."""
        feature = await self.features.get(task.repo, task.feature)
        if feature is None or feature.state != FeatureState.IN_DELIVERY:
            return "-"
        if feature.paused_at:
            return "feature paused"
        policy = await self.planning.policy(task.repo)
        if feature.cost_usd >= Decimal(str(policy.limits.budget_usd_per_feature)):
            return "feature budget used up"
        if self.planning.ledger is not None and (
            held := await self.planning.ledger.over_daily_budget(
                task.repo, policy.limits.budget_usd_per_day
            )
        ):
            return held
        waiting = [t.key for t in await self.tasks.for_feature(task.repo, task.feature)
                   if t.state == T.SPEC_CHANGE_REQUESTED]  # fmt: skip
        if waiting:
            return f"waits for the spec change {', '.join(waiting)} asked for"
        planned = await self._planned(task)
        held = [t.ref for t, p in locks
                if t.repo == task.repo and overlap(p.touches, planned.touches)]  # fmt: skip
        return f"paths locked by {', '.join(held)}" if held else None

    async def enqueue_schedule(self, repo: str, *, reason: str) -> None:
        await self.queue.enqueue(
            "task.schedule", {"repo": repo}, key=f"task.schedule:{repo}:{reason}", priority=1
        )

    # ---- coding ------------------------------------------------------------------------

    async def code(self, job: Job) -> dict[str, Any]:
        """`task.code`: implement the task, commit it and open (or update) its PR."""
        assert self.coder is not None, "no coder configured"
        p = job.payload
        task = await self.tasks.get(p["repo"], p["feature"], p["key"])
        if task is None or task.state != T.IN_PROGRESS:
            return {"ignored": f"not in progress ({task.state if task else 'untracked'})"}
        feature = await self.features.get(task.repo, task.feature)
        assert feature is not None
        repo = self.repos(task.repo)
        planned = await self._planned(task)
        branch = task.branch or f"sf/task-{task.feature}-{task.key.lower()}"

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
                recorded=[Supersession.model_validate(s)
                          for s in task.data.get("supersedes") or []],
            )  # fmt: skip
            task = await self.tasks.update(task, cost_usd=result.cost_usd)
            await self.features.add_cost(feature, result.cost_usd)
            if result.status == "done":
                if result.supersedes or result.withdrawn:
                    task = await self._superseded(task, result, job.id)
                files: dict[str, FileChange | None] = dict(result.files)
                message = (
                    f"{result.commit_message}\n\n{result.summary}\n\n"
                    f"Task {task.ref}\n"
                    f"{JOB_TRAILER}: {job.id}"
                )
                try:
                    commit = await repo.commit_files(
                        branch, parent=result.base_sha, files=files, message=message
                    )
                except GitHubError as exc:
                    # GitHub doesn't always say why ("Resource not accessible by
                    # integration"): a commit with workflow files is refused for them.
                    workflows = any(f.startswith(".github/workflows/") for f in files)
                    if exc.status not in (403, 404, 422) or not (
                        workflows or "workflow" in str(exc).lower()
                    ):
                        raise
                    # GitHub refuses workflow files from an App without that permission.
                    result = result.model_copy(update={"status": "blocked", "notes": (
                        f"GitHub refused the commit: the App may not change "
                        f".github/workflows/ ({exc}). Give the GitHub App the Workflows "
                        "permission (read and write) in its settings and accept it on the "
                        "installation, then press **Retry**.")})  # fmt: skip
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
                title=f"{planned.title} ({task.ref})",
                body=render_task_pr_body(task, planned, result),
            )
        rework, replies = bool(task.data.get("feedback")), task.data.get("reply_to") or []
        task = await self.tasks.move(
            task, T.IN_REVIEW, pr=pr["number"], branch=branch,
            data={"feedback": None, "reply_to": []},
        )  # fmt: skip
        summary = f": {result.summary}" if result and result.summary else "."
        if rework:
            await self.notes.post(
                task.repo, task.feature, f"Pushed `{commit[:7]}` to {task.key}{summary}",
                task_key=task.key, marker=f"task-fix:{task.repo}:{task.ref}:{job.id}",
            )  # fmt: skip
            if self.threads is not None:
                item = self.item(task)
                open_ids = {t.root.id for t in await self.threads.open_threads(item)}
                for thread in replies:
                    if thread in open_ids:
                        await self.threads.comment(
                            item, f"Addressed in `{commit[:7]}`.", subject=commit, author=None,
                            parent=thread,
                        )  # fmt: skip
        else:
            await self.notes.post(
                task.repo, task.feature,
                f"{task.key} is implemented in [PR #{pr['number']}]({pr.get('html_url', '')})"
                f"{summary}",
                task_key=task.key, marker=f"task-pr:{task.repo}:{task.ref}:{job.id}",
            )  # fmt: skip
        if self.reviewer is not None:
            await self.queue.enqueue(
                "task.review", {"repo": task.repo, "number": pr["number"], "sha": commit},
                key=f"task.review:{task.repo}#{pr['number']}:{commit}", max_attempts=2,
            )  # fmt: skip
        return {"state": task.state.value, "pr": pr["number"], "commit": commit}

    async def _stuck_findings(self, task: Task) -> list[str]:
        """The reviewer's blocking findings still open, each with how many fixes it has
        survived: what a person looks at when a task reaches the round limit."""
        if self.threads is None:
            return []
        lines = []
        for t in await self.threads.open_threads(self.item(task)):
            if t.root.author is not None or not t.root.body.startswith("**blocking**"):
                continue
            fixes = len(
                {
                    c.subject
                    for c in t.replies  # commits it survived
                    if c.author is None and c.body.startswith("Still open")
                }
            )
            body = " ".join(t.root.body.removeprefix("**blocking**:").split())
            short = body if len(body) <= 160 else body[:157] + "…"
            when = t.root.created_at.strftime("%Y-%m-%d %H:%M UTC")
            lines.append(f"`{t.root.anchor or 'the change'}`: {short} (raised {when}"
                         + (f", still open after {fixes} fix{'es' if fixes != 1 else ''})"
                            if fixes else ")"))  # fmt: skip
        return lines

    async def _post_findings(
        self, item: Item, sha: str, result: ReviewResult, earlier: list[Thread]
    ) -> None:
        """The review on the task screen (7.3): an earlier finding fixed by this commit
        is resolved with a reply, one still open gets a reply in its thread, and only new
        findings start threads. A new finding at the line of an open one of the reviewer's
        goes into that thread too, so it never comes back as a near-copy."""
        assert self.threads is not None
        short = sha[:7]
        statuses = {p.id: p for p in result.previous}
        for t in earlier:
            status = statuses.get(t.root.id)
            if status is None:
                continue
            note = f": {status.note.strip()}" if status.note.strip() else "."
            if status.status == "fixed":
                await self.threads.comment(item, f"Fixed in `{short}`{note}", subject=sha,
                                           author=None, parent=t.root.id)  # fmt: skip
                await self.threads.set_resolved(item, t.root.id, by="code reviewer")
            else:
                await self.threads.comment(item, f"Still open on `{short}`{note}",
                                           subject=sha, author=None, parent=t.root.id)  # fmt: skip
        still = {
            t.root.anchor: t
            for t in earlier
            if statuses.get(t.root.id) is None or statuses[t.root.id].status == "open"
        }
        ours = [t.root for t in await self.threads.threads(item) if t.root.author is None]
        known = {(c.subject, c.anchor, c.body) for c in ours}
        for f in result.findings:
            anchor = f"{f.path}:{f.line}" if f.path else ""
            body = f"**{f.severity}**: {f.body.strip()}"
            if (sha, anchor, body) in known:
                continue
            if anchor and anchor in still:
                await self.threads.comment(item, f"Still open on `{short}`: {f.body.strip()}",
                                           subject=sha, author=None,
                                           parent=still[anchor].root.id)  # fmt: skip
                continue
            await self.threads.comment(item, body, subject=sha, author=None, anchor=anchor)

    async def _superseded(self, task: Task, result: CodeResult, job_id: int) -> Task:
        """Record the earlier criteria the change supersedes, drop the ones the coder
        withdrew (7.4), and say so on the feature."""
        known = {(s["earlier"], s["by"]) for s in task.data.get("supersedes") or []}
        kept, removed = withdraw(task.data.get("supersedes") or [], result.withdrawn)
        at = datetime.now(UTC).isoformat()
        task = await self.tasks.update(task, data={
            "supersedes": merge(kept, result.supersedes),
            "withdrawn_supersedes": [*(task.data.get("withdrawn_supersedes") or []),
                                     *({**s, "at": at, "job": job_id} for s in removed)],
        })  # fmt: skip
        if removed:
            await self.notes.post(
                task.repo, task.feature,
                f"{task.key} no longer supersedes "
                + ", ".join(f"**{s['earlier']}**" for s in removed)
                + ": the coder withdrew it after review and restored the earlier test.",
                kind="info", task_key=task.key,
                marker=f"supersede-withdrawn:{task.repo}:{task.ref}:{job_id}",
            )  # fmt: skip
        new = [s for s in result.supersedes if (s.earlier, s.by) not in known]
        if new:
            lines = "\n".join(
                f"- **{s.earlier}** by {s.by}: {s.why or 'see the spec'}"
                f"{' (' + ', '.join(f'`{f}`' for f in s.files) + ')' if s.files else ''}"
                for s in new
            )
            await self.notes.post(
                task.repo, task.feature,
                f"{task.key} supersedes earlier features' acceptance criteria: a newer feature "
                f"wins, so the coder updated their tests.\n\n{lines}\n\nThe review agent "
                "checks each one; see them on the task's screen.",
                kind="info", task_key=task.key,
            )  # fmt: skip
        return task

    async def _not_done(self, task: Task, result: CodeResult) -> dict[str, Any]:
        if result.status == "spec_problem":
            feature = await self.features.get(task.repo, task.feature)
            sha = (feature.data.get("spec_approved") or {}).get("merge_sha") if feature else None
            task = await self.tasks.move(
                task, T.SPEC_CHANGE_REQUESTED,
                data={"spec_problem": result.notes, "spec_problem_sha": sha},
            )  # fmt: skip
            quoted = "\n".join(f"> {line}" for line in result.notes.splitlines())
            await self.notes.post(
                task.repo, task.feature,
                f"The coder found a problem with the spec while working on {task.key}:\n\n"
                f"{quoted}\n\nThe feature's other tasks don't start until it's settled. "
                "**Change the spec** on the feature page has the problem filled in (with any "
                "other task's), and once the new plan is applied the task starts again. Or press "
                "**Retry** if the spec is right as it is.",
                kind="question", task_key=task.key,
            )  # fmt: skip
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
            await self.notes.post(
                task.repo, task.feature,
                f"The coder couldn't finish {task.key} in {result.attempts} attempts "
                f"(${result.cost_usd:.2f}):\n\n{why}\n\nClarify the task or the code, then "
                "press **Retry**.",
                kind="question", task_key=task.key,
            )  # fmt: skip
        await self.enqueue_schedule(task.repo, reason=f"freed-{task.ref}-{time.time():.0f}")
        return {
            "state": task.state.value,
            "status": result.status,
            "cost_usd": float(result.cost_usd),
        }

    async def gave_up(self, job: Job, error: str) -> None:
        """A `task.code` job out of attempts: the task stops for a person instead of
        staying in progress with nothing working on it."""
        p = job.payload
        task = await self.tasks.get(p["repo"], p["feature"], p["key"])
        if task is None or task.state != T.IN_PROGRESS:
            return
        last = next((ln.strip() for ln in reversed(error.strip().splitlines()) if ln.strip()),
                    "unknown error")  # fmt: skip
        why = (f"The factory failed while working on {task.key} and gave up after "
               f"{job.attempts} tries: `{last[:300]}`")  # fmt: skip
        back = T.IN_REVIEW if task.pr else T.READY
        task = await self.tasks.move(
            task, T.BLOCKED_HUMAN,
            data={"blocked_from": back.value, "blocked": why,
                  "pending_feedback": task.data.get("feedback")},
        )  # fmt: skip
        await self.notes.post(
            task.repo, task.feature,
            f"{why}\n\nThe Activity page has the whole error. Fix the cause, then press "
            "**Retry**.",
            kind="question", task_key=task.key, marker=f"gave-up:{task.repo}:{task.ref}:{job.id}",
        )  # fmt: skip
        await self.enqueue_schedule(task.repo, reason=f"freed-{task.ref}-{job.id}")

    async def _commit_of_job(self, repo: Repo, branch: str, job_id: int) -> str | None:
        head = await repo.branch_sha(branch)
        if head is None:
            return None
        commit = (await repo.gh.get(f"{repo.base}/git/commits/{head}")).data
        return head if f"{JOB_TRAILER}: {job_id}" in commit.get("message", "") else None

    # ---- task PRs ----------------------------------------------------------------------

    async def owns_pr(self, repo: str, pr: int) -> bool:
        return await self.tasks.by_pr(repo, pr) is not None

    def item(self, task: Task) -> Item:
        return Item(repo=task.repo, gate="code", feature=task.feature, task_key=task.key)

    async def pr_review(self, job: Job) -> dict[str, Any]:
        """`pr.review` on a task PR: reconcile it with everything that happened.

        Level-triggered, so any event (a push, an approval, CI finishing, the scheduler's
        re-check) can run it:
        1. The task screen's snapshot of the head commit (files, CI) is refreshed.
        2. New feedback (failed CI, the reviewer agent's blocking findings, a person's
           change request) sends the task back to the coder, all in one round. After
           `max_review_rounds` rounds the factory stops and asks a human.
        3. A head commit the reviewer agent hasn't seen gets reviewed.
        4. The gate decides on the head commit (`sf/gate`); when it passes and CI is
           green, SF merges, pinned to that commit (§6.1).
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
        runs = await repo.all_check_runs(head)
        files = await repo.pull_files(pr["number"])
        if self.snapshots is not None:
            await self.snapshots.save(task.repo, pr["number"], head, files=files, checks=[
                {"name": r["name"], "status": r.get("status"), "conclusion": r.get("conclusion"),
                 "url": r.get("html_url") or r.get("details_url")} for r in runs
            ])  # fmt: skip
        if task.data.get("head") != head:
            task = await self.tasks.update(task, data={"head": head})

        if not task.data.get("stalled"):
            parts, handled, replies = await self._new_feedback(task, repo, pr, runs)
            if parts:
                return await self._send_back(
                    task, pr, parts, handled=handled, replies=replies, policy=policy, job=job
                )

        review = task.data.get("review") or {}
        if self.reviewer is not None and review.get("sha") != head:
            await self._enqueue_review(task, pr["number"], head)

        verdict = await self.verdict(task, pr, files)
        if verdict is None:
            return {"gate": "unchecked"}
        await self.tasks.update(task, data={"gate": {
            "sha": head, "approved": verdict.approved, "title": verdict.title(),
            "summary": verdict.summary(), "waiting": [r.label for r in verdict.waiting],
            "changes_requested": verdict.changes_requested,
        }})  # fmt: skip
        result: dict[str, Any] = {"gate": verdict.title()}
        ci = ci_state(runs)
        if not verdict.approved:
            await self._report(task, head, verdict)
            return result
        if ci in ("pending", "failed"):
            await self._report(task, head, verdict)
            return result | {"waiting": f"CI {ci}"}
        assert self.gatekeeper is not None
        outcome = await self.gatekeeper.merge(
            task.repo, pr, verdict, kind="task", feature=task.feature, task_key=task.key,
            url=self.page_url(task),
        )  # fmt: skip
        if not outcome.merged:
            await self.tasks.update(task, data={"merge": outcome.blocked or outcome.error})
            return result | {"waiting": outcome.blocked or outcome.error}
        approvers = sorted({r.approved_by for r in verdict.requirements
                            if r.approved_by and r.approved_by != AGENT})  # fmt: skip
        done = await self._merged(task, merge_sha=outcome.merge_sha)
        return result | {"merged": True, "approvers": approvers} | done

    def page_url(self, task: Task) -> str | None:
        ui = self.planning.ui_url
        return f"{ui.rstrip('/')}/features/{task.feature}/tasks/{task.key}" if ui else None

    def _agent_review(self, task: Task, head: str) -> AgentReview:
        review = task.data.get("review") or {}
        if self.reviewer is None:
            return "none"  # no reviewer agent: people review every change
        if review.get("sha") == head and review.get("verdict") == "approve":
            return "approved"
        if task.data.get("stalled"):
            return "exhausted"
        if review.get("sha") == head:
            return "changes_requested"
        return "pending"

    async def verdict(
        self, task: Task, pr: dict[str, Any], files: list[dict[str, Any]] | None = None
    ) -> Verdict | None:
        if self.gatekeeper is None:
            return None
        feature = await self.features.get(task.repo, task.feature)
        assert feature is not None
        planned = await self._planned(task)
        if files is None:
            files = await self.repos(task.repo).pull_files(pr["number"])
        verdict, _ = await self.gatekeeper.code_verdict(
            self.item(task), head_sha=pr["head"]["sha"], feature_owner=feature.owner,
            author=None, packages=[planned.package], files=files,
            agent=self._agent_review(task, pr["head"]["sha"]),
            human_reasons=gate_reasons(task.data, pr["head"]["sha"]),
        )  # fmt: skip
        return verdict

    async def _report(
        self, task: Task, sha: str, verdict: Verdict, *, merged: bool = False
    ) -> None:
        if self.gatekeeper is not None:
            await self.gatekeeper.report(task.repo, sha, verdict, merged=merged,
                                         url=self.page_url(task))  # fmt: skip

    async def _report_gate(self, task: Task, pr: dict[str, Any], *, merged: bool = False) -> None:
        verdict = await self.verdict(task, pr)
        if verdict is not None:
            await self._report(task, pr["head"]["sha"], verdict, merged=merged)

    # ---- the review loop ----------------------------------------------------------------

    async def _new_feedback(
        self, task: Task, repo: Repo, pr: dict[str, Any], all_runs: list[dict[str, Any]]
    ) -> tuple[list[str], list[str], list[int]]:
        """Feedback on the head commit not yet sent to the coder: (texts, keys that
        mark it handled, review thread ids to answer once it's addressed)."""
        head = pr["head"]["sha"]
        handled = set(task.data.get("handled") or [])
        parts, keys, replies = [], [], []

        if f"ci:{head}" not in handled:
            runs = [r for r in all_runs if not r["name"].startswith("sf/")]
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

        if self.gatekeeper is not None:
            # People's change requests on the head commit, with every open thread.
            requests = [a for a in await self.gatekeeper.approvals.for_item(self.item(task))
                        if a.subject == head and a.verdict == "request_changes"
                        and a.username != AGENT and f"human:{a.id}" not in handled]  # fmt: skip
            if requests:
                threads = await self.threads.open_threads(self.item(task)) if self.threads else []
                for a in requests:
                    parts.append(f"{a.username} requested changes:\n{a.body}".strip())
                    keys.append(f"human:{a.id}")
                for t in threads:
                    said = " / ".join(f"{c.author or 'agent'}: {c.body}"
                                      for c in [t.root, *t.replies])  # fmt: skip
                    parts.append(f"- {t.root.anchor or 'general'}: {said}")
                    replies.append(t.root.id)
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
        if task.data.get("stalled"):
            stop = (
                f"{task.key} is still not passing after {limit} rounds ({reasons}). The factory "
                "stops here: fix the branch yourself, approve the change as it is on the task "
                "screen (your approval stands in for the code reviewer's), or press **Retry** "
                f"on {task.ref} for {limit} more rounds."
            )
            if stuck := await self._stuck_findings(task):
                stop += "\n\nWhat the coder and the reviewer didn't settle:\n" + "\n".join(
                    f"- {line}" for line in stuck
                )
                # For the inbox and the step line: why it needs a person (7.7).
                task = await self.tasks.update(task, data={"stuck_on": stuck})
            await self.notes.post(
                task.repo, task.feature, stop, kind="question", task_key=task.key,
                details=("Open feedback", feedback),
            )  # fmt: skip
            await self._report_gate(task, pr)
            return {"stalled": True, "rounds": rounds - 1}
        await self.queue.enqueue(
            "task.code", task.job_payload,
            key=f"task.code:{task.repo}:{task.ref}:fix-{job.id}", max_attempts=2,
        )  # fmt: skip
        await self.notes.post(
            task.repo, task.feature,
            f"{task.key} goes back to the coder ({reasons}), round {rounds} of {limit}.",
            task_key=task.key, details=("Feedback", feedback),
            marker=f"task-back:{task.repo}:{task.ref}:{job.id}",
        )  # fmt: skip
        return {"state": task.state.value, "round": rounds, "because": handled}

    async def _enqueue_review(self, task: Task, number: int, head: str) -> None:
        """Have the reviewer agent review this head commit, unless a job for it is queued or
        running. A job that finished without reviewing it (GitHub still showed the previous
        head for a moment after SF pushed, or the agent failed) gets a successor, up to
        `REVIEW_JOBS_PER_HEAD` in all: a review is never lost to a reused job key."""
        base = f"task.review:{task.repo}#{number}:{head}"
        for n in range(REVIEW_JOBS_PER_HEAD):
            key = base if n == 0 else f"{base}:again-{n}"
            earlier = await self.queue.by_key(key)
            if earlier is None or earlier.status in (JobStatus.QUEUED, JobStatus.RUNNING):
                await self.queue.enqueue(
                    "task.review", {"repo": task.repo, "number": number, "sha": head},
                    key=key, max_attempts=2,
                )  # fmt: skip
                if n and earlier is None:
                    log.info("%s: %s not reviewed yet, review job %d queued", task.ref,
                             head[:12], n + 1)  # fmt: skip
                return
        log.warning("%s: %d review jobs for %s finished without a review; not queuing more",
                    task.ref, REVIEW_JOBS_PER_HEAD, head[:12])  # fmt: skip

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
            # Also when GitHub doesn't show SF's push yet: the next gate check queues
            # another review job for the commit (`_enqueue_review`).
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
        item = self.item(task)
        # The reviewer's own open findings from earlier commits (7.3): it says which are
        # fixed, so they stay one thread each instead of coming back as near-copies.
        found = await self.threads.open_threads(item) if self.threads else []
        earlier = [t for t in found if t.root.author is None and t.root.subject != sha]
        last = await self.runs.latest(task) if earlier else None
        result = await self.reviewer.review(
            task.repo, feature=task.feature, task=planned, spec_path=spec_path,
            spec_text=spec[0] if spec else "", branch=pr["head"]["ref"], head_sha=sha,
            files=await repo.pull_files(pr["number"]),
            supersedes=[Supersession.model_validate(s)
                        for s in task.data.get("supersedes") or []],
            previous=[OpenFinding(id=t.root.id, anchor=t.root.anchor, body=t.root.body,
                                  blocking=t.root.body.startswith("**blocking**"))
                      for t in earlier],
            answer=(last or {}).get("summary") or "",
        )  # fmt: skip
        if result is None:
            return {"ignored": "the branch moved on during the review"}
        await self.features.add_cost(feature, result.cost_usd)
        if self.threads is not None:
            await self._post_findings(item, sha, result, earlier)
        if self.gatekeeper is not None:
            await self.gatekeeper.approvals.record(
                item, subject=sha, username=AGENT,
                verdict="approve" if result.verdict == "approve" else "request_changes",
                body=render_review(result, marker=""),
            )  # fmt: skip
        blocking = len(result.blocking) + len(result.still_open)
        await repo.report_check_run(
            name=REVIEW_CHECK, sha=sha,
            conclusion="success" if result.verdict == "approve" else "failure",
            title="No blocking issues" if not blocking else
            f"{blocking} blocking issue{'s' if blocking > 1 else ''}",
            summary=result.summary + "".join(
                f"\n- **{f.severity}** `{f.path}:{f.line}`: {f.body.strip()}"
                for f in result.findings
            ) + "".join(f"\n- still open from an earlier round: `{o.anchor}`"
                        for o in result.still_open),
        )  # fmt: skip
        await self.tasks.update(
            task, cost_usd=result.cost_usd,
            data={"review": {
                "sha": sha, "verdict": result.verdict, "blocking": blocking,
                "findings": len(result.findings), "cost_usd": float(result.cost_usd),
                "feedback": render_feedback(result) if blocking else None,
                "supersessions": [i.model_dump() for i in result.supersessions],
            }},
        )  # fmt: skip
        reported = [Supersession.model_validate(s) for s in task.data.get("supersedes") or []]
        if risky := breaking(reported, result.supersessions):
            await self.notes.post(
                task.repo, task.feature,
                f"{task.key} supersedes earlier criteria in a way that can break an existing "
                "feature, so a person must approve it before SF merges:\n\n"
                + "\n".join(f"- **{s.earlier}** by {s.by}: {why}" for s, why in risky)
                + "\n\nApprove it on the task's screen if that's intended, or request "
                "changes.",
                kind="warning", task_key=task.key,
                marker=f"supersede-breaking:{task.repo}:{task.ref}:{sha}",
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
            await self.notes.post(
                task.repo, task.feature,
                f"PR #{task.pr} of {task.key} was closed without merging. Press **Retry** to "
                "have the task implemented again from scratch, or cancel the feature.",
                kind="question", task_key=task.key,
            )  # fmt: skip
            return {"state": task.state.value}

        assert task.pr is not None
        merge_sha = (await self.repos(task.repo).pull(task.pr)).get("merge_commit_sha")
        if (
            self.gatekeeper
            and merge_sha
            and not await self.gatekeeper.merges.by_merge_sha(task.repo, merge_sha)
        ):
            await self.notes.post(
                task.repo, task.feature,
                f"PR #{task.pr} of {task.key} was merged outside the factory's merge path. The "
                "task counts as merged; the merge isn't in the merge log.",
                kind="warning", task_key=task.key,
            )  # fmt: skip
        return await self._merged(task, merge_sha=merge_sha)

    async def _merged(self, task: Task, *, merge_sha: str | None) -> dict[str, Any]:
        """The task's PR is in `main`: done, and its dependents may start."""
        assert task.pr is not None
        pr = await self.repos(task.repo).pull(task.pr)
        merge_sha = merge_sha or pr.get("merge_commit_sha")
        merged_at = pr.get("merged_at") or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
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
        if all(d.state == "success" for d in now.values()):
            try:
                task = await self.tasks.move(task, T.DEPLOYED, data=data)
            except TaskConflict:
                return states
            links = ", ".join(d.link(env) for env, d in now.items())
            await self.notes.post(
                task.repo, task.feature, f"{task.key} is deployed to {links}.",
                kind="success", task_key=task.key, marker=f"deployed:{task.repo}:{task.ref}",
            )  # fmt: skip
            log.info("task %s deployed to %s", task.ref, ", ".join(now))
            await self._sync_feature(task, finished=True)
            return states
        task = await self.tasks.update(task, data=data)
        for env in failed:
            await self.notes.post(
                task.repo, task.feature,
                f"The deployment of {task.key} to {now[env].link(env)} failed. The task stays "
                f"merged; it counts as deployed once a later deployment to `{env}` that includes "
                "it succeeds.",
                kind="warning", task_key=task.key,
                marker=f"deploy-failed:{task.repo}:{task.ref}:{env}:{now[env].deployment}",
            )  # fmt: skip
        return states

    async def _finish_gate(self, task: Task) -> None:
        """A merged PR's `sf/gate` must not stay pending (`neutral` if the gate
        hadn't passed: the ruleset let it merge without the factory's approval)."""
        if task.pr is not None:
            await self._report_gate(task, await self.repos(task.repo).pull(task.pr), merged=True)

    async def _unblock(self, done: Task) -> list[str]:
        siblings = await self.tasks.for_feature(done.repo, done.feature)
        state = {t.key: t.state for t in siblings}
        out = []
        for task in siblings:
            if task.state != T.BLOCKED:
                continue
            planned = await self._planned(task)
            if all(state.get(d) in DONE for d in planned.depends_on):
                task = await self.tasks.move(task, T.READY)
                out.append(task.key)
        return out

    async def retry(self, job: Job) -> dict[str, Any]:
        """The task's Retry button: back to where it was blocked."""
        p = job.payload
        task = await self.tasks.get(p["repo"], p["feature"], p["key"])
        stalled = task is not None and task.state == T.IN_REVIEW and task.data.get("stalled")
        if task is None or not (
            stalled or task.state in (T.BLOCKED_HUMAN, T.SPEC_CHANGE_REQUESTED)
        ):
            return {"ignored": "not a blocked task"}
        feature = await self.features.get(task.repo, task.feature)
        if feature is not None and feature.state in PLANNING:
            # A re-plan is open: the task waits for the new plan, which may change it.
            return {"ignored": f"feature is {feature.state}"}
        if allow := [g for g in p.get("allow") or []
                     if g not in (task.data.get("allowed_extra") or [])]:  # fmt: skip
            task = await self.tasks.update(
                task, data={"allowed_extra": [*(task.data.get("allowed_extra") or []), *allow]}
            )
            await self.notes.post(
                task.repo, task.feature,
                f"{p.get('actor') or 'A person'} allowed {task.key} to change "
                + ", ".join(f"`{g}`" for g in allow) + " as well, on top of the plan's paths.",
                task_key=task.key, marker=f"task-allow:{task.repo}:{task.ref}:{job.id}",
            )  # fmt: skip
        back = T(task.data.get("blocked_from", T.READY.value))
        if stalled:
            back = T.IN_REVIEW
        elif task.state == T.BLOCKED_HUMAN:
            task = await self.tasks.force(task, back)
        else:
            task = await self.tasks.move(
                task, T.READY, data={"spec_problem": None, "spec_problem_sha": None}
            )
        if back == T.IN_REVIEW and (number := task.pr):
            # More rounds: the open feedback on the head commit counts as new again.
            pending = task.data.get("pending_feedback")
            task = await self.tasks.update(
                task,
                data={"stalled": False, "rounds": 0, "pending_feedback": None, "stuck_on": None},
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
        await self.enqueue_schedule(task.repo, reason=f"retry-{job.id}")
        return {"state": task.state.value}

    # ---- the feature ---------------------------------------------------------------------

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
                    reason=f"all {len(live)} tasks delivered",
                )  # fmt: skip
                await self.planning.advance(feature)  # the verifier's job
                # Its code is on main: the features waiting for it may start (§5.9).
                await self.queue.enqueue(
                    "feature.start_ready", {"repo": feature.repo},
                    key=f"feature.start_ready:{feature.repo}#{feature.number}:delivered",
                )  # fmt: skip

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
                raise LookupError(f"F-{task.feature}: the merged plan is missing")
            self._plans[cache_key] = parse_plan(found[0])
        planned = self._plans[cache_key].task(task.key)
        if planned is None:
            raise LookupError(f"{task.key} is not in plan rev {task.plan_revision}")
        if extra := [g for g in task.data.get("allowed_extra") or [] if g not in planned.touches]:
            # Paths a person allowed on top of the plan's (Allow files on a stopped task).
            planned = planned.model_copy(update={"touches": [*planned.touches, *extra]})
        return planned
