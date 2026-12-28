"""What a feature or task is doing now (roadmap 7.1, 7.2)."""

from __future__ import annotations

import os
import socket
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
from psycopg.types.json import Jsonb

from sf.accounts import UserStore
from sf.agents.base import AgentRequest, ToolPolicy
from sf.agents.runs import RunStore
from sf.db import Pool
from sf.jobs.queue import JobQueue
from sf.models.config import AgentRole
from sf.models.plan import PlannedTask, TaskPlan
from sf.orchestrator.feature import FeatureState as S
from sf.orchestrator.feature import FeatureStore
from sf.orchestrator.steps import ActiveJob, Snapshot, Steps, snapshot
from sf.orchestrator.tasks import TaskState as T
from sf.orchestrator.tasks import TaskStore
from sf.pipelines.planning.decomposer import PlanDraftStore
from sf.pipelines.planning.plan_md import render_plan
from sf.web import create_app
from tests.db_fixtures import new_feature
from tests.test_feature_actions import put
from tests.test_web import PASSWORD, log_in

REPO = "o/r"


def job(snap: Snapshot, kind: str, payload: dict[str, Any], **over: Any) -> ActiveJob:
    fields: dict[str, Any] = {
        "id": len(snap.jobs) + 1, "kind": kind, "payload": {"repo": REPO, **payload},
        "status": "queued", "key": None, "run_after": snap.now - timedelta(seconds=5),
        "locked_by": None, "locked_until": None, "updated_at": snap.now, "started_at": None,
    } | over  # fmt: skip
    found = ActiveJob(**fields)
    snap.jobs.append(found)
    return found


async def test_queued_running_and_interrupted_jobs(pool: Pool) -> None:
    feature = await new_feature(pool, 1)
    t1 = await TaskStore(pool).record(REPO, 1, "T1", title="a", state=T.IN_PROGRESS,
                                      plan_revision=1)  # fmt: skip
    snap = Snapshot()
    job(snap, "task.code", {"feature": 1, "key": "T1"}, ahead=2)
    steps = Steps(snap, [feature], [t1])
    step = steps.task(t1)
    assert step and step.kind == "queued"
    assert step.text == "Coder working on T1: waiting for a free worker (2 ahead)"

    snap = Snapshot()
    alive = f"{socket.gethostname()}:{os.getpid()}:0"
    job(snap, "task.code", {"feature": 1, "key": "T1"}, status="running", locked_by=alive,
        locked_until=snap.now + snap.lease, started_at=snap.now,
        key="task.code:x:fix-9")  # fmt: skip
    step = Steps(snap, [feature], [t1]).task(t1)
    assert step and step.kind == "running" and step.text == "Coder addressing the feedback on T1"

    snap = Snapshot()  # the worker's process on this machine has ended: a restart
    job(snap, "task.code", {"feature": 1, "key": "T1"}, status="running",
        locked_by=f"{socket.gethostname()}:999999999:0",
        locked_until=snap.now + snap.lease)  # fmt: skip
    step = Steps(snap, [feature], [t1]).task(t1)
    assert step and step.kind == "interrupted" and step.since == snap.now + snap.lease
    assert step.text.endswith("interrupted by a restart")

    snap = Snapshot()  # another machine's worker that stopped renewing its lease
    job(snap, "task.code", {"feature": 1, "key": "T1"}, status="running",
        locked_by="elsewhere:1:0", locked_until=snap.now + timedelta(minutes=1))  # fmt: skip
    assert (s := Steps(snap, [feature], [t1]).task(t1)) and s.kind == "interrupted"

    snap = Snapshot()
    job(snap, "task.code", {"feature": 1, "key": "T1"}, run_after=snap.now + timedelta(hours=1))
    assert (s := Steps(snap, [feature], [t1]).task(t1)) and s.text.endswith(": scheduled")


async def test_a_prs_jobs_belong_to_its_task_or_to_the_feature_it_commits(pool: Pool) -> None:
    feature = await put(pool, await new_feature(pool, 1), S.PLAN_APPROVAL,
                        plan_pr={"number": 54})  # fmt: skip
    t1 = await TaskStore(pool).record(REPO, 1, "T1", title="a", state=T.IN_REVIEW,
                                      plan_revision=1)  # fmt: skip
    async with pool.connection() as conn:
        await conn.execute("UPDATE tasks SET pr = 52 WHERE key = 'T1'")
    t1 = await TaskStore(pool).get(REPO, 1, "T1")
    assert t1 is not None
    snap = Snapshot()
    job(snap, "task.review", {"number": 52}, status="running", locked_until=snap.now + snap.lease,
        locked_by="elsewhere:1:0")  # fmt: skip
    job(snap, "pr.validate", {"number": 54}, status="running", locked_until=snap.now + snap.lease,
        locked_by="elsewhere:1:0")  # fmt: skip
    steps = Steps(snap, [feature], [t1])
    assert (s := steps.task(t1)) and s.text == "Code reviewer reviewing T1"
    assert (s := steps.feature(feature)) and s.text == "Validating PR #54"


