"""From a merged plan to task issues (ARCHITECTURE.md §3.2, §5.4).

Each active task becomes an issue: a sub-issue of the feature, with its
dependencies set natively where the API allows and always written in the body.
The key ↔ issue map lives in the `tasks` table and in a marker in each body, so a
retried apply finds the issues an earlier attempt created instead of duplicating
them. SF never writes issue numbers back into `plan.md`.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any

from psycopg.types.json import Jsonb
from pydantic import BaseModel

from sf.db import Pool
from sf.github.errors import GitHubError
from sf.github.issues import Issues, replace_status_block
from sf.models.plan import PlannedTask, TaskPlan
from sf.models.spec import Spec

log = logging.getLogger(__name__)

_MARKER_RE = re.compile(r"<!-- sf:task feature=(?P<feature>\d+) key=(?P<key>T\d+) -->")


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
    def label(self) -> str:
        return f"sf:state/{self.value}"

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
    T.BLOCKED_HUMAN: set(),  # resumed by /sf retry into the state it was blocked in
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
    issue_number: int
    issue_id: int
    state: TaskState
    plan_revision: int
    created_at: datetime
    updated_at: datetime
    attempts: int = 0
    branch: str | None = None
    pr: int | None = None
    cost_usd: Decimal = Decimal(0)
    data: dict[str, Any] = {}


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
        self, repo: str, feature: int, key: str, *, issue_number: int, issue_id: int,
        state: TaskState, plan_revision: int,
    ) -> Task:  # fmt: skip
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "INSERT INTO tasks (repo, feature, key, issue_number, issue_id, state,"
                " plan_revision) VALUES (%s, %s, %s, %s, %s, %s, %s)"
                " ON CONFLICT (repo, feature, key) DO UPDATE SET state = EXCLUDED.state,"
                " plan_revision = EXCLUDED.plan_revision, updated_at = now() RETURNING *",
                (repo, feature, key, issue_number, issue_id, state.value, plan_revision),
            )
            row = await cur.fetchone()
        assert row is not None
        return Task.model_validate(row)

    async def get(self, repo: str, feature: int, key: str) -> Task | None:
        return await self._one(
            "SELECT * FROM tasks WHERE repo = %s AND feature = %s AND key = %s",
            (repo, feature, key),
        )

    async def by_issue(self, repo: str, number: int) -> Task | None:
        return await self._one(
            "SELECT * FROM tasks WHERE repo = %s AND issue_number = %s", (repo, number)
        )

    async def by_pr(self, repo: str, pr: int) -> Task | None:
        return await self._one("SELECT * FROM tasks WHERE repo = %s AND pr = %s", (repo, pr))

    async def in_states(self, repo: str, states: set[TaskState]) -> list[Task]:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT * FROM tasks WHERE repo = %s AND state = ANY(%s)"
                " ORDER BY created_at, feature, substring(key from 2)::int",
                (repo, [s.value for s in states]),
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


def summarize(tasks: list[Task]) -> str:
    """The feature status block's **Tasks** line."""
    live = [t for t in tasks if t.state is not TaskState.CANCELLED]
    if not live:
        return "—"
    done = sum(t.state in DONE for t in live)
    parts = [f"{done}/{len(live)} done"]
    for state in (
        TaskState.IN_PROGRESS, TaskState.IN_REVIEW, TaskState.BLOCKED_HUMAN,
        TaskState.READY, TaskState.BLOCKED,
    ):  # fmt: skip
        nums = [f"#{t.issue_number}" for t in live if t.state is state]
        if nums:
            parts.append(f"{state.display}: {', '.join(nums)}")
    return " · ".join(parts)


def anchor(heading: str) -> str:
    """GitHub's anchor for a markdown heading."""
    text = re.sub(r"[^\w\- ]", "", heading.strip().lower())
    return text.replace(" ", "-")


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


