"""What a feature or a task is doing now, for the screens (roadmap 7.1, ARCHITECTURE §8.7).

One line per feature and per task: the step, since when, and what comes next. It is read
from what the factory keeps anyway: the job queue, the running agents and sandbox
commands, the commit of an approved spec or plan, and the states. Nothing here changes
anything.

- **running:** an agent, a sandbox command or a job is working on it now.
- **queued:** a job waits for a free worker (`ahead` jobs come first), or for its time.
- **interrupted:** a job a stopped `sf serve` was running; it starts again once its lease
  runs out.
- **you:** it waits for a person.
- **waiting:** it waits for something outside (CI, another task, a feature it needs).
- **stuck:** in flight, but nothing has happened for `STUCK_AFTER` and nothing is queued.
"""

from __future__ import annotations

import os
import socket
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from sf.agents.runs import Check, Run
from sf.db import Pool
from sf.jobs.queue import DEFAULT_LEASE
from sf.orchestrator.feature import Feature, FeatureState
from sf.orchestrator.inbox import needs_people, review_reasons, short, stalled_why
from sf.orchestrator.tasks import Task, TaskState

STUCK_AFTER = timedelta(minutes=30)

Kind = Literal["running", "queued", "interrupted", "you", "waiting", "stuck"]

S, T = FeatureState, TaskState

ROLES = {
    "spec_writer": "Spec writer", "spec_critic": "Spec critic", "decomposer": "Decomposer",
    "plan_critic": "Plan critic", "coder": "Coder", "code_reviewer": "Code reviewer",
    "verifier": "Verifier", "roadmap": "Roadmap agent",
}  # fmt: skip
CHECK_STEPS = {"checks": "Lint and format check", "tests": "Tests",
               "verification": "Verification tests"}  # fmt: skip

# What a job is doing, for its feature or task. `{key}`, `{pr}`, `{doc}` are filled in.
JOBS = {
    "feature.start": "Starting",
    "feature.advance": "Moving to the next step",
    "feature.pause": "Pausing",
    "feature.resume": "Resuming",
    "feature.cancel": "Cancelling",
    "feature.retry": "Retrying",
    "feature.replan": "Asking for a new plan",
    "feature.spec_change": "Asking for a spec change",
    "spec.draft": "Spec writer drafting the spec",
    "plan.draft": "Decomposer drafting the plan",
    "doc.critique": "Critic reviewing the {doc}",
    "gate.check": "Checking the approvals",
    "plan.apply": "Creating the tasks from the plan",
    "feature.verify": "Verifying the feature",
    "task.code": "Coder working on {key}",
    "task.review": "Code reviewer reviewing {key}",
    "pr.validate": "Validating PR #{pr}",
    "pr.review": "Reading the results on PR #{pr}",
    "pr.closed": "Recording that PR #{pr} closed",
}

COMMIT_STEPS = {
    "opening": "opening a PR",
    "validating": "PR #{pr} opened → validating",
    "merging": "PR #{pr} validated → merging",
}


@dataclass(frozen=True)
class Step:
    kind: Kind
    text: str
    since: datetime | None = None
    next: str | None = None
    url: str | None = None  # where to watch it (a run's transcript)

    @property
    def active(self) -> bool:
        return self.kind in ("running", "queued", "interrupted")


@dataclass
class ActiveJob:
    id: int
    kind: str
    payload: dict[str, Any]
    status: str
    key: str | None
    run_after: datetime
    locked_by: str | None
    locked_until: datetime | None
    updated_at: datetime
    started_at: datetime | None
    ahead: int = 0  # queued jobs ready before this one


@dataclass
class Snapshot:
    """Everything a step is read from, loaded once per page."""

    jobs: list[ActiveJob] = field(default_factory=list[ActiveJob])
    runs: list[Run] = field(default_factory=list[Run])  # running agents
    checks: list[Check] = field(default_factory=list[Check])
    now: datetime = field(default_factory=lambda: datetime.now(UTC))
    lease: timedelta = DEFAULT_LEASE

    def gone(self, job: ActiveJob) -> bool:
        """Whether the worker running `job` is gone (a stopped `sf serve`): its process
        on this machine has ended, or it hasn't renewed the lease. A live worker renews it
        every third of the lease, so half a lease left means two renewals were missed."""
        host, _, rest = (job.locked_by or "").partition(":")
        if host == socket.gethostname():
            pid = rest.partition(":")[0]
            if pid.isdigit():
                with suppress(PermissionError):  # someone else's process: it exists
                    try:
                        os.kill(int(pid), 0)
                    except ProcessLookupError:
                        return True
        return job.locked_until is not None and job.locked_until - self.now < self.lease / 2


