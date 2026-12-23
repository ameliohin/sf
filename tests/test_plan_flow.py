"""Decomposer → plan review in the factory → commit → tasks (roadmap 1.8-1.9, 3.5, 3.7)."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast

import pytest

from sf.accounts import TeamStore, UserStore
from sf.agents.base import AgentRequest, AgentResult, Usage
from sf.checks.validate import check_plan_file
from sf.db import Pool
from sf.gate.keeper import Gatekeeper
from sf.gate.store import (
    AccountDirectory,
    ApprovalStore,
    Item,
    MergeLog,
    ThreadStore,
    content_hash,
)
from sf.github.repo import Repo
from sf.jobs.queue import JobQueue
from sf.models.config import Backend
from sf.models.plan import PlannedTask
from sf.orchestrator.feature import FeatureState, FeatureStore
from sf.orchestrator.notes import NoteStore
from sf.orchestrator.planning import PlanningFlow
from sf.orchestrator.tasks import PlanApplier, TaskState, TaskStore
from sf.pipelines.planning.decomposer import Decomposer, PlanDraftOutput, PlanDraftStore
from sf.pipelines.planning.plan_md import parse_plan
from sf.pipelines.planning.spec_writer import Reply, SpecDraftStore, SpecWriter
from sf.workspace import RepoMirror, Workspace
from tests.db_fixtures import new_feature
from tests.test_feature_actions import act
from tests.test_gate import Cycle, FakeRepo, Mirror
from tests.test_planning import REPO
from tests.test_spec_writer import ScriptedAgent, spec
from tests.test_spec_writer import drafting as start_drafting
from tests.test_spec_writer import repo as repo
from tests.test_spec_writer import spec as spec_text

S = FeatureState
SPEC_PATH = "specs/3-filter-notes-by-several-tags-in-the-cli/spec.md"
PLAN_PATH = "specs/3-filter-notes-by-several-tags-in-the-cli/plan.md"
MERGE_SHA = "m1" + "0" * 38


def task(key: str, package: str, **kw: Any) -> PlannedTask:
    fields: dict[str, Any] = {
        "key": key, "title": f"Task {key}", "kind": "code", "package": package,
        "touches": [f"{package}/src/**"], "implements": ["AC-1"],
        "acceptance": ["Works"], "tests": [f"{package}/tests/test_tags.py"], "size": "S",
    } | kw  # fmt: skip
    return PlannedTask.model_validate(fields)


GOOD = [
    task("T1", "packages/notes-core", title="Filter by all tags in the core"),
    task("T2", "apps/notes-cli", title="Accept repeated --tag flags", depends_on=["T1"]),
]


class PlanAgent:
    name = Backend.CLAUDE

    def __init__(self, *plans: list[PlannedTask]) -> None:
        self.plans = list(plans)
        self.requests: list[AgentRequest] = []
        self.replies: list[tuple[int, str]] = []

    async def run(self, request: AgentRequest) -> AgentResult:
        self.requests.append(request)
        return AgentResult(
            backend=self.name,
            output=PlanDraftOutput(
                title="Filter notes by several tags",
                tasks=self.plans.pop(0),
                summary="Core filter first, then the CLI flag.",
                replies=[Reply(comment_id=c, reply=r) for c, r in self.replies],
            ),
            changed_files=[],
            usage=Usage(cost_usd=0.1, duration_s=20),
        )


class PlanMirror(Mirror):
    """Like the gate fixture, but files merged to main show on main."""

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.on_main: set[str] = set()

    async def show(self, ref: str, path: str) -> str | None:
        if ref == "refs/heads/main" and path.startswith("specs/") and path not in self.on_main:
            return None
        f = self.root / path
        return f.read_text() if f.is_file() else None

    @contextlib.asynccontextmanager
    async def checkout(self, ref: str = "main", *, fetch: bool = True) -> AsyncIterator[Workspace]:
        self.checked_out = ref
        async with super().checkout(ref, fetch=fetch) as ws:
            yield ws


class Planner(Cycle):
    async def run(self, kind: str) -> list[dict[str, Any]]:
        queue, results = JobQueue(self.pool), []
        handlers = {
            "spec.draft": self.flow.draft_spec, "plan.draft": self.flow.draft_plan,
            "gate.check": self.flow.gate_check, "plan.apply": self.flow.apply_plan,
            "plan.edit": self.flow.edit,
        }  # fmt: skip
        while claimed := await queue.claim("w", kinds=[kind]):
            results.append(await handlers[kind](claimed))
            await queue.complete(claimed, "w", results[-1])
        return results

    async def plan_subject(self) -> str:
        draft = await PlanDraftStore(self.pool).latest(REPO, 3)
        assert draft is not None
        return content_hash(draft.markdown)

    async def decide_plan(self, verdict: str, body: str = "") -> None:
        await ApprovalStore(self.pool).record(
            Item(repo=REPO, gate="plan", feature=3), subject=await self.plan_subject(),
            username="alexander", verdict=verdict, body=body,  # type: ignore[arg-type]
        )  # fmt: skip
        await JobQueue(self.pool).enqueue("gate.check", {"repo": REPO, "number": 3}, key=None)


@pytest.fixture
async def decomposing(pool: Pool, repo: Path) -> tuple[Planner, PlanAgent, PlanMirror]:
    """The spec is approved and committed: the feature is in `decomposing`."""
    await UserStore(pool).create("alexander", "correct horse battery")
    fake, mirror = FakeRepo(), PlanMirror(repo)
    mirrors = cast(dict[str, RepoMirror], {REPO: mirror})
    agent = PlanAgent()
    drafts, plan_drafts = SpecDraftStore(pool), PlanDraftStore(pool)
    gatekeeper = Gatekeeper(
        lambda r: cast(Repo, fake), ApprovalStore(pool), MergeLog(pool),
        directory=lambda: AccountDirectory(UserStore(pool), TeamStore(pool)),
    )  # fmt: skip
    flow = PlanningFlow(
        FeatureStore(pool), JobQueue(pool), NoteStore(pool),
        writer=SpecWriter(ScriptedAgent(spec()), mirrors, drafts), drafts=drafts,
        repos=lambda r: cast(Repo, fake), gatekeeper=gatekeeper, threads=ThreadStore(pool),
        decomposer=Decomposer(agent, mirrors, plan_drafts), plan_drafts=plan_drafts,
        tasks=TaskStore(pool),
    )  # fmt: skip
    await start_drafting(flow, pool)
    planner = Planner(pool, flow, fake, cast(ScriptedAgent, agent))
    await planner.run("spec.draft")
    await planner.decide("approve")
    await planner.run("gate.check")
    assert (await planner.feature()).state == S.DECOMPOSING
    mirror.on_main.add(SPEC_PATH)
    (repo / SPEC_PATH).parent.mkdir(parents=True, exist_ok=True)
    (repo / SPEC_PATH).write_text(fake.branch[SPEC_PATH])
    return planner, agent, mirror


async def test_full_plan_cycle(
    decomposing: tuple[Planner, PlanAgent, PlanMirror], pool: Pool
) -> None:
    planner, agent, mirror = decomposing
    fake, store, notes = planner.fake, FeatureStore(pool), NoteStore(pool)
    plan_item = Item(repo=REPO, gate="plan", feature=3)

    async def last_note() -> str:
        return (await notes.for_feature(REPO, 3))[-1].body

    assert "decomposer splits it into tasks" in await last_note()

    # 1. Draft: the first plan is invalid (AC-9 doesn't exist), the retry fixes it.
    bad = [task("T1", "packages/notes-core", implements=["AC-9"])]
    agent.plans += [bad, GOOD]
    [drafted] = await planner.run("plan.draft")
    assert drafted["valid"] and drafted["state"] == "plan_review"
    first, retry = agent.requests[0].prompt, agent.requests[1].prompt
    assert "### AC-1: Filter by two tags" in first and "repo graph" in first.lower()
    assert "not an active AC" in retry and "plan.coverage" in retry
    assert mirror.checked_out == MERGE_SHA  # planned from the commit that merged the spec

    # 2. Review in the factory: SF rendered plan.md, pinned to the merged spec.
    feature = await store.get(REPO, 3)
    assert feature and feature.state == S.PLAN_APPROVAL
    draft = await PlanDraftStore(pool).latest(REPO, 3)
    assert draft is not None
    plan = parse_plan(draft.markdown)
    assert plan.spec_sha == MERGE_SHA[:12] and plan.revision == 1
    assert [t.key for t in plan.tasks] == ["T1", "T2"]
    assert "plan rev 1 is ready for review" in await last_note()

    # 3. The plan gate (tech owners), waiting until approved.
    [pending] = await planner.run("gate.check")
    assert pending["approved"] is False and pending["waiting"] == ["tech_owners (any)"]

    # 4. Changes requested with a thread: the decomposer revises the plan.
    root = await ThreadStore(pool).comment(
        plan_item, "T2 needs a test for no matches.", subject=await planner.plan_subject(),
        author="alexander", anchor="T2",
    )  # fmt: skip
    await planner.decide_plan("request_changes")
    [result] = await planner.run("gate.check")
    assert result["state"] == "decomposing" and result["revision_round"] == 1
    revised = [GOOD[0], GOOD[1].model_copy(update={"tests": ["no-match test", "two-tag test"]})]
    agent.plans.append(revised)
    agent.replies = [(root.id, "Added a no-match test to T2.")]
    [redrafted] = await planner.run("plan.draft")
    assert redrafted["valid"]
    prompt = agent.requests[-1].prompt
    assert "This is a revision" in prompt and "T2 needs a test for no matches." in prompt
    assert mirror.checked_out == MERGE_SHA
    [thread] = await ThreadStore(pool).open_threads(plan_item)
    assert [r.body for r in thread.replies] == ["Added a no-match test to T2."]
    assert fake.branch_name == "sf/spec-3"  # no plan commit before approval

    # 5. Approve: SF commits plan.md and merges, then one task row per planned task.
    await planner.decide_plan("approve")
    checks = await planner.run("gate.check")
    [merged] = [c for c in checks if "approvers" in c]
    assert merged["state"] == "in_delivery" and merged["approvers"] == ["alexander"]
    assert fake.branch_name == "sf/plan-3" and "no-match test" in fake.branch[PLAN_PATH]
    feature = await store.get(REPO, 3)
    assert feature and feature.plan_revision == 1 and feature.data["review_rounds"] == 0

    [applied] = await planner.run("plan.apply")
    assert applied == {"state": "in_delivery", "tasks": ["T1", "T2"]}
    t1, t2 = await TaskStore(pool).for_feature(REPO, 3)
    assert (t1.ref, t1.title, t1.state) == (
        "F-3/T1",
        "Filter by all tags in the core",
        TaskState.READY,
    )
    assert (t2.key, t2.state, t2.plan_revision) == ("T2", TaskState.BLOCKED, 1)
    listed = await last_note()
    assert "Plan rev 1 is approved" in listed
    assert "| T2 | Accept repeated --tag flags | T1 | blocked |" in listed

    # Applying again changes nothing.
    await planner.flow.advance(feature)
    assert await planner.run("plan.apply") == []


def edit(base: int, markdown: str) -> dict[str, Any]:
    return {"repo": REPO, "number": 3, "kind": "plan", "base": base, "actor": "alexander",
            "markdown": markdown}  # fmt: skip


async def test_a_persons_plan_edit_is_validated(
    decomposing: tuple[Planner, PlanAgent, PlanMirror], pool: Pool
) -> None:
    planner, agent, _ = decomposing
    agent.plans.append(GOOD)
    await planner.run("plan.draft")
    base = await PlanDraftStore(pool).latest(REPO, 3)
    assert base is not None
    queue = JobQueue(pool)
    edited = base.markdown.replace("Filter by all tags in the core", "Filter by every tag")
    await queue.enqueue("plan.edit", edit(base.id, edited), key=None)
    [ok] = await planner.run("plan.edit")
    assert ok["valid"] is True
    draft = await PlanDraftStore(pool).latest(REPO, 3)
    assert draft and draft.author == "alexander" and "Filter by every tag" in draft.markdown
    broken = draft.markdown.replace("AC-1", "AC-9")
    await queue.enqueue("plan.edit", edit(draft.id, broken), key=None)
    [bad] = await planner.run("plan.edit")
    assert bad["valid"] is False


async def test_a_new_plan_revision_keeps_progress_and_cancels_dropped_tasks(pool: Pool) -> None:
    from sf.models.plan import TaskPlan

    await new_feature(pool, 3)
    store = TaskStore(pool)
    applier = PlanApplier(store)

    def plan(revision: int, tasks: list[PlannedTask]) -> TaskPlan:
        return TaskPlan(feature=3, title="X", spec_version=1, spec_sha="abcdef123456",
                        revision=revision, tasks=tasks)  # fmt: skip

    def states(tasks: list[Any]) -> list[tuple[str, TaskState, int]]:
        return sorted((t.key, t.state, t.plan_revision) for t in tasks)

    first = await applier.apply(REPO, 3, plan(1, GOOD))
    assert states(first) == [("T1", TaskState.READY, 1), ("T2", TaskState.BLOCKED, 1)]
    assert states(await applier.apply(REPO, 3, plan(1, GOOD))) == states(first)  # a repeat

    t1 = await store.get(REPO, 3, "T1")
    assert t1 is not None
    await store.move(t1, TaskState.IN_PROGRESS)
    t3 = task("T3", "apps/notes-cli", title="Document the flag", depends_on=["T1"])
    dropped = GOOD[1].model_copy(update={"status": "cancelled"})
    second = await applier.apply(REPO, 3, plan(2, [GOOD[0], dropped, t3]))
    assert states(second) == [
        ("T1", TaskState.IN_PROGRESS, 2),  # work in flight is kept
        ("T2", TaskState.CANCELLED, 2),
        ("T3", TaskState.BLOCKED, 2),
    ]


def test_sf_validate_checks_plans_against_the_merged_spec() -> None:
    from sf.models.plan import TaskPlan
    from sf.pipelines.planning.plan_md import render_plan

    text = render_plan(
        TaskPlan(
            feature=3, title="X", spec_version=1, spec_sha=MERGE_SHA[:12], revision=1, tasks=GOOD
        )
    )
    known = {"apps/notes-cli", "packages/notes-core"}
    kw: dict[str, Any] = {"known_packages": known, "previous_text": None, "max_tasks": 15}
    ok = check_plan_file(PLAN_PATH, text, spec_text=spec(), spec_sha=MERGE_SHA, **kw)
    assert ok.issues == []

    stale = check_plan_file(PLAN_PATH, text, spec_text=spec(), spec_sha="f" * 40, **kw)
    assert [i.code for i in stale.issues] == ["plan.spec_pin"]
    assert stale.lines[0] == text.splitlines().index("spec_sha: " + MERGE_SHA[:12]) + 1

    unmerged = check_plan_file(PLAN_PATH, text, spec_text=None, spec_sha=None, **kw)
    assert [i.code for i in unmerged.issues] == ["plan.no_spec"]

    broken = text.replace("- size: S", "- size: XL", 1)
    assert [i.code for i in check_plan_file(
        PLAN_PATH, broken, spec_text=spec(), spec_sha=MERGE_SHA, **kw
    ).issues] == ["plan.parse"]  # fmt: skip


async def test_follow_up_tasks_start_after_delivered_work_and_shipped_tasks_stay(
    pool: Pool,
) -> None:
    """The re-plan after a failed verification: a follow-up depending on delivered tasks
    starts at once, and a plan that drops a delivered task can't cancel shipped work."""
    from sf.models.plan import TaskPlan

    await new_feature(pool, 3)
    store = TaskStore(pool)
    applier = PlanApplier(store)

    def plan(revision: int, tasks: list[PlannedTask]) -> TaskPlan:
        return TaskPlan(feature=3, title="X", spec_version=1, spec_sha="abcdef123456",
                        revision=revision, tasks=tasks)  # fmt: skip

    await applier.apply(REPO, 3, plan(1, GOOD))
    async with pool.connection() as conn:
        await conn.execute("UPDATE tasks SET state = 'deployed' WHERE key = 'T1'")
        await conn.execute("UPDATE tasks SET state = 'merged' WHERE key = 'T2'")

    t3 = task("T3", "apps/notes-cli", title="Test the help text", depends_on=["T1", "T2"])
    t4 = task("T4", "apps/notes-cli", title="Then document it", depends_on=["T3"])
    dropped = GOOD[0].model_copy(update={"status": "cancelled"})  # the decomposer erred
    applied = await applier.apply(REPO, 3, plan(2, [dropped, GOOD[1], t3, t4]))
    assert sorted((t.key, t.state) for t in applied) == [
        ("T1", TaskState.DEPLOYED),  # shipped: never cancelled
        ("T2", TaskState.MERGED),
        ("T3", TaskState.READY),  # its dependencies were delivered before this revision
        ("T4", TaskState.BLOCKED),  # waits for T3 as usual
    ]