class PlanLinks(BaseModel):
    """Where a task's spec and plan live, at their approved commits."""

    repo: str
    spec_path: str
    spec_sha: str
    plan_path: str
    plan_sha: str
    plan_pr: int

    def spec(self, fragment: str = "") -> str:
        url = f"https://github.com/{self.repo}/blob/{self.spec_sha}/{self.spec_path}"
        return f"{url}#{fragment}" if fragment else url

    def plan(self, fragment: str = "") -> str:
        url = f"https://github.com/{self.repo}/blob/{self.plan_sha}/{self.plan_path}"
        return f"{url}#{fragment}" if fragment else url


def task_title(feature: int, task: PlannedTask) -> str:
    return f"#{feature} {task.key}: {task.title}"


def render_task_status(state: TaskState, feature: int) -> str:
    return (
        "<!-- sf:status -->\n"
        f"**State:** {state.display}\n"
        f"**Feature:** #{feature}\n"
        "**PR:** —\n"
        "**Attempts:** 0\n\n"
        "<sub>Software Factory status. Edits inside this block are overwritten.</sub>\n"
        "<!-- /sf:status -->"
    )


def render_task_body(
    feature: int,
    task: PlannedTask,
    *,
    spec: Spec,
    links: PlanLinks,
    deps: list[int],
    state: TaskState,
) -> str:
    titles = {ac.id: ac.title for ac in spec.acceptance_criteria}
    implements = (
        ", ".join(
            f"[{ac}]({links.spec(anchor(f'{ac}: {titles[ac]}'))})" if ac in titles else ac
            for ac in task.implements
        )
        or f"— ({task.reason})"
    )
    touches = ", ".join(f"`{p}`" for p in task.touches) or "—"
    lines = [
        render_task_status(state, feature),
        "",
        f"Part of #{feature} · **Plan key:** {task.key} · **Kind:** {task.kind} · "
        f"**Size:** {task.size}",
        "",
        f"**Implements:** {implements}",
        f"**Spec:** [{links.spec_path}@{links.spec_sha[:7]}]({links.spec()}) · "
        f"**Plan:** [{task.key} in plan.md@{links.plan_sha[:7]}]"
        f"({links.plan(anchor(f'{task.key}: {task.title}'))}) (#{links.plan_pr})",
        f"**Package:** `{task.package}` · **Touches:** {touches}",
        f"**Depends on:** {', '.join(f'#{n}' for n in deps) or '—'}",
        "",
        "### Acceptance",
        *(f"- {a}" for a in task.acceptance),
        "",
        "### Tests",
        *(f"- {t}" for t in task.tests),
        "",
        f"<!-- sf:task feature={feature} key={task.key} -->",
    ]
    return "\n".join(lines) + "\n"


