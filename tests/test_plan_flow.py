"""Decomposer → plan PR → review → merge → task issues (roadmap 1.8-1.9)."""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast

import pytest

from sf.agents.base import AgentRequest, AgentResult, Usage
from sf.checks.approvals import ApprovalsCheck
from sf.checks.validate import check_plan_file
from sf.db import Pool
from sf.github.client import GitHubClient, Page
from sf.github.issues import Issues
from sf.github.repo import Repo
from sf.jobs.queue import JobQueue
from sf.models.config import Backend
from sf.models.plan import PlannedTask
from sf.orchestrator.feature import FeatureState, FeatureStore
from sf.orchestrator.planning import PlanningFlow
from sf.orchestrator.tasks import PlanApplier, PlanLinks, TaskStore, anchor, summarize
from sf.pipelines.planning.decomposer import Decomposer, PlanDraftOutput, PlanDraftStore
from sf.pipelines.planning.plan_md import parse_plan
from sf.pipelines.planning.spec_writer import Reply, SpecDraftStore, SpecWriter
from sf.workspace import RepoMirror
from tests.test_approvals import FakeRepo, Mirror
from tests.test_planning import BASE, REPO, FakeGitHub, job
from tests.test_spec_writer import ScriptedAgent, spec
from tests.test_spec_writer import drafting as start_drafting
from tests.test_spec_writer import repo as repo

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
    """Like the approvals fixture, but files merged to main show on main."""

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.on_main: set[str] = set()

    async def show(self, ref: str, path: str) -> str | None:
        if ref == "refs/heads/main" and path.startswith("specs/") and path not in self.on_main:
            return None
        f = self.root / path
        return f.read_text() if f.is_file() else None


class PlanRepo(FakeRepo):
    """Spec PR #20, then plan PR #21."""

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.number, self.ref = 20, "sf/spec/3-draft-1"

    def pr(self) -> dict[str, Any]:
        return super().pr() | {
            "number": self.number,
            "node_id": f"PR_{self.number}",
            "head": {"sha": self.head, "ref": self.ref},
            "merge_commit_sha": MERGE_SHA if self.merged else None,
        }

    async def open_pull(self, **kw: Any) -> dict[str, Any]:
        if kw["head"].startswith("sf/plan/"):
            self.number, self.ref = 21, kw["head"]
            self.state, self.merged, self.reviews_ = "open", False, []
            self.body = kw["body"]
        return self.pr()

    async def file(self, path: str, ref: str) -> tuple[str, str] | None:
        f = self.root / path
        return (f.read_text(), "blob") if f.is_file() and path.startswith("specs/") else None


class IssueHub(FakeGitHub):
    """FakeGitHub plus creating issues, sub-issues and dependencies."""

    def __init__(self) -> None:
        super().__init__()
        self.sub_issues: list[tuple[int, int]] = []
        self.blocked_by: list[tuple[int, int]] = []

    async def get_all(self, url: str, *, params: Any = None) -> list[Any]:
        if url == f"{BASE}/issues":
            want = (params or {}).get("labels")
            return [
                i for i in self.issues.values()
                if not want or want in {lbl["name"] for lbl in i["labels"]}
            ]  # fmt: skip
        return await super().get_all(url, params=params)

    async def post(self, url: str, json: Any) -> Any:
        parts = url.removeprefix(BASE + "/").split("/")
        if parts == ["issues"]:
            number = 100 + sum(n >= 100 for n in self.issues)
            for name in json["labels"]:
                assert name in self.repo_labels, f"label {name} was never created"
            self.issues[number] = {
                "number": number, "id": 9000 + number, "title": json["title"],
                "body": json["body"], "state": "open",
                "labels": [{"name": n} for n in json["labels"]],
            }  # fmt: skip
            return self.issues[number]
        if parts[2:] == ["sub_issues"]:
            self.sub_issues.append((int(parts[1]), json["sub_issue_id"]))
            return {}
        if parts[2:] == ["dependencies", "blocked_by"]:
            self.blocked_by.append((int(parts[1]), json["issue_id"]))
            return {}
        return await super().post(url, json)

    async def get(self, url: str, *, params: Any = None, etag: Any = None) -> Page:
        return await super().get(url, params=params, etag=etag)


@pytest.fixture
def gh() -> IssueHub:
    return IssueHub()


