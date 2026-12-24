"""A coder's spec problem (ARCHITECTURE.md §5.5): the feature's other tasks wait, Change
the spec opens with every problem filled in, and the new plan starts the tasks again."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from sf.db import Pool
from sf.models.plan import PlannedTask, TaskPlan
from sf.orchestrator.delivery import DeliveryFlow
from sf.orchestrator.feature import FeatureStore
from sf.orchestrator.tasks import PlanApplier, TaskState, TaskStore
from sf.pipelines.delivery.coder import CodeResult, TestResult
from sf.web.app import spec_problems
from tests.db_fixtures import new_feature
from tests.test_delivery import StubCoder, TaskRepo, notes_of, run_delivery
from tests.test_delivery import in_delivery as in_delivery
from tests.test_feature_actions import as_user
from tests.test_plan_flow import GOOD, task
from tests.test_plan_flow import decomposing as decomposing
from tests.test_planning import REPO
from tests.test_repos import ui
from tests.test_spec_writer import repo as repo

T = TaskState
PROBLEM = "AC-2 says tags combine with OR,\nbut AC-1 says AND."


def spec_problem(notes: str = PROBLEM) -> CodeResult:
    return CodeResult(
        status="spec_problem", summary="", commit_message="", notes=notes, base_sha="main123",
        changed=[], tests=TestResult(command=[], exit_code=0), problems=[], attempts=1,
        cost_usd=Decimal("0.3"), transcripts=[],
    )  # fmt: skip


async def test_a_spec_problem_holds_the_features_other_tasks_and_fills_in_the_form(
    in_delivery: tuple[DeliveryFlow, TaskRepo, StubCoder], pool: Pool
) -> None:
    delivery, _, coder = in_delivery
    tasks = TaskStore(pool)
    await run_delivery(delivery, pool, "task.schedule")
    coder.results.append(spec_problem())
    [stopped] = await run_delivery(delivery, pool, "task.code")
    assert stopped["state"] == "spec_change_requested"
    feature = await FeatureStore(pool).get(REPO, 3)
    assert feature is not None
    t1 = await tasks.get(REPO, 3, "T1")
    assert t1 and t1.data["spec_problem"] == PROBLEM
    assert t1.data["spec_problem_sha"] == feature.data["spec_approved"]["merge_sha"]
    [asked] = [n for n in await notes_of(pool, "T1") if n.kind == "question"]
    assert "> AC-2 says tags combine with OR,\n> but AC-1 says AND." in asked.body
    assert "other tasks don't start" in asked.body

    # Another ready task of the feature waits for the spec change.
    t2 = await tasks.get(REPO, 3, "T2")
    assert t2 is not None
    await tasks.record(REPO, 3, "T2", title=t2.title, state=T.READY, plan_revision=1)
    [scheduled] = await run_delivery(delivery, pool, "task.schedule")
    assert scheduled == {
        "started": [],
        "waiting": {"F-3/T2": "waits for the spec change T1 asked for"},
    }

    async with ui(pool, [REPO]) as client:
        await as_user(pool, client, "owner2", admin=True)
        page = (await client.get("/features/3")).text
        assert '<details class="action-form" id="spec_change" open>' in page
        problem = "AC-2 says tags combine with OR, but AC-1 says AND."
        assert f"- T1 (Filter by all tags in the core): {problem}" in page
        task_page = (await client.get("/features/3/tasks/T1")).text
        assert "The coder found a problem with the spec" in task_page
        assert 'href="/features/3#spec_change"' in task_page


def test_one_reason_for_every_waiting_task() -> None:
    def t(key: str, state: TaskState, problem: str | None) -> Any:
        return type("Task", (), {"key": key, "title": f"Task {key}", "state": state,
                                 "data": {"spec_problem": problem}})()  # fmt: skip

    assert spec_problems([t("T1", T.READY, None)]) is None
    reason = spec_problems([
        t("T1", T.SPEC_CHANGE_REQUESTED, "AC-1 is vague"),
        t("T2", T.MERGED, "old"),  # settled already
        t("T3", T.SPEC_CHANGE_REQUESTED, "AC-3\ncontradicts AC-2"),
    ])  # fmt: skip
    assert reason == (
        "The coder found problems with the spec:\n\n"
        "- T1 (Task T1): AC-1 is vague\n- T3 (Task T3): AC-3 contradicts AC-2\n\n"
        "Change the spec so these tasks can be done as written."
    )


async def test_a_plan_from_a_newer_spec_starts_the_waiting_tasks_again(pool: Pool) -> None:
    await new_feature(pool, 3)
    store = TaskStore(pool)
    applier = PlanApplier(store)

    def plan(revision: int, sha: str, tasks: list[PlannedTask]) -> TaskPlan:
        return TaskPlan(feature=3, title="X", spec_version=1, spec_sha=sha,
                        revision=revision, tasks=tasks)  # fmt: skip

    t3 = task("T3", "apps/notes-cli", title="Docs", depends_on=["T2"])
    await applier.apply(REPO, 3, plan(1, "aaaaaaa", [*GOOD, t3]))

    async def stop(key: str, sha: str | None) -> None:
        found = await store.get(REPO, 3, key)
        assert found is not None
        await store.record(REPO, 3, key, title=found.title, state=T.IN_PROGRESS, plan_revision=1)
        found = await store.get(REPO, 3, key)
        assert found is not None
        data = {"spec_problem": f"{key} problem", "spec_problem_sha": sha}
        await store.move(found, T.SPEC_CHANGE_REQUESTED, data=data)

    await stop("T1", "aaaaaaa0123456789")
    await stop("T3", None)  # stopped before the spec was recorded

    # A re-plan on the same spec doesn't settle anything.
    same = {t.key: t.state for t in await applier.apply(REPO, 3, plan(2, "aaaaaaa", [*GOOD, t3]))}
    assert same["T1"] == T.SPEC_CHANGE_REQUESTED
    assert same["T3"] == T.BLOCKED  # no spec recorded: any later plan settles it (waits on T2)

    # The new spec's plan: T1 is ready again and its problem settled.
    newer = {t.key: t for t in await applier.apply(REPO, 3, plan(3, "bbbbbbb", [*GOOD, t3]))}
    assert newer["T1"].state == T.READY
    assert newer["T1"].data["spec_problem"] is None
    assert newer["T1"].data["settled_spec_problem"] == "T1 problem"
    assert newer["T2"].state == T.BLOCKED  # untouched: it waits for T1