async def test_agents_and_sandbox_commands_come_first(pool: Pool) -> None:
    feature = await new_feature(pool, 1)
    t1 = await TaskStore(pool).record(REPO, 1, "T1", title="a", state=T.IN_PROGRESS,
                                      plan_revision=1)  # fmt: skip
    request = AgentRequest(role=AgentRole.CODER, prompt="p", workdir=Path(),
                           repo=REPO, tools=ToolPolicy.EDIT, feature=1, task="T1")  # fmt: skip
    await RunStore(pool).start(request, "claude", "sonnet")
    snap = await snapshot(pool)
    step = Steps(snap, [feature], [t1]).task(t1)
    assert step and step.kind == "running" and step.text == "Coder running (claude · sonnet)"


async def test_people_waiting_and_stuck(pool: Pool) -> None:
    tasks = TaskStore(pool)
    feature = await put(pool, await new_feature(pool, 1), S.PLAN_APPROVAL,
                        gate={"waiting": ["product_owner"]})  # fmt: skip
    t1 = await tasks.record(REPO, 1, "T1", title="a", state=T.IN_REVIEW, plan_revision=1)
    t2 = await tasks.record(REPO, 1, "T2", title="b", state=T.IN_PROGRESS, plan_revision=1)
    t3 = await tasks.record(REPO, 1, "T3", title="c", state=T.READY, plan_revision=1)
    t1 = t1.model_copy(update={"data": {"gate": {"approved": False, "waiting": ["alexander"]}}})
    t2 = t2.model_copy(update={"updated_at": t2.updated_at - timedelta(hours=1)})
    steps = Steps(Snapshot(), [feature], [t1, t2, t3])
    assert (s := steps.task(t1)) and s.kind == "you" and s.text == "Waits for a review by alexander"
    assert (s := steps.task(t2)) and s.kind == "stuck" and s.text == "No progress"
    assert steps.task(t3) is None  # ready, nothing queued yet: nothing to say
    step = steps.feature(feature)
    assert step and step.kind == "you"
    assert step.text == "Waits for approval of the plan by product_owner"


async def test_an_approved_plan_on_its_way_into_main(pool: Pool) -> None:
    feature = await put(pool, await new_feature(pool, 1), S.PLAN_APPROVAL, committing={
        "doc": "plan", "step": "validating", "pr": 54, "since": "2026-12-27T21:30:27+00:00",
    })  # fmt: skip
    step = Steps(Snapshot(), [feature], []).feature(feature)
    assert step and step.kind == "running"
    assert step.text == "Approved; committing the plan to `main`: PR #54 opened → validating"
    assert step.next == "the tasks are created"
    feature = await put(pool, feature, S.PLAN_APPROVAL, committing={
        "doc": "plan", "step": "waiting", "pr": 54, "reason": "checks pending",
    })  # fmt: skip
    step = Steps(Snapshot(), [feature], []).feature(feature)
    assert step and step.kind == "waiting" and step.text.endswith("waits: checks pending")


async def test_the_task_list_keeps_its_rows_from_plan_to_tasks(pool: Pool) -> None:
    def planned(key: str, title: str) -> PlannedTask:
        return PlannedTask.model_validate({
            "key": key, "title": title, "kind": "code", "package": "apps/notes-cli",
            "touches": ["apps/notes-cli/**"], "implements": ["AC-1"], "size": "S",
        })  # fmt: skip

    plan = TaskPlan(feature=1, title="Export", spec_version=1, spec_sha="abcdef123456",
                    revision=1, tasks=[planned("T1", "Export as CSV"),
                                       planned("T2", "Export button")])  # fmt: skip
    feature = await new_feature(pool, 1)
    draft = await PlanDraftStore(pool).save(
        repo=REPO, number=1, job_id=1, revision=1, path="specs/1-export/plan.md",
        spec_sha="abcdef123456", base_sha="b", markdown=render_plan(plan, ["AC-1"]),
        summary="", valid=True, issues=[], attempts=1, cost_usd=0, transcripts=[],
    )  # fmt: skip
    feature = await put(pool, feature, S.PLAN_APPROVAL, plan_draft={"id": draft.id})
    await UserStore(pool).create("alexander", PASSWORD)
    app = create_app(pool, repos=[REPO])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://t") as client:  # fmt: skip
        await log_in(client)
        page = (await client.get("/features/1")).text
        assert page.count('<span class="state state-planned">planned</span>') == 2
        assert '<tr id="task-T1">' in page and '<tr id="task-T2">' in page
        # Approved and merged, the tasks not created yet: the plan's rows stay.
        feature = await put(pool, feature, S.IN_DELIVERY, plan_approved={"revision": 1})
        page = (await client.get("/features/1")).text
        assert page.count("state-planned") == 2
        for key, title in (("T1", "Export as CSV"), ("T2", "Export button")):
            await TaskStore(pool).record(REPO, 1, key, title=title, state=T.READY,
                                         plan_revision=1)  # fmt: skip
        page = (await client.get("/features/1")).text
        assert "state-planned" not in page and page.count("state state-ready") == 2
        assert page.index('<tr id="task-T1">') < page.index('<tr id="task-T2">')