async def snapshot(pool: Pool) -> Snapshot:
    """The queue's jobs that are queued or running, the running agents and commands."""
    async with pool.connection() as conn:
        cur = await conn.execute(
            "SELECT id, kind, payload, status::text AS status, key, run_after, locked_by,"
            " locked_until, updated_at, started_at FROM jobs WHERE status IN ('queued', 'running')"
            " ORDER BY priority DESC, run_after, id"
        )
        rows = await cur.fetchall()
        cur = await conn.execute(
            "SELECT run, started_at AS at, repo, feature, task, role, backend, model,"
            " true AS running, transcript FROM running_agents ORDER BY started_at"
        )
        runs = [Run(**r) for r in await cur.fetchall()]
        cur = await conn.execute("SELECT * FROM running_checks ORDER BY started_at, id")
        checks = [Check(**r) for r in await cur.fetchall()]
        cur = await conn.execute("SELECT now() AS now")
        now_row = await cur.fetchone()
    now = now_row["now"] if now_row else datetime.now(UTC)
    jobs, ready = [], 0
    for r in rows:
        job = ActiveJob(**r)
        if job.status == "queued" and job.run_after <= now:
            job.ahead = ready
            ready += 1
        jobs.append(job)
    return Snapshot(jobs=jobs, runs=runs, checks=checks, now=now)