async def test_a_split_replan_knows_each_tasks_state_and_keeps_shipped_tasks(
    decomposing: tuple[Planner, PlanAgent, PlanMirror], pool: Pool, repo: Path
) -> None:
    """A re-plan gives the decomposer where each task is; a plan that changes a merged task
    or keeps the stuck task it should split goes back to the agent (§5.5)."""
    from sf.models.plan import TaskPlan
    from sf.models.spec import parse_spec
    from sf.pipelines.planning.plan_md import render_plan
    from tests.test_feature_actions import put

    planner, agent, mirror = decomposing
    spec_ = parse_spec(planner.fake.branch[SPEC_PATH])
    first = TaskPlan(feature=3, title="Tags", spec_version=spec_.front.version,
                     spec_sha=MERGE_SHA[:12], revision=1, tasks=GOOD)  # fmt: skip
    (repo / PLAN_PATH).write_text(render_plan(first, [ac.id for ac in spec_.active_acs]))
    mirror.on_main.add(PLAN_PATH)
    tasks = TaskStore(pool)
    await tasks.record(REPO, 3, "T1", title="Core", state=TaskState.MERGED, plan_revision=1)
    await tasks.record(REPO, 3, "T2", title="CLI", state=TaskState.BLOCKED_HUMAN,
                       plan_revision=1)  # fmt: skip
    await put(
        pool,
        await planner.feature(),
        S.DECOMPOSING,
        replan={"by": "alexander", "reason": "Split T2: tests time out.", "split": "T2"},
    )

    cli = "apps/notes-cli"
    wrong = [GOOD[0].model_copy(update={"title": "Rewritten"}), GOOD[1]]
    right = [
        GOOD[0], GOOD[1].model_copy(update={"status": "cancelled"}),
        task("T3", cli, title="Parse repeated --tag flags", depends_on=["T1"]),
        task("T4", cli, title="Filter with the parsed tags", depends_on=["T3"]),
    ]  # fmt: skip
    agent.plans += [wrong, right]
    [drafted] = await planner.run("plan.draft")
    assert drafted["valid"] and drafted["state"] == "plan_review"
    prompt, retry = agent.requests[0].prompt, agent.requests[1].prompt
    assert "Split T2: tests time out." in prompt
    assert "| T1 | merged |" in prompt and "| T2 | blocked_human |" in prompt
    assert "Task T2 got stuck and must be split" in prompt
    assert "plan.shipped" in retry and "can't change (title)" in retry and "plan.split" in retry
    draft = await PlanDraftStore(pool).latest(REPO, 3)
    assert draft and parse_plan(draft.markdown).revision == 2