async def run_jobs(flow: PlanningFlow, pool: Pool, kind: str) -> list[dict[str, Any]]:
    queue, results = JobQueue(pool), []
    handlers = {
        "spec.draft": flow.draft_spec, "spec.pr": flow.open_spec_pr,
        "plan.draft": flow.draft_plan, "plan.pr": flow.open_plan_pr,
        "pr.review": flow.pr_review, "pr.closed": flow.pr_closed, "plan.apply": flow.apply_plan,
    }  # fmt: skip
    while claimed := await queue.claim("w", kinds=[kind]):
        results.append(await handlers[kind](claimed))
        await queue.complete(claimed, "w", results[-1])
    return results


def closed(number: int, merged: bool = True) -> Any:
    return job("pr.closed", number).model_copy(
        update={"payload": {"repo": REPO, "number": number, "merged": merged}}
    )


@pytest.fixture
async def decomposing(
    pool: Pool, gh: IssueHub, repo: Path
) -> tuple[PlanningFlow, PlanRepo, PlanAgent, PlanMirror]:
    """Spec PR approved and merged: the feature is in `decomposing`."""
    fake, mirror = PlanRepo(repo), PlanMirror(repo)
    mirrors = cast(dict[str, RepoMirror], {REPO: mirror})
    agent = PlanAgent()
    drafts, plan_drafts = SpecDraftStore(pool), PlanDraftStore(pool)
    flow = PlanningFlow(
        FeatureStore(pool), JobQueue(pool), lambda r: Issues(cast(GitHubClient, gh), r),
        writer=SpecWriter(ScriptedAgent(spec()), mirrors, drafts), drafts=drafts,
        repos=lambda r: cast(Repo, fake),
        approvals=ApprovalsCheck(lambda r: cast(Repo, fake), mirrors),
        decomposer=Decomposer(agent, mirrors, plan_drafts), plan_drafts=plan_drafts,
        tasks=TaskStore(pool),
    )  # fmt: skip
    await start_drafting(flow, gh)
    await run_jobs(flow, pool, "spec.draft")
    await run_jobs(flow, pool, "spec.pr")
    fake.submit(1, "APPROVED")
    fake.state, fake.merged = "closed", True
    assert (await flow.pr_closed(closed(20)))["state"] == "decomposing"
    mirror.on_main.add(SPEC_PATH)
    return flow, fake, agent, mirror