async def test_the_queue_says_when_jobs_change(pool: Pool) -> None:
    """Jobs NOTIFY (so step lines follow the queue) and record when they started."""
    queue = JobQueue(pool)
    await queue.enqueue("task.code", {"repo": REPO, "feature": 1, "key": "T1"}, key=None)
    claimed = await queue.claim("w")
    assert claimed and claimed.started_at is not None
    async with pool.connection() as conn:
        cur = await conn.execute(
            "SELECT tgname FROM pg_trigger WHERE tgrelid = 'jobs'::regclass AND NOT tgisinternal"
        )
        assert [r["tgname"] for r in await cur.fetchall()] == ["jobs_notify"]


# ---- a clearer "needs you" (7.7) --------------------------------------------------------


async def test_the_inbox_says_why_a_task_needs_you(pool: Pool) -> None:
    from sf.orchestrator.inbox import Inbox
    from sf.orchestrator.notes import NoteStore

    users = UserStore(pool)
    await users.create("alexander", PASSWORD)
    user = await users.get("alexander")
    assert user
    tasks = TaskStore(pool)
    await put(pool, await new_feature(pool, 1), S.IN_DELIVERY)
    for key, state in (("T1", T.IN_REVIEW), ("T2", T.IN_REVIEW), ("T3", T.IN_PROGRESS)):
        await tasks.record(REPO, 1, key, title=key, state=state, plan_revision=1)
    summary = ("code_reviewer ✅\n\n- A human must review: the change changes 746 lines (more "
               "than 400).\n- A human must review: F-27/AC-7 supersedes F-17/AC-4, which can "
               "break an existing feature (smoke checks get a 404).")  # fmt: skip
    async with pool.connection() as conn:
        await conn.execute(
            "UPDATE tasks SET data = %s WHERE key = 'T1'",
            (Jsonb({"gate": {"approved": False, "waiting": ["tech_owners"], "summary": summary}}),),
        )
        await conn.execute(
            "UPDATE tasks SET data = %s WHERE key = 'T2'",
            (Jsonb({"stalled": True, "stuck_on": [
                "`tests/test_ui.py:75`: Remove F-19/AC-5 (raised 2026-12-27 21:11 UTC, still "
                "open after 3 fixes)"]}),),
        )  # fmt: skip
        await conn.execute("UPDATE tasks SET updated_at = now() - interval '2 hours'"
                           " WHERE key = 'T3'")  # fmt: skip
    inbox = Inbox(FeatureStore(pool), tasks, NoteStore(pool), users)
    items = {i.task_key: i for i in await inbox.for_user(user)}
    assert items["T1"].what == ("T1 waits for your review: the change changes 746 lines (more "
                                "than 400) (and 1 more)")  # fmt: skip
    assert "- F-27/AC-7 supersedes F-17/AC-4" in items["T1"].detail
    assert items["T2"].what == ("T2 reached the fix limit: the reviewer and the coder "
                                "disagree on `tests/test_ui.py:75`")  # fmt: skip
    assert (
        "Approve it as it is" in items["T2"].detail and "still open after 3" in items["T2"].detail
    )
    assert items["T3"].what == "T3: no progress for a while"

    t1 = await tasks.get(REPO, 1, "T1")
    feature = await FeatureStore(pool).by_number(1)
    assert t1 and feature
    step = Steps(Snapshot(), [feature], [t1]).task(t1)
    assert step and step.text == ("Waits for a review by tech_owners: the change changes 746 "
                                  "lines (more than 400)")  # fmt: skip


# ---- a task's timeline (7.5) ------------------------------------------------------------