async def test_applying_a_plan_closes_the_prs_of_tasks_it_cancels(pool: Pool) -> None:
    from sf.models.plan import TaskPlan
    from sf.pipelines.planning.plan_md import render_plan
    from tests.test_feature_actions import put

    dropped = GOOD[1].model_copy(update={"status": "cancelled"})
    plan = TaskPlan(feature=3, title="Tags", spec_version=1, spec_sha=MERGE_SHA[:12],
                    revision=2, tasks=[GOOD[0], dropped])  # fmt: skip

    class Plans:
        def __init__(self) -> None:
            self.closed: list[tuple[int, str]] = []

        async def file(self, path: str, ref: str) -> tuple[str, str] | None:
            return (render_plan(plan, ["AC-1"]), "sha") if path == PLAN_PATH else None

        async def close_pull(self, number: int, comment: str) -> None:
            self.closed.append((number, comment))

    fake = Plans()
    tasks = TaskStore(pool)
    flow = PlanningFlow(FeatureStore(pool), JobQueue(pool), NoteStore(pool),
                        repos=lambda r: cast(Repo, fake), tasks=tasks)  # fmt: skip
    await put(pool, await new_feature(pool, 3), S.IN_DELIVERY,
              plan_draft={"path": PLAN_PATH}, plan_approved={"revision": 2, "merge_sha": "m2",
                                                             "pr": 21})  # fmt: skip
    await tasks.record(REPO, 3, "T1", title="Core", state=TaskState.MERGED, plan_revision=1)
    t2 = await tasks.record(REPO, 3, "T2", title="CLI", state=TaskState.BLOCKED_HUMAN,
                            plan_revision=1)  # fmt: skip
    await tasks.update(t2, pr=17)

    result = await flow.apply_plan(act("plan.apply", 3))
    assert result["tasks"] == ["T1", "T2"]
    assert fake.closed == [(17, "F-3/T2 was cancelled by plan rev 2.")]
    t2 = await tasks.get(REPO, 3, "T2")
    assert t2 and t2.state == TaskState.CANCELLED