class PlanApplier:
    """Make the repo's task issues match a merged plan."""

    def __init__(self, store: TaskStore) -> None:
        self.store = store

    async def apply(
        self,
        issues: Issues,
        feature: dict[str, Any],
        plan: TaskPlan,
        spec: Spec,
        links: PlanLinks,
    ) -> list[Task]:
        number = feature["number"]
        repo = issues.repo
        known = {t.key: t for t in await self.store.for_feature(repo, number)}
        found = await self._find_existing(issues, number) if len(known) < len(plan.tasks) else {}

        out: list[Task] = []
        numbers: dict[str, int] = {k: t.issue_number for k, t in known.items()}
        for task in topological(plan.active_tasks):
            deps = [numbers[d] for d in task.depends_on if d in numbers]
            state = TaskState.BLOCKED if task.depends_on else TaskState.READY
            body = render_task_body(number, task, spec=spec, links=links, deps=deps, state=state)
            existing = known.get(task.key)
            if existing is not None:
                state = existing.state  # a later revision never resets a task's progress
                issue = await issues.get(existing.issue_number)
                body = render_task_body(
                    number, task, spec=spec, links=links, deps=deps, state=state
                )
                await self._update(issues, issue, body, task_title(number, task))
            elif task.key in found:
                issue = found[task.key]
            else:
                for label in ("sf:task", state.label):
                    await issues.ensure_label(label)
                issue = await issues.gh.post(
                    f"/repos/{repo}/issues",
                    {"title": task_title(number, task), "body": body,
                     "labels": ["sf:task", state.label]},
                )  # fmt: skip
                log.info("feature #%s: %s → #%s", number, task.key, issue["number"])
            numbers[task.key] = issue["number"]
            await self._link(issues, number, feature, issue, deps, known, task.key)
            out.append(
                await self.store.record(
                    repo,
                    number,
                    task.key,
                    issue_number=issue["number"],
                    issue_id=issue["id"],
                    state=state,
                    plan_revision=plan.revision,
                )
            )

        for task in plan.tasks:
            if not task.active and task.key in known:
                out.append(await self._cancel(issues, known[task.key], links, plan.revision))
        return out

    async def _find_existing(self, issues: Issues, feature: int) -> dict[str, dict[str, Any]]:
        """Task issues an interrupted earlier apply created, by their body marker."""
        found: dict[str, dict[str, Any]] = {}
        for item in await issues.gh.get_all(
            f"/repos/{issues.repo}/issues", params={"labels": "sf:task", "state": "all"}
        ):
            m = _MARKER_RE.search(item.get("body") or "")
            if m and int(m["feature"]) == feature and "pull_request" not in item:
                found.setdefault(m["key"], item)
        return found

    async def _update(self, issues: Issues, issue: dict[str, Any], body: str, title: str) -> None:
        block = re.search(
            r"<!-- sf:status -->.*?<!-- /sf:status -->", issue.get("body") or "", re.S
        )
        if block:  # keep the live status block, replace the rest
            body = replace_status_block(body, block.group(0))
        if issue.get("body") != body or issue.get("title") != title:
            await issues.gh.request(
                "PATCH", f"/repos/{issues.repo}/issues/{issue['number']}",
                json={"title": title, "body": body},
            )  # fmt: skip

    async def _link(
        self,
        issues: Issues,
        number: int,
        feature: dict[str, Any],
        issue: dict[str, Any],
        deps: list[int],
        known: dict[str, Task],
        key: str,
    ) -> None:
        if key in known:
            return  # linked when it was created
        try:
            await issues.gh.post(
                f"/repos/{issues.repo}/issues/{number}/sub_issues", {"sub_issue_id": issue["id"]}
            )
        except GitHubError as exc:
            if exc.status != 422:  # 422: it is already a sub-issue
                log.warning(
                    "#%s: couldn't add #%s as a sub-issue: %s", number, issue["number"], exc
                )
        for dep in deps:
            try:
                dep_issue = await issues.get(dep)
                await issues.gh.post(
                    f"/repos/{issues.repo}/issues/{issue['number']}/dependencies/blocked_by",
                    {"issue_id": dep_issue["id"]},
                )
            except GitHubError as exc:
                # Native dependencies are a convenience; the body and the DB hold them too.
                if exc.status != 422:
                    log.warning("#%s: couldn't mark blocked by #%s: %s", issue["number"], dep, exc)

    async def _cancel(self, issues: Issues, task: Task, links: PlanLinks, revision: int) -> Task:
        issue = await issues.get(task.issue_number)
        if issue["state"] == "open":
            await issues.comment(
                task.issue_number,
                f"Cancelled by plan revision {revision} (#{links.plan_pr}).",
            )
            await issues.gh.request(
                "PATCH", f"/repos/{issues.repo}/issues/{task.issue_number}",
                json={"state": "closed", "state_reason": "not_planned"},
            )  # fmt: skip
        return await self.store.record(
            task.repo, task.feature, task.key, issue_number=task.issue_number,
            issue_id=task.issue_id, state=TaskState.CANCELLED, plan_revision=revision,
        )  # fmt: skip