async def test_full_plan_cycle(
    decomposing: tuple[PlanningFlow, PlanRepo, PlanAgent, PlanMirror], pool: Pool, gh: IssueHub
) -> None:
    flow, fake, agent, mirror = decomposing
    store = FeatureStore(pool)
    assert any("decomposer splits it into tasks" in c["body"] for c in gh.comments[3])

    # 1. Draft: the first plan is invalid (AC-9 doesn't exist), the retry fixes it.
    bad = [task("T1", "packages/notes-core", implements=["AC-9"])]
    agent.plans += [bad, GOOD]
    [drafted] = await run_jobs(flow, pool, "plan.draft")
    assert drafted["valid"] and drafted["state"] == "plan_review"
    first, retry = agent.requests[0].prompt, agent.requests[1].prompt
    assert "### AC-1: Filter by two tags" in first and "repo graph" in first.lower()
    assert "not an active AC" in retry and "plan.coverage" in retry
    assert mirror.checked_out == MERGE_SHA  # planned from the commit that merged the spec

    # 2. Plan PR: SF renders plan.md, pinned to the merged spec.
    [opened] = await run_jobs(flow, pool, "plan.pr")
    assert opened["state"] == "plan_approval" and opened["pr"] == 21
    plan = parse_plan((fake.root / PLAN_PATH).read_text())
    assert plan.spec_sha == MERGE_SHA[:12] and plan.revision == 1
    assert [t.key for t in plan.tasks] == ["T1", "T2"]
    assert "| T2 | code | apps/notes-cli | AC-1 | T1 | S |" in fake.body
    assert any("plan (rev 1) is ready for review in #21" in c["body"] for c in gh.comments[3])
    feature = await store.get(REPO, 3)
    assert feature and "draft rev 1 in #21" in gh.issues[3]["body"]

    # 3. The plan gate (tech owners), pending until approved.
    *_, pending = await run_jobs(flow, pool, "pr.review")  # the spec stage left one too
    assert pending["approved"] is False and pending["waiting"] == ["tech_owners (any)"]

    # 4. Changes requested: the decomposer revises the plan on the same PR.
    fake.submit(
        8, "CHANGES_REQUESTED",
        comments=[{"id": 80, "body": "T2 needs a test for no matches.", "path": PLAN_PATH}],
    )  # fmt: skip
    result = await flow.pr_review(job("pr.review", 21))
    assert result["state"] == "decomposing" and result["revision_round"] == 1
    revised = [GOOD[0], GOOD[1].model_copy(update={"tests": ["no-match test", "two-tag test"]})]
    agent.plans.append(revised)
    agent.replies = [(80, "Added a no-match test to T2.")]
    [redrafted] = await run_jobs(flow, pool, "plan.draft")
    assert redrafted["valid"]
    assert "This is a revision" in agent.requests[-1].prompt
    assert mirror.checked_out == "refs/heads/sf/plan/3-draft-1"
    [pushed] = await run_jobs(flow, pool, "plan.pr")
    assert pushed == {"state": "plan_approval", "pr": 21, "revised": True}
    assert fake.last_message.startswith("Revise plan for #3 after review (round 1)")
    assert [cid for cid, _ in fake.replies] == [80]
    assert "no-match test" in (fake.root / PLAN_PATH).read_text()

    # 5. Approve and merge: in delivery, then one issue per task.
    fake.submit(9, "APPROVED")
    assert (await flow.pr_review(job("pr.review", 21)))["approved"]
    fake.state, fake.merged = "closed", True
    merged = await flow.pr_closed(closed(21))
    assert merged == {"state": "in_delivery", "approvers": ["ameliohin"]}
    feature = await store.get(REPO, 3)
    assert feature and feature.plan_revision == 1 and feature.data["review_rounds"] == 0

    [applied] = await run_jobs(flow, pool, "plan.apply")
    assert applied["tasks"] == {"T1": 100, "T2": 101}
    t1, t2 = gh.issues[100], gh.issues[101]
    assert t1["title"] == "#3 T1: Filter by all tags in the core"
    assert gh.labels_of(100) == ["sf:state/ready", "sf:task"]
    assert gh.labels_of(101) == ["sf:state/blocked", "sf:task"]
    assert "**Depends on:** #100" in t2["body"] and "Part of #3" in t2["body"]
    assert f"blob/{MERGE_SHA}/{SPEC_PATH}#ac-1-filter-by-two-tags" in t1["body"]
    assert "<!-- sf:task feature=3 key=T2 -->" in t2["body"]
    assert gh.sub_issues == [(3, 9100), (3, 9101)]
    assert gh.blocked_by == [(101, 9100)]
    assert any("Its tasks are open as sub-issues" in c["body"] for c in gh.comments[3])
    assert "**Tasks:** 0/2 done · ready: #100 · blocked: #101" in gh.issues[3]["body"]
    assert gh.labels_of(3) == ["sf:feature", "sf:state/in_delivery"]

    # Applying again changes nothing.
    feature = await store.get(REPO, 3)
    assert feature is not None
    await flow.advance(feature)
    assert await run_jobs(flow, pool, "plan.apply") == []


async def test_apply_finds_issues_an_interrupted_run_created(pool: Pool, gh: IssueHub) -> None:
    await FeatureStore(pool).create(REPO, 3, "Feature 3", actor="ameliohin", reason="t")
    gh.issue(3)
    issues = Issues(cast(GitHubClient, gh), REPO)
    from sf.models.plan import TaskPlan
    from sf.models.spec import parse_spec

    plan = TaskPlan(feature=3, title="X", spec_version=1, spec_sha="abcdef123456", revision=1,
                    tasks=GOOD)  # fmt: skip
    links = PlanLinks(repo=REPO, spec_path=SPEC_PATH, spec_sha="a" * 40, plan_path=PLAN_PATH,
                      plan_sha="b" * 40, plan_pr=21)  # fmt: skip
    applier = PlanApplier(TaskStore(pool))
    first = await applier.apply(issues, gh.issues[3], plan, parse_spec(spec()), links)
    assert [t.issue_number for t in first] == [100, 101]

    # The DB rows are lost (crash before recording): the body markers find the issues.
    async with pool.connection() as conn:
        await conn.execute("DELETE FROM tasks")
    again = await applier.apply(issues, gh.issues[3], plan, parse_spec(spec()), links)
    assert [t.issue_number for t in again] == [100, 101] and len(gh.issues) == 3
    assert summarize(again) == "0/2 done · ready: #100 · blocked: #101"


def test_anchor_matches_github() -> None:
    assert anchor("AC-1: Filter by two tags") == "ac-1-filter-by-two-tags"
    assert anchor("T2: Accept repeated `--tag` flags") == "t2-accept-repeated---tag-flags"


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
