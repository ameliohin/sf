"""Tasks: the task state machine and its store, and applying a merged plan (ARCHITECTURE.md
§4.3, §5.4).

Tasks live in the factory: one row per plan key, identified as `F-<feature>/T<k>`.
Applying a plan is idempotent: a retried apply updates the rows it already made.
"""

from __future__ import annotations

import logging
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any

from psycopg.types.json import Jsonb
from pydantic import BaseModel

from sf.db import Pool
from sf.models.plan import PlannedTask, TaskPlan

log = logging.getLogger(__name__)


class TaskState(StrEnum):
    BLOCKED = "blocked"
    READY = "ready"
    IN_PROGRESS = "in_progress"
    IN_REVIEW = "in_review"
    MERGED = "merged"
    DEPLOYED = "deployed"
    SPEC_CHANGE_REQUESTED = "spec_change_requested"
    BLOCKED_HUMAN = "blocked_human"
    CANCELLED = "cancelled"

    @property
    def display(self) -> str:
        return self.value.replace("_", " ")


DONE = frozenset({TaskState.MERGED, TaskState.DEPLOYED})
BUSY = frozenset({TaskState.IN_PROGRESS, TaskState.IN_REVIEW})
"""States that hold path locks."""

T = TaskState
_TASK_DIAGRAM: dict[TaskState, set[TaskState]] = {
    T.BLOCKED: {T.READY},
    T.READY: {T.IN_PROGRESS, T.BLOCKED},
    T.IN_PROGRESS: {T.IN_REVIEW, T.READY, T.SPEC_CHANGE_REQUESTED},
    T.IN_REVIEW: {T.IN_PROGRESS, T.MERGED},
    T.MERGED: {T.DEPLOYED},
    T.DEPLOYED: set(),
    T.SPEC_CHANGE_REQUESTED: {T.READY},
    T.BLOCKED_HUMAN: set(),  # resumed by a retry into the state it was blocked in
    T.CANCELLED: set(),
}


def task_allowed(src: TaskState, dst: TaskState) -> bool:
    if dst in _TASK_DIAGRAM[src]:
        return True
    final = src in (T.DEPLOYED, T.CANCELLED)
    return not final and dst in (T.BLOCKED_HUMAN, T.CANCELLED) and src != dst


class Task(BaseModel):
    repo: str
    feature: int
    key: str
    state: TaskState
    plan_revision: int
    created_at: datetime
    updated_at: datetime
    attempts: int = 0
    branch: str | None = None
    pr: int | None = None
    cost_usd: Decimal = Decimal(0)
    title: str = ""
    data: dict[str, Any] = {}

    @property
    def ref(self) -> str:
        """How people see the task: `F-12/T3`."""
        return f"F-{self.feature}/{self.key}"

    @property
    def job_payload(self) -> dict[str, Any]:
        return {"repo": self.repo, "feature": self.feature, "key": self.key}


class TaskConflict(RuntimeError):
    """The task was not in the expected state any more."""


class TaskStore:
    def __init__(self, pool: Pool) -> None:
        self.pool = pool

    async def for_feature(self, repo: str, feature: int) -> list[Task]:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT * FROM tasks WHERE repo = %s AND feature = %s"
                " ORDER BY substring(key from 2)::int",
                (repo, feature),
            )
            rows = await cur.fetchall()
        return [Task.model_validate(r) for r in rows]

    async def record(
        self, repo: str, feature: int, key: str, *, title: str, state: TaskState,
        plan_revision: int,
    ) -> Task:  # fmt: skip
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "INSERT INTO tasks (repo, feature, key, title, state, plan_revision)"
                " VALUES (%s, %s, %s, %s, %s, %s)"
                " ON CONFLICT (repo, feature, key) DO UPDATE SET state = EXCLUDED.state,"
                " title = EXCLUDED.title, plan_revision = EXCLUDED.plan_revision,"
                " updated_at = now() RETURNING *",
                (repo, feature, key, title, state.value, plan_revision),
            )
            row = await cur.fetchone()
        assert row is not None
        return Task.model_validate(row)

    async def get(self, repo: str, feature: int, key: str) -> Task | None:
        return await self._one(
            "SELECT * FROM tasks WHERE repo = %s AND feature = %s AND key = %s",
            (repo, feature, key),
        )

    async def by_pr(self, repo: str, pr: int) -> Task | None:
        return await self._one("SELECT * FROM tasks WHERE repo = %s AND pr = %s", (repo, pr))

    async def in_states(self, repo: str | None, states: set[TaskState]) -> list[Task]:
        """Tasks in `states`, oldest first: of one repo, or of every repo (None)."""
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT * FROM tasks WHERE (%s::text IS NULL OR repo = %s) AND state = ANY(%s)"
                " ORDER BY created_at, feature, substring(key from 2)::int",
                (repo, repo, [s.value for s in states]),
            )
            rows = await cur.fetchall()
        return [Task.model_validate(r) for r in rows]

    async def move(
        self, task: Task, to: TaskState, *, data: dict[str, Any] | None = None,
        attempts: int | None = None, pr: int | None = None, branch: str | None = None,
    ) -> Task:  # fmt: skip
        """Optimistic transition: fails with TaskConflict if another worker moved it."""
        if not task_allowed(task.state, to):
            raise ValueError(f"{task.key}: {task.state} → {to} is not allowed")
        row = await self._one(
            "UPDATE tasks SET state = %s, data = data || %s, updated_at = now(),"
            " attempts = COALESCE(%s, attempts), pr = COALESCE(%s, pr),"
            " branch = COALESCE(%s, branch)"
            " WHERE repo = %s AND feature = %s AND key = %s AND state = %s RETURNING *",
            (to.value, Jsonb(data or {}), attempts, pr, branch,
             task.repo, task.feature, task.key, task.state.value),
        )  # fmt: skip
        if row is None:
            raise TaskConflict(f"{task.key} is no longer {task.state}")
        return row

    async def force(self, task: Task, to: TaskState) -> Task:
        """Leave `blocked_human` for the state it was blocked in (outside the diagram)."""
        row = await self._one(
            "UPDATE tasks SET state = %s, updated_at = now()"
            " WHERE repo = %s AND feature = %s AND key = %s AND state = %s RETURNING *",
            (to.value, task.repo, task.feature, task.key, task.state.value),
        )
        if row is None:
            raise TaskConflict(f"{task.key} is no longer {task.state}")
        return row

    async def update(
        self, task: Task, *, data: dict[str, Any] | None = None, cost_usd: Decimal | None = None,
        pr: int | None = None, branch: str | None = None,
    ) -> Task:  # fmt: skip
        """Change fields without a transition (or touching updated_at)."""
        row = await self._one(
            "UPDATE tasks SET data = data || %s, cost_usd = cost_usd + %s,"
            " pr = COALESCE(%s, pr), branch = COALESCE(%s, branch)"
            " WHERE repo = %s AND feature = %s AND key = %s RETURNING *",
            (Jsonb(data or {}), cost_usd or Decimal(0), pr, branch,
             task.repo, task.feature, task.key),
        )  # fmt: skip
        return row or task

    async def _one(self, sql: Any, params: tuple[Any, ...]) -> Task | None:
        async with self.pool.connection() as conn:
            cur = await conn.execute(sql, params)
            row = await cur.fetchone()
        return Task.model_validate(row) if row else None