async def test_a_spec_change_replan_builds_what_changed_with_new_tasks(
    decomposing: tuple[Planner, PlanAgent, PlanMirror], pool: Pool, repo: Path
) -> None:
    """After a spec change, the decomposer is told which ACs changed; a plan that leaves a
    changed AC to merged tasks goes back to it, and the plan screen shows the changes."""
    from sf.models.plan import TaskPlan
    from sf.models.spec import parse_spec
    from sf.pipelines.planning.plan_md import render_plan
    from tests.test_feature_actions import as_user, put
    from tests.test_repos import ui

    planner, agent, mirror = decomposing
    old_text, old_sha = planner.fake.branch[SPEC_PATH], "a1b2c3d4e5f6"
    old = parse_spec(old_text)
    first = TaskPlan(feature=3, title="Tags", spec_version=1, spec_sha=old_sha, revision=1,
                     tasks=GOOD)  # fmt: skip
    (repo / PLAN_PATH).write_text(render_plan(first, [ac.id for ac in old.active_acs]))
    mirror.on_main.add(PLAN_PATH)
    new_acs = (
        "### AC-1: Filter by two tags\nGiven notes tagged a and b\n"
        "When I run `notes list --tag a --tag b`\nThen only notes with both tags are listed, "
        "newest first\n\n### AC-2: Count\nGiven a filtered list\nWhen it is printed\n"
        "Then the number of notes is printed last\n"
    )
    (repo / SPEC_PATH).write_text(spec_text(version=2, acs=new_acs))
    plain_show = mirror.show

    async def show(ref: str, path: str) -> str | None:
        return old_text if (ref, path) == (old_sha, SPEC_PATH) else await plain_show(ref, path)

    mirror.show = show  # type: ignore[method-assign]
    tasks = TaskStore(pool)
    for key in ("T1", "T2"):
        await tasks.record(REPO, 3, key, title=key, state=TaskState.MERGED, plan_revision=1)
    await put(pool, await planner.feature(), S.DECOMPOSING)

    follow_up = task("T3", "apps/notes-cli", title="Newest first, with a count",
                     implements=["AC-1", "AC-2"], depends_on=["T2"])  # fmt: skip
    agent.plans += [[*GOOD, task("T3", "apps/notes-cli", implements=["AC-2"])],
                    [*GOOD, follow_up]]  # fmt: skip
    [drafted] = await planner.run("plan.draft")
    assert drafted["valid"]
    prompt, retry = agent.requests[0].prompt, agent.requests[1].prompt
    assert "The spec changed since the current plan was made (v1 → v2)" in prompt
    assert "- AC-1 changed: Filter by two tags. It said before:" in prompt
    assert (
        "> Then only notes with both tags are listed" in prompt and "- AC-2 added: Count" in prompt
    )
    assert "plan.spec_change" in retry and "AC-1" in retry
    feature = await planner.feature()
    assert feature.data["spec_changes"]["revision"] == 2
    assert [(c["id"], c["change"]) for c in feature.data["spec_changes"]["items"]] == [
        ("AC-1", "changed"), ("AC-2", "added"),
    ]  # fmt: skip

    async with ui(pool, [REPO]) as client:
        await as_user(pool, client, "viewer")
        page = (await client.get("/features/3/plan")).text
    assert "What the spec change asks for" in page and "Spec v2 changed" in page
    assert "Then only notes with both tags are listed" in page  # what AC-1 said before