class Steps:
    """Steps for the features and tasks of one page, from one snapshot."""

    def __init__(self, snap: Snapshot, features: list[Feature], tasks: list[Task]) -> None:
        self.snap = snap
        # A PR's jobs belong to its task, or to the feature whose spec or plan it commits.
        self.pr_task: dict[tuple[str, int], tuple[int, str]] = {
            (t.repo, t.pr): (t.feature, t.key) for t in tasks if t.pr
        }
        self.pr_feature: dict[tuple[str, int], int] = {}
        for f in features:
            for doc in ("spec_pr", "plan_pr"):
                if n := (f.data.get(doc) or {}).get("number"):
                    self.pr_feature[(f.repo, int(n))] = f.number
        self.task_jobs: dict[tuple[str, int, str], list[ActiveJob]] = {}
        self.feature_jobs: dict[tuple[str, int], list[ActiveJob]] = {}
        for job in snap.jobs:
            self._place(job)

    def _place(self, job: ActiveJob) -> None:
        p = job.payload
        repo = p.get("repo")
        if not isinstance(repo, str):
            return
        if job.kind in ("task.review", "pr.review", "pr.validate", "pr.closed"):
            pr = int(p.get("number") or 0)
            if (repo, pr) in self.pr_task:
                feature, key = self.pr_task[(repo, pr)]
                self.task_jobs.setdefault((repo, feature, key), []).append(job)
            elif (repo, pr) in self.pr_feature:
                self.feature_jobs.setdefault((repo, self.pr_feature[(repo, pr)]), []).append(job)
            return
        if p.get("key") and p.get("feature"):
            self.task_jobs.setdefault((repo, int(p["feature"]), str(p["key"])), []).append(job)
        elif job.kind in JOBS and p.get("number"):
            self.feature_jobs.setdefault((repo, int(p["number"])), []).append(job)

    # ---- one job, agent or command ---------------------------------------------------

    def _job_step(self, job: ActiveJob, *, key: str = "", doc: str = "") -> Step:
        text = JOBS.get(job.kind, job.kind).format(
            key=key or job.payload.get("key", ""), pr=job.payload.get("number", ""),
            doc=job.payload.get("kind", doc) or "document",
        )  # fmt: skip
        if job.kind == "task.code" and (job.key or "").split(":")[-1].startswith("fix"):
            text = f"Coder addressing the feedback on {key}"
        if job.status == "running":
            if self.snap.gone(job):
                return Step("interrupted", f"{text}: interrupted by a restart",
                            job.locked_until, next="Starts again by itself then")  # fmt: skip
            return Step("running", text, job.started_at or job.updated_at)
        if job.run_after > self.snap.now:
            return Step("queued", f"{text}: scheduled", job.run_after, next="Runs at that time")
        ahead = f"{job.ahead} ahead" if job.ahead else "next up"
        return Step("queued", f"{text}: waiting for a free worker ({ahead})", job.run_after)

    def _run_step(self, run: Run) -> Step:
        role = ROLES.get(run.role, run.label.capitalize())
        model = f" ({run.backend}{f' · {run.model}' if run.model else ''})"
        return Step("running", f"{role} running{model}", run.at, url=run.url)

    def _check_step(self, check: Check) -> Step:
        return Step("running", f"{CHECK_STEPS.get(check.step, check.step)} in the sandbox: "
                    f"`{check.command}`", check.started_at,
                    next="Then the next check, or the result")  # fmt: skip

    def _busiest(self, jobs: list[ActiveJob], **fmt: str) -> Step | None:
        """The step of the job that matters most: running, interrupted, then queued."""
        steps = [self._job_step(j, **fmt) for j in jobs]
        order = {"running": 0, "interrupted": 1, "queued": 2}
        return min(steps, key=lambda s: order.get(s.kind, 9), default=None)

    # ---- a task ----------------------------------------------------------------------

    def task(self, task: Task) -> Step | None:
        """The task's step, or None when there's nothing to say (done, cancelled, ready
        with nothing queued)."""
        where = (task.repo, task.feature, task.key)
        for c in self.snap.checks:
            if (c.repo, c.feature, c.task) == where:
                return self._check_step(c)
        for r in self.snap.runs:
            if (r.repo, r.feature, r.task) == where:
                return self._run_step(r)
        if step := self._busiest(self.task_jobs.get(where, []), key=task.key):
            return step
        if task.state == T.IN_REVIEW and task.data.get("stalled"):
            what, _ = stalled_why(task)
            return Step("you", "Waits for you: " + what.split(": ", 1)[1], task.updated_at,
                        next="Approve it as it is, fix the branch, or retry")  # fmt: skip
        match task.state:
            case T.IN_REVIEW if needs_people(task.data.get("gate")):
                gate = task.data.get("gate") or {}
                who = ", ".join(str(w) for w in gate.get("waiting") or []
                                if w != "code_reviewer")  # fmt: skip
                reasons = review_reasons(gate)
                why = f": {short(reasons[0], 70)}" if reasons else ""
                return Step("you", f"Waits for a review{f' by {who}' if who else ''}{why}",
                            task.updated_at, next="Merged once approved")  # fmt: skip
            case T.IN_REVIEW | T.IN_PROGRESS:
                since = task.updated_at
                if self.snap.now - since > STUCK_AFTER:
                    return Step("stuck", "No progress", since,
                                next="Retry the task if it doesn't move")  # fmt: skip
                if task.state == T.IN_REVIEW:
                    return Step("waiting", "Waits for CI and the gate", since,
                                next="Merged once both pass")  # fmt: skip
                return None
            case T.BLOCKED:
                return Step("waiting", "Waits for the tasks it depends on", task.updated_at)
            case T.SPEC_CHANGE_REQUESTED:
                return Step("you", "Waits for a spec change", task.updated_at,
                            next="Starts again once the new plan is applied")  # fmt: skip
            case T.BLOCKED_HUMAN:
                return Step("you", "Stopped: needs you", task.updated_at,
                            next="Retry once the cause is fixed")  # fmt: skip
            case T.MERGED:
                envs = [env for env, d in (task.data.get("deploy") or {}).items()
                        if (d or {}).get("state") != "success"]  # fmt: skip
                if not envs:  # nothing it changes deploys: merged is the end
                    return None
                return Step("waiting", "Merged; waits for the deployment to "
                            + ", ".join(f"`{e}`" for e in envs), task.updated_at)  # fmt: skip
            case _:
                return None

    # ---- a feature -------------------------------------------------------------------

    def feature(self, feature: Feature) -> Step | None:
        """The feature's own step (its tasks have theirs), or None."""
        where = (feature.repo, feature.number)
        for c in self.snap.checks:
            if (c.repo, c.feature) == where and c.task is None:
                return self._check_step(c)
        for r in self.snap.runs:
            if (r.repo, r.feature) == where and r.task is None:
                return self._run_step(r)
        doc = "plan" if feature.state in (S.PLAN_REVIEW, S.PLAN_APPROVAL) else "spec"
        if committing := self._committing(feature):
            return committing
        if step := self._busiest(self.feature_jobs.get(where, []), doc=doc):
            return step
        match feature.state:
            case S.SPEC_APPROVAL | S.PLAN_APPROVAL:
                gate = feature.data.get("gate") or {}
                waiting = ", ".join(str(w) for w in gate.get("waiting") or [])
                then = "the plan is drafted" if doc == "spec" else "delivery starts"
                return Step("you", f"Waits for approval of the {doc}"
                            + (f" by {waiting}" if waiting else ""), feature.updated_at,
                            next=f"Committed to `main`, then {then}")  # fmt: skip
            case S.BLOCKED_HUMAN:
                return Step("you", "Blocked: needs you", feature.updated_at)
            case S.NEEDS_INFO:
                return Step("you", "Waits for your answer", feature.updated_at)
            case S.DRAFT if feature.starts_when_ready_by:
                return Step("waiting", "Waits for the features it needs", feature.updated_at,
                            next="Starts by itself once they are delivered")  # fmt: skip
            case _:
                return None

    def _committing(self, feature: Feature) -> Step | None:
        """An approved spec or plan on its way into `main` (planning's `_commit`)."""
        info = feature.data.get("committing")
        if not info or feature.state not in (S.SPEC_APPROVAL, S.PLAN_APPROVAL):
            return None
        doc = str(info.get("doc", "plan"))
        step = str(info.get("step", "opening"))
        since = info.get("since")
        at = datetime.fromisoformat(since) if isinstance(since, str) else feature.updated_at
        if step == "waiting":
            return Step("waiting", f"Approved; committing the {doc} waits: "
                        f"{info.get('reason') or 'the commit PR'}", at,
                        next="Tried again on the next check")  # fmt: skip
        text = COMMIT_STEPS.get(step, step).format(pr=info.get("pr", "?"))
        return Step(
            "running",
            f"Approved; committing the {doc} to `main`: {text}",
            at,
            next="the plan is drafted" if doc == "spec" else "the tasks are created",
        )