def topological(tasks: list[PlannedTask]) -> list[PlannedTask]:
    """Dependencies first, otherwise in plan order (the plan was validated: no cycles)."""
    by_key = {t.key: t for t in tasks}
    out: list[PlannedTask] = []
    seen: set[str] = set()

    def visit(t: PlannedTask) -> None:
        if t.key in seen:
            return
        seen.add(t.key)
        for dep in t.depends_on:
            if dep in by_key:
                visit(by_key[dep])
        out.append(t)

    for t in tasks:
        visit(t)
    return out


def _spec_changed(task: Task, plan: TaskPlan) -> bool:
    """A task waiting on a spec change, and the plan comes from a newer spec. Without the
    spec it stopped on (stopped before this was recorded): any later plan revision."""
    if task.state is not TaskState.SPEC_CHANGE_REQUESTED:
        return False
    stopped = task.data.get("spec_problem_sha")
    if stopped:
        return not str(stopped).startswith(plan.spec_sha)
    return plan.revision > task.plan_revision


class PlanApplier:
    """Make a feature's tasks match a merged plan.

    A later revision never resets a task's progress, and never cancels a task that is
    merged or deployed: shipped work can't be taken back by a plan (§5.5). A task whose
    dependencies are all merged starts ready, also when they were merged before this
    revision (a follow-up task). A task waiting on a spec change (`spec_change_requested`)
    starts again once a plan made from a newer spec than the one it stopped on is applied."""

    def __init__(self, store: TaskStore) -> None:
        self.store = store

    async def apply(self, repo: str, feature: int, plan: TaskPlan) -> list[Task]:
        known = {t.key: t for t in await self.store.for_feature(repo, feature)}
        states = {k: t.state for k, t in known.items()}
        out: list[Task] = []
        for task in topological(plan.active_tasks):
            existing = known.get(task.key)
            resumed = existing is not None and _spec_changed(existing, plan)
            if existing is not None and existing.state is not TaskState.CANCELLED:
                state = TaskState.READY if resumed else existing.state
            else:
                state = TaskState.READY
            if state is TaskState.READY or state is TaskState.BLOCKED:
                waiting = any(states.get(d) not in DONE for d in task.depends_on)
                state = TaskState.BLOCKED if waiting else TaskState.READY
            if existing is None:
                log.info("F-%s: new task %s", feature, task.key)
            states[task.key] = state
            recorded = await self.store.record(
                repo, feature, task.key, title=task.title, state=state,
                plan_revision=plan.revision,
            )  # fmt: skip
            if resumed:
                log.info("F-%s: %s resumes on the new spec", feature, task.key)
                recorded = await self.store.update(recorded, data={
                    "spec_problem": None, "spec_problem_sha": None,
                    "settled_spec_problem": existing.data.get("spec_problem") if existing else None,
                })  # fmt: skip
            out.append(recorded)
        for task in plan.tasks:
            if task.active or task.key not in known:
                continue
            existing = known[task.key]
            if existing.state in DONE:
                log.warning("F-%s: plan rev %s cancels %s, which is %s: kept", feature,
                            plan.revision, task.key, existing.state)  # fmt: skip
                state = existing.state
            else:
                state = TaskState.CANCELLED
            out.append(
                await self.store.record(
                    repo,
                    feature,
                    task.key,
                    title=task.title,
                    state=state,
                    plan_revision=plan.revision,
                )
            )
        return out
