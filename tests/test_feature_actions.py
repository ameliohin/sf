"""Feature actions, the conversation, the inbox and the board (roadmap 3.3)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

from sf.accounts import UserStore
from sf.db import Pool
from sf.jobs.queue import Job, JobQueue
from sf.orchestrator.delivery import DeliveryFlow, TaskRunStore
from sf.orchestrator.feature import Feature, FeatureState, FeatureStore
from sf.orchestrator.inbox import Inbox
from sf.orchestrator.notes import NoteStore
from sf.orchestrator.planning import PlanningFlow
from sf.orchestrator.tasks import TaskState, TaskStore
from sf.web import create_app
from sf.web.app import actions, board
from tests.db_fixtures import new_feature
from tests.test_planning import REPO, job
from tests.test_web import PASSWORD, csrf_from, log_in

S, T = FeatureState, TaskState


@pytest.fixture
def flow(pool: Pool) -> PlanningFlow:
    return PlanningFlow(FeatureStore(pool), JobQueue(pool), NoteStore(pool))


async def queued(pool: Pool, kind: str) -> list[Job]:
    return [j for j in await JobQueue(pool).list() if j.kind == kind]


def act(kind: str, number: int, **payload: Any) -> Job:
    base = job(kind, number)
    return base.model_copy(update={"payload": base.payload | payload})


async def put(pool: Pool, feature: Feature, state: FeatureState, **data: Any) -> Feature:
    """Move a feature straight to a state (tests only: skips the diagram)."""
    from psycopg.types.json import Jsonb

    async with pool.connection() as conn:
        await conn.execute(
            "UPDATE features SET state = %s, data = data || %s, updated_at = now()"
            " WHERE number = %s",
            (state.value, Jsonb(data), feature.number),
        )
    found = await FeatureStore(pool).by_number(feature.number)
    assert found
    return found


# ---- the flow --------------------------------------------------------------------------


async def test_pause_stops_new_steps_and_resume_picks_them_up(
    flow: PlanningFlow, pool: Pool
) -> None:
    feature = await new_feature(pool, 3, started=False)
    assert await flow.pause(act("feature.pause", 3)) == {
        "ignored": "not an active, running feature"
    }
    feature = await flow.store.start(feature, actor="alexander")  # triage, nothing queued yet

    assert await flow.pause(act("feature.pause", 3)) == {"paused": True}
    assert await flow.pause(act("feature.pause", 3)) == {"ignored": "already paused"}
    paused = await flow.store.by_number(3)
    assert paused and paused.paused_by == "alexander" and paused.updated_at == feature.updated_at
    await flow.advance(paused)
    assert paused.state == S.TRIAGE and await queued(pool, "spec.draft") == []

    resumed = await flow.resume(act("feature.resume", 3))
    assert resumed == {"paused": False, "state": "spec_drafting"}
    assert len(await queued(pool, "spec.draft")) == 1
    notes = [n.body for n in await flow.notes.for_feature(REPO, 3)]
    assert notes == ["Paused by alexander.", "Resumed by alexander."]


async def test_a_paused_feature_starts_no_tasks(pool: Pool) -> None:
    feature = await new_feature(pool, 3)
    feature = await put(pool, feature, S.IN_DELIVERY)
    await FeatureStore(pool).set_paused(feature, paused=True, actor="alexander")
    await TaskStore(pool).record(REPO, 3, "T1", title="Core", state=T.READY, plan_revision=1)
    planning = PlanningFlow(FeatureStore(pool), JobQueue(pool), NoteStore(pool))
    delivery = DeliveryFlow(
        FeatureStore(pool), TaskStore(pool), TaskRunStore(pool), JobQueue(pool),
        NoteStore(pool), lambda r: None, planning=planning,  # type: ignore[arg-type,return-value]
    )  # fmt: skip
    result = await delivery.schedule(act("task.schedule", 0))
    assert result == {"started": [], "waiting": {"F-3/T1": "feature paused"}}


async def test_an_answer_resumes_a_blocked_feature(flow: PlanningFlow, pool: Pool) -> None:
    feature = await new_feature(pool, 3)
    feature = await put(pool, feature, S.BLOCKED_HUMAN, blocked_from="spec_drafting")
    await flow.notes.say(REPO, 3, "Case-insensitive, please.", author="alexander")
    assert await flow.answer(act("feature.answer", 3)) == {"state": "spec_drafting"}
    assert len(await queued(pool, "spec.draft")) == 1
    assert (await flow.store.history(REPO, 3))[-1].reason == "answered by alexander"
    assert "not waiting" in (await flow.answer(act("feature.answer", 3)))["ignored"]
    # The writer reads people's comments as the discussion.
    assert await flow.discussion(feature) == [
        {"user": {"login": "alexander", "type": "User"}, "body": "Case-insensitive, please."}
    ]


async def test_an_answer_takes_needs_info_back_to_triage(flow: PlanningFlow, pool: Pool) -> None:
    feature = await new_feature(pool, 3)
    await put(pool, feature, S.NEEDS_INFO)
    assert await flow.answer(act("feature.answer", 3)) == {"state": "spec_drafting"}


async def test_replan_and_spec_change_from_delivery(flow: PlanningFlow, pool: Pool) -> None:
    feature = await new_feature(pool, 3)
    assert "ignored" in await flow.replan(act("feature.replan", 3, reason="x"))
    await put(pool, feature, S.IN_DELIVERY)
    result = await flow.replan(act("feature.replan", 3, reason="Split T2: it's too big."))
    assert result == {"state": "decomposing"}
    replanned = await flow.store.by_number(3)
    assert replanned and replanned.data["replan"] == {
        "by": "alexander", "reason": "Split T2: it's too big.",
    }  # fmt: skip

    other = await new_feature(pool, 4)
    await put(pool, other, S.IN_DELIVERY)
    result = await flow.spec_change(act("feature.spec_change", 4, reason="AC-2 is wrong."))
    assert result == {"state": "spec_drafting"}
    assert len(await queued(pool, "spec.draft")) == 1
    assert (await flow.store.history(REPO, 4))[-1].reason == "spec change requested by alexander"


async def test_replan_waits_for_tasks_in_flight_and_a_stuck_task_is_split(pool: Pool) -> None:
    flow = PlanningFlow(FeatureStore(pool), JobQueue(pool), NoteStore(pool), tasks=TaskStore(pool))
    tasks = TaskStore(pool)
    await put(pool, await new_feature(pool, 3), S.IN_DELIVERY)
    await tasks.record(REPO, 3, "T1", title="Core", state=T.IN_REVIEW, plan_revision=1)
    t2 = await tasks.record(REPO, 3, "T2", title="CLI", state=T.READY, plan_revision=1)

    # A plan can't change under a review: re-plan, spec change and split are refused.
    refused = await flow.replan(act("feature.replan", 3, reason="Drop T2."))
    assert refused == {"ignored": "tasks in flight: T1 (in review)"}
    assert "ignored" in await flow.spec_change(act("feature.spec_change", 3, reason="x"))
    feature = await flow.store.by_number(3)
    assert feature and feature.state == S.IN_DELIVERY
    note = (await NoteStore(pool).for_feature(REPO, 3))[-1]
    assert note.kind == "warning" and "Can't change the spec while tasks are in flight" in note.body

    # T1 merged, T2 stuck: T2 is split by a re-plan that knows why it got stuck.
    t1 = await tasks.get(REPO, 3, "T1")
    assert t1
    await tasks.move(t1, T.MERGED)
    assert "isn't stuck" in (await flow.split(act("feature.split", 3, key="T2")))["ignored"]
    await tasks.move(t2, T.BLOCKED_HUMAN, data={"blocked": "- the tests time out"})
    result = await flow.split(act("feature.split", 3, key="T2", reason="Storage first."))
    assert result == {"state": "decomposing"}
    feature = await flow.store.by_number(3)
    assert feature and feature.data["replan"]["split"] == "T2"
    reason = feature.data["replan"]["reason"]
    assert reason.startswith("Split T2 (CLI): it got stuck.")
    assert "- the tests time out" in reason and "From alexander: Storage first." in reason
    assert [lt.model_dump() for lt in await flow.live_tasks(feature)] == [
        {"key": "T1", "state": "merged", "pr": None, "shipped": True},
        {"key": "T2", "state": "blocked_human", "pr": None, "shipped": False},
    ]


def test_actions_by_state() -> None:
    from datetime import UTC, datetime

    now = datetime.now(UTC)

    def f(state: FeatureState, **kw: Any) -> Feature:
        return Feature(repo=REPO, number=1, title="t", state=state, created_at=now,
                       updated_at=now, **kw)  # fmt: skip

    assert actions(f(S.DRAFT)) == ["start", "cancel"]
    assert actions(f(S.SPEC_DRAFTING)) == ["pause", "cancel"]
    assert actions(f(S.SPEC_DRAFTING, paused_at=now)) == ["resume", "cancel"]
    assert actions(f(S.BLOCKED_HUMAN)) == ["pause", "retry", "cancel"]
    assert actions(f(S.IN_DELIVERY)) == ["pause", "replan", "spec_change", "cancel"]
    assert actions(f(S.VERIFYING)) == ["pause", "replan", "cancel"]
    assert actions(f(S.CANCELLED)) == ["start"]


def test_board_columns() -> None:
    from datetime import UTC, datetime

    now = datetime.now(UTC)

    def f(n: int, state: FeatureState, **data: Any) -> Feature:
        return Feature(repo=REPO, number=n, title="t", state=state, created_at=now,
                       updated_at=now, data=data)  # fmt: skip

    columns = dict(board([
        f(1, S.DRAFT), f(2, S.SPEC_APPROVAL), f(3, S.BLOCKED_HUMAN, blocked_from="decomposing"),
        f(4, S.IN_DELIVERY), f(5, S.CANCELLED), *[f(10 + i, S.DONE) for i in range(12)],
    ], done_limit=3))  # fmt: skip
    assert [x.number for x in columns["Draft"]] == [1]
    assert [x.number for x in columns["Spec"]] == [2]
    assert [x.number for x in columns["Plan"]] == [3]  # blocked: where it stopped
    assert [x.number for x in columns["Delivery"]] == [4]
    assert len(columns["Done"]) == 3 and all(
        5 not in [x.number for x in c] for c in columns.values()
    )


# ---- the inbox -------------------------------------------------------------------------


async def test_inbox_shows_what_waits_on_each_person(pool: Pool) -> None:
    users, notes = UserStore(pool), NoteStore(pool)
    alexander = await users.create("alexander", PASSWORD, is_admin=True)
    bob = await users.create("bob", PASSWORD)
    inbox = Inbox(FeatureStore(pool), TaskStore(pool), notes, users)

    await new_feature(pool, 1, "Mine, a draft", started=False)
    blocked = await new_feature(pool, 2, "Mine, blocked")
    await notes.post(REPO, 2, "Which **format**?", kind="question")
    await put(pool, blocked, S.BLOCKED_HUMAN, blocked_from="spec_drafting")
    bobs = await new_feature(pool, 3, "Bob's", created_by="bob")
    bobs = await put(pool, bobs, S.IN_DELIVERY)
    await TaskStore(pool).record(REPO, 3, "T1", title="Core", state=T.READY, plan_revision=1)
    t1 = await TaskStore(pool).get(REPO, 3, "T1")
    assert t1
    await TaskStore(pool).move(t1, T.IN_PROGRESS)
    t1 = await TaskStore(pool).get(REPO, 3, "T1")
    assert t1
    await TaskStore(pool).move(t1, T.BLOCKED_HUMAN, data={"blocked": "tests fail\nmore"})

    mine = await inbox.for_user(alexander)
    assert [(i.kind, i.ref) for i in mine] == [("blocked", "F-2"), ("draft", "F-1")]
    assert mine[0].what == "Stopped in spec drafting: needs you" and "format" in mine[0].detail
    assert await inbox.count(alexander) == 1  # drafts don't count

    [task] = await inbox.for_user(bob)
    assert (task.kind, task.ref, task.what) == ("task", "F-3/T1", "T1 stopped: tests fail")

    await users.set_disabled("bob", True)  # nobody owns F-3 now: the admin sees it
    assert ("task", "F-3/T1") in [(i.kind, i.ref) for i in await inbox.for_user(alexander)]


# ---- the web ---------------------------------------------------------------------------


@pytest.fixture
async def client(pool: Pool) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(pool, repos=[REPO])
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
        yield c


async def as_user(pool: Pool, client: httpx.AsyncClient, name: str, *, admin: bool = False) -> str:
    await UserStore(pool).create(name, PASSWORD, is_admin=admin)
    await log_in(client, name)
    return csrf_from((await client.get("/")).text)


async def jobs(pool: Pool) -> list[tuple[str, dict[str, Any]]]:
    return [(j.kind, j.payload) for j in await JobQueue(pool).list()]


async def test_pause_resume_and_reasoned_actions(pool: Pool, client: httpx.AsyncClient) -> None:
    csrf = await as_user(pool, client, "alexander")
    feature = await put(pool, await new_feature(pool, 3), S.IN_DELIVERY)
    page = (await client.get("/features/3")).text
    assert (
        'action="/features/3/pause"' in page and "Re-plan…" in page and "Change the spec…" in page
    )

    await client.post("/features/3/pause", data={"csrf_token": csrf})
    await client.post("/features/3/pause", data={"csrf_token": csrf})
    assert [k for k, _ in await jobs(pool)] == ["feature.pause", "feature.pause"]  # handler dedupes

    no_reason = await client.post("/features/3/replan", data={"csrf_token": csrf, "reason": " "})
    assert no_reason.status_code == 400
    ok = await client.post("/features/3/replan", data={"csrf_token": csrf, "reason": "Split T2."})
    assert ok.status_code == 303
    assert [j for j in await jobs(pool) if j[0] == "feature.replan"] == [("feature.replan", {
        "repo": REPO, "number": 3, "actor": "alexander", "reason": "Split T2.",
    })]  # fmt: skip
    [said] = await NoteStore(pool).comments(REPO, 3)
    assert said.body == "**Re-plan:** Split T2." and said.author == "alexander"

    await FeatureStore(pool).set_paused(feature, paused=True, actor="alexander")
    page = (await client.get("/features/3")).text
    assert 'action="/features/3/resume"' in page and "Paused by alexander" in page


async def test_split_a_stuck_task_and_replan_waits_in_the_ui(
    pool: Pool, client: httpx.AsyncClient
) -> None:
    csrf = await as_user(pool, client, "alexander")
    await put(pool, await new_feature(pool, 3), S.IN_DELIVERY)
    tasks = TaskStore(pool)
    await tasks.record(REPO, 3, "T1", title="Core", state=T.IN_REVIEW, plan_revision=1)
    t2 = await tasks.record(REPO, 3, "T2", title="CLI", state=T.READY, plan_revision=1)
    await tasks.move(t2, T.BLOCKED_HUMAN, data={"blocked_from": "ready"})

    page = (await client.get("/features/3")).text
    assert "Waits until no task is in flight" in page and 'action="/features/3/replan"' not in page
    busy = await client.post("/features/3/replan", data={"csrf_token": csrf, "reason": "x"})
    assert busy.status_code == 409 and "T1" in busy.text
    task_page = (await client.get("/features/3/tasks/T2")).text
    assert (
        "Split this task…" in task_page and 'action="/features/3/tasks/T2/split"' not in task_page
    )
    split = {"csrf_token": csrf, "reason": "Storage first."}
    assert (await client.post("/features/3/tasks/T2/split", data=split)).status_code == 409

    t1 = await tasks.get(REPO, 3, "T1")
    assert t1
    await tasks.move(t1, T.MERGED)
    task_page = (await client.get("/features/3/tasks/T2")).text
    assert 'action="/features/3/tasks/T2/split"' in task_page
    assert (await client.post("/features/3/tasks/T1/split", data=split)).status_code == 409
    ok = await client.post("/features/3/tasks/T2/split", data=split)
    assert ok.status_code == 303 and ok.headers["location"] == "/features/3?queued=split"
    assert [j for j in await jobs(pool) if j[0] == "feature.split"] == [("feature.split", {
        "repo": REPO, "number": 3, "actor": "alexander", "reason": "Storage first.",
        "feature": 3, "key": "T2",
    })]  # fmt: skip
    [said] = await NoteStore(pool).comments(REPO, 3)
    assert said.body == "**Split T2:** Storage first."

    # While the new plan is open, the stuck task can't be retried around it.
    await put(pool, await FeatureStore(pool).by_number(3), S.DECOMPOSING)  # type: ignore[arg-type]
    page = (await client.get("/features/3")).text
    assert 'action="/features/3/tasks/T2/retry"' not in page
    retry = await client.post("/features/3/tasks/T2/retry", data={"csrf_token": csrf})
    assert retry.status_code == 409


async def test_answer_and_comment(pool: Pool, client: httpx.AsyncClient) -> None:
    csrf = await as_user(pool, client, "alexander")
    feature = await new_feature(pool, 3)
    await NoteStore(pool).post(REPO, 3, "Which **format**?", kind="question",
                               details=("Last draft", "~~~~\n# Spec\n~~~~"))  # fmt: skip
    plain = (await client.get("/features/3")).text
    assert "Answer and continue" not in plain
    refused = await client.post("/features/3/comment",
                                data={"csrf_token": csrf, "body": "x", "answer": "1"})  # fmt: skip
    assert refused.status_code == 409

    await put(pool, feature, S.BLOCKED_HUMAN, blocked_from="spec_drafting")
    page = (await client.get("/features/3")).text
    assert "Answer and continue" in page and "Which <strong>format</strong>?" in page
    assert "<summary>Last draft</summary>" in page and "&lt;details" not in page
    await client.post("/features/3/comment",
                      data={"csrf_token": csrf, "body": "CSV.", "answer": "1"})  # fmt: skip
    await client.post("/features/3/comment", data={"csrf_token": csrf, "body": "Thanks!"})
    empty = await client.post("/features/3/comment", data={"csrf_token": csrf, "body": " "})
    assert empty.status_code == 400
    notes = await NoteStore(pool).for_feature(REPO, 3)
    question, answer, thanks = notes
    assert (answer.body, answer.author, answer.reply_to) == ("CSV.", "alexander", question.id)
    assert thanks.reply_to is None
    assert [k for k, _ in await jobs(pool)] == ["feature.answer"]
    page = (await client.get("/features/3")).text
    assert "<strong>alexander</strong> answered" in page


async def test_only_the_owner_or_an_admin_acts(pool: Pool, client: httpx.AsyncClient) -> None:
    await UserStore(pool).create("alexander", PASSWORD)  # owns F-3
    csrf = await as_user(pool, client, "bob")
    await new_feature(pool, 3)
    page = (await client.get("/features/3")).text
    assert 'action="/features/3/pause"' not in page and 'action="/features/3/edit"' not in page
    assert (await client.post("/features/3/pause", data={"csrf_token": csrf})).status_code == 403
    assert (
        await client.post("/features/3/owner", data={"csrf_token": csrf, "owner": "bob"})
    ).status_code == 403
    # Anyone may comment.
    ok = await client.post("/features/3/comment", data={"csrf_token": csrf, "body": "+1"})
    assert ok.status_code == 303


async def test_change_the_owner(pool: Pool, client: httpx.AsyncClient) -> None:
    await UserStore(pool).create("bob", PASSWORD)
    csrf = await as_user(pool, client, "alexander")
    await new_feature(pool, 3)
    bad = await client.post("/features/3/owner", data={"csrf_token": csrf, "owner": "eve"})
    assert bad.status_code == 400
    await client.post("/features/3/owner", data={"csrf_token": csrf, "owner": "bob"})
    feature = await FeatureStore(pool).by_number(3)
    assert feature and feature.owner == "bob"
    [note] = await NoteStore(pool).for_feature(REPO, 3)
    assert note.body == "alexander made bob the owner (was alexander)."
    # Bob owns it now; alexander isn't an admin, so the buttons are gone for him.
    assert 'action="/features/3/pause"' not in (await client.get("/features/3")).text


async def test_inbox_board_and_navigation(pool: Pool, client: httpx.AsyncClient) -> None:
    await as_user(pool, client, "alexander")
    blocked = await new_feature(pool, 3, "Tags")
    await put(pool, blocked, S.BLOCKED_HUMAN, blocked_from="decomposing")
    home = (await client.get("/")).text
    assert '<span class="badge">1</span>' in home and "Stopped in decomposing" in home
    assert 'hx-boost="true"' in home and "/static/vendor/htmx.min.js" in home
    board_page = (await client.get("/board")).text
    assert "tile-blocked" in board_page and "F-3" in board_page
    assert (await client.get("/static/vendor/htmx.min.js")).status_code == 200


async def test_the_board_shows_each_features_tasks_as_coloured_lines(
    pool: Pool, client: httpx.AsyncClient
) -> None:
    """Delivered and in-flight tasks in their state, a plan in review's new tasks as
    planned, cancelled ones left out; the full title and state on hover."""
    from sf.models.plan import PlannedTask, TaskPlan
    from sf.pipelines.planning.decomposer import PlanDraftStore
    from sf.pipelines.planning.plan_md import render_plan

    await as_user(pool, client, "alexander")
    tasks = TaskStore(pool)
    await put(pool, await new_feature(pool, 3, "Tags"), S.IN_DELIVERY)
    await tasks.record(REPO, 3, "T1", title="Core filter", state=T.DEPLOYED, plan_revision=1)
    await tasks.record(REPO, 3, "T2", title="Accept repeated --tag flags in the CLI",
                       state=T.IN_REVIEW, plan_revision=1)  # fmt: skip
    await tasks.record(REPO, 3, "T3", title="Dropped", state=T.CANCELLED, plan_revision=2)
    # The reviewer approved; the gate waits on a person (a big change): it needs you.
    await tasks.record(REPO, 3, "T4", title="Docs", state=T.IN_REVIEW, plan_revision=1)
    async with pool.connection() as conn:
        await conn.execute(
            "UPDATE tasks SET data = jsonb_build_object('gate', jsonb_build_object("
            "'approved', false, 'waiting', jsonb_build_array('tech_owners (apps/notes-cli)')))"
            " WHERE feature = 3 AND key = 'T4'"
        )

    def planned(key: str, title: str) -> PlannedTask:
        return PlannedTask.model_validate({
            "key": key, "title": title, "kind": "code", "package": "apps/notes-cli",
            "touches": ["apps/notes-cli/**"], "implements": ["AC-1"], "size": "S",
        })  # fmt: skip

    plan = TaskPlan(feature=4, title="Export", spec_version=1, spec_sha="abcdef123456",
                    revision=1, tasks=[planned("T1", "Export as CSV"),
                                       planned("T2", "Export button")])  # fmt: skip
    export = await new_feature(pool, 4, "Export")
    draft = await PlanDraftStore(pool).save(
        repo=REPO, number=4, job_id=1, revision=1, path="specs/4-export/plan.md",
        spec_sha="abcdef123456", base_sha="b", markdown=render_plan(plan, ["AC-1"]),
        summary="", valid=True, issues=[], attempts=1, cost_usd=0, transcripts=[],
    )  # fmt: skip
    await put(pool, export, S.PLAN_APPROVAL,
              plan_draft={"id": draft.id})  # fmt: skip
    await new_feature(pool, 5, "Not planned yet")

    page = (await client.get("/board")).text
    assert '<span class="task-swatch task-in_review"></span> in review' in page  # the legend
    assert ('class="task-line task-deployed" title="T1 Core filter — deployed"><span '
            'class="id">T1</span> Core filter') in page  # fmt: skip
    assert 'title="T2 Accept repeated --tag flags in the CLI — in review · Waits for CI' in page
    assert ('class="task-line task-awaiting_approval" title="T4 Docs — needs you · Waits for '
            'a review') in page  # fmt: skip
    assert "task-swatch task-awaiting_approval" not in page  # the legend has "needs you" once
    assert "Dropped" not in page
    assert 'class="task-line task-planned" title="T1 Export as CSV — planned"' in page
    assert 'title="T2 Export button — planned"' in page
    assert page.count('class="task-lines"') == 2  # F-5 has no tasks yet
    # A changed stylesheet gets a new URL, so no browser keeps a stale copy.
    assert '<link rel="stylesheet" href="/static/style.css?v=' in page