def test_a_tasks_timeline_is_one_list_oldest_first() -> None:
    from datetime import UTC, datetime
    from decimal import Decimal
    from types import SimpleNamespace as NS

    from sf.agents.runs import Run
    from sf.web.timeline import spent, task_timeline

    at = datetime(2026, 12, 27, 21, 0, tzinfo=UTC)
    runs = [
        Run(run="coder-1", at=at, repo=REPO, feature=1, task="T1", role="coder",
            backend="claude", model="sonnet", running=False, ok=True,
            cost_usd=Decimal("0.19"), duration_s=132),
        Run(run="code_reviewer-2", at=at + timedelta(minutes=16), repo=REPO, feature=1,
            task="T1", role="code_reviewer", backend="codex", model=None, running=True),
    ]  # fmt: skip
    notes = [NS(created_at=at + timedelta(minutes=15), author=None, kind="info",
                body="T1 is implemented in PR #49.", details_title=None, details=None)]  # fmt: skip
    approvals = [NS(created_at=at + timedelta(minutes=17), username="sf:code_reviewer",
                    verdict="request_changes", subject="39b9a0ca1b8e", body="long review"),
                 NS(created_at=at + timedelta(minutes=30), username="noise", verdict="approve",
                    subject="78c11b5fe386", body="Fine by me.")]  # fmt: skip
    events = task_timeline(runs, notes, approvals)
    assert [e.text for e in events] == [
        "Coder ran (claude · sonnet)",
        "T1 is implemented in PR #49.",
        "Code reviewer running (codex)",
        "Code reviewer requested changes on `39b9a0c`",  # its long body is in the threads
        "noise approved `78c11b5`: Fine by me.",
    ]
    assert events[0].url == "/runs/coder-1" and events[2].cost_usd is None
    assert spent(events) == Decimal("0.19")


# ---- the Activity page (7.8) ------------------------------------------------------------


async def test_the_activity_page_shows_workers_the_queue_and_failures(pool: Pool) -> None:
    await new_feature(pool, 1)
    queue = JobQueue(pool)
    await queue.enqueue("task.code", {"repo": REPO, "feature": 1, "key": "T1"}, key=None)
    await queue.enqueue("spec.draft", {"repo": REPO, "number": 1}, key=None)
    await queue.enqueue("notify.scan", {}, key=None)
    running = await queue.claim("elsewhere:1:0", kinds=["task.code"])
    assert running
    await queue.enqueue("plan.draft", {"repo": REPO, "number": 1}, key=None, max_attempts=1)
    broken = await queue.claim("w", kinds=["plan.draft"])
    assert broken
    await queue.fail(broken, "w", "RuntimeError: the agent crashed\nTraceback …", retry=False)
    await UserStore(pool).create("alexander", PASSWORD)
    app = create_app(pool, repos=[REPO])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://t") as client:  # fmt: skip
        await log_in(client)
        page = (await client.get("/activity")).text
    assert '<a href="/activity" aria-current="page">Activity</a>' in page
    assert '<a href="/features/1/tasks/T1">F-1/T1</a>' in page and "Coder working on T1" in page
    assert "Spec writer drafting the spec: waiting for a free worker (next up)" in page
    assert "(+1 notification scans)" in page and "notify.scan</td>" not in page
    assert "Decomposer drafting the plan" in page and "gave up" in page
    assert "RuntimeError: the agent crashed" in page


async def test_a_task_past_its_fix_limit_needs_no_one_once_merged(pool: Pool) -> None:
    tasks = TaskStore(pool)
    await put(pool, await new_feature(pool, 1), S.DONE)
    await tasks.record(REPO, 1, "T2", title="T2", state=T.DEPLOYED, plan_revision=1)
    t2 = await tasks.get(REPO, 1, "T2")
    feature = await FeatureStore(pool).by_number(1)
    assert t2 and feature
    t2 = await tasks.update(t2, data={"stalled": True})  # approved by a person, then merged
    step = Steps(Snapshot(), [feature], [t2]).task(t2)
    assert step is None or step.kind != "you"


async def test_a_merged_task_waits_only_for_deployments_it_has(pool: Pool) -> None:
    tasks = TaskStore(pool)
    await put(pool, await new_feature(pool, 1), S.IN_DELIVERY)
    for key in ("T1", "T2"):
        await tasks.record(REPO, 1, key, title=key, state=T.MERGED, plan_revision=1)
    feature = await FeatureStore(pool).by_number(1)
    t1, t2 = await tasks.get(REPO, 1, "T1"), await tasks.get(REPO, 1, "T2")
    assert feature and t1 and t2
    t1 = await tasks.update(t1, data={"deploy": {"staging": {"state": "waiting"}}})
    t2 = await tasks.update(t2, data={"deploy": {}})  # docs only: nothing to deploy
    steps = Steps(Snapshot(), [feature], [t1, t2])
    step = steps.task(t1)
    assert step and step.text == "Merged; waits for the deployment to `staging`"
    assert steps.task(t2) is None