# ---- the Activity page (7.8) ------------------------------------------------------------


@dataclass(frozen=True)
class JobLine:
    """A queued or running job as the Activity page lists it."""

    job: ActiveJob
    text: str
    ref: str  # F-25/T1, F-25, #59 or ""
    url: str | None
    step: Step


QUIET = frozenset({"notify.scan"})  # frequent bookkeeping: counted, not listed


def describe(steps: Steps, job: ActiveJob) -> JobLine:
    """What a job is doing and what it is for, linked to its feature or task."""
    p = job.payload
    repo = p.get("repo")
    ref, url, key = "", None, ""
    if job.kind in ("task.review", "pr.review", "pr.validate", "pr.closed") and repo:
        pr = int(p.get("number") or 0)
        if (repo, pr) in steps.pr_task:
            feature, key = steps.pr_task[(repo, pr)]
            ref, url = f"F-{feature}/{key}", f"/features/{feature}/tasks/{key}"
        elif (repo, pr) in steps.pr_feature:
            feature = steps.pr_feature[(repo, pr)]
            ref, url = f"F-{feature}", f"/features/{feature}"
        else:
            ref = f"#{pr}"
    elif p.get("feature") and p.get("key"):
        key = str(p["key"])
        ref, url = f"F-{p['feature']}/{key}", f"/features/{p['feature']}/tasks/{key}"
    elif p.get("number") and job.kind in JOBS:
        ref, url = f"F-{p['number']}", f"/features/{p['number']}"
    step = steps._job_step(job, key=key)
    text = JOBS.get(job.kind, job.kind.replace(".", " ").replace("_", " ").capitalize())
    text = text.format(key=key, pr=p.get("number", ""), doc=p.get("kind") or "document")
    return JobLine(job, text, ref, url, step)


@dataclass(frozen=True)
class Failure:
    id: int
    kind: str
    payload: dict[str, Any]
    status: str  # dead, or queued again after a failed attempt
    attempts: int
    max_attempts: int
    last_error: str
    at: datetime


async def failures(pool: Pool, *, since: timedelta = timedelta(days=1)) -> list[Failure]:
    """Jobs that failed lately: dead ones, and ones waiting to try again."""
    async with pool.connection() as conn:
        cur = await conn.execute(
            "SELECT id, kind, payload, status::text AS status, attempts, max_attempts,"
            " last_error, updated_at AS at FROM jobs WHERE last_error IS NOT NULL"
            " AND (status = 'dead' OR status = 'queued') AND updated_at > now() - %s"
            " ORDER BY updated_at DESC LIMIT 30",
            (since,),
        )
        return [Failure(**r) for r in await cur.fetchall()]


def failure_line(steps: Steps, f: Failure) -> JobLine:
    """A failed job described like a queued one, for its link."""
    job = ActiveJob(id=f.id, kind=f.kind, payload=f.payload, status="queued", key=None,
                    run_after=f.at, locked_by=None, locked_until=None, updated_at=f.at,
                    started_at=None)  # fmt: skip
    return describe(steps, job)
