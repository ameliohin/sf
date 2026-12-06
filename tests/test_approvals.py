from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast

import pytest

from sf.checks.approvals import ApprovalsCheck, feature_owners
from sf.db import Pool
from sf.events.models import EventKind
from sf.github.client import GitHubClient
from sf.github.issues import Issues
from sf.github.repo import Repo
from sf.jobs.queue import JobQueue
from sf.models.common import Risk
from sf.models.policy import RoleRef
from sf.orchestrator.feature import FeatureState, FeatureStore
from sf.orchestrator.planning import PlanningFlow
from sf.orchestrator.router import route
from sf.pipelines.planning.spec_writer import SpecDraftStore, SpecWriter
from sf.policy import load_policy
from sf.policy.approvals import evaluate, gate_roles, requirements
from sf.repo.codeowners import CodeOwners
from sf.workspace import RepoMirror, Workspace
from tests.test_planning import REPO, FakeGitHub, event, job
from tests.test_spec_writer import ScriptedAgent, spec
from tests.test_spec_writer import drafting as start_drafting
from tests.test_spec_writer import repo as repo

S = FeatureState
POLICY = load_policy(None)  # the bundled default: solo mode, low-risk spec gate
OWNERS = CodeOwners.parse("* @ameliohin\n/apps/ @web-lead\n")


def review(rid: int, user: str, state: str, sha: str = "head") -> dict[str, Any]:
    return {"id": rid, "user": {"login": user}, "state": state, "commit_id": sha, "body": ""}


async def users_only(login: str, member: str) -> bool:
    return login.lower() == member.removeprefix("@").lower()


# ---- the rules -------------------------------------------------------------------------


def test_gate_requirements_follow_risk() -> None:
    low = requirements(
        POLICY, gate_roles(POLICY.gates.spec, Risk.LOW),
        feature_owners=["ameliohin"], packages=["apps/notes-cli", "packages/notes-core"],
        codeowners=OWNERS,
    )  # fmt: skip
    assert [(r.label, r.members) for r in low] == [
        ("feature_owner", ["@ameliohin"]),
        ("tech_owners (any)", ["@ameliohin", "@web-lead"]),
    ]
    high = requirements(
        POLICY, gate_roles(POLICY.gates.spec, Risk.HIGH),
        feature_owners=["ameliohin"], packages=["apps/notes-cli", "packages/notes-core"],
        codeowners=OWNERS,
    )  # fmt: skip
    # product_approvers is empty in the default policy, so it isn't required
    assert [(r.label, r.members) for r in high] == [
        ("feature_owner", ["@ameliohin"]),
        ("tech_owners (apps/notes-cli)", ["@web-lead"]),
        ("tech_owners (packages/notes-core)", ["@ameliohin"]),
    ]


async def test_solo_mode_one_approval_fills_every_role_it_can() -> None:
    reqs = requirements(
        POLICY, gate_roles(POLICY.gates.spec, Risk.LOW),
        feature_owners=["ameliohin"], packages=["packages/notes-core"], codeowners=OWNERS,
    )  # fmt: skip
    verdict = await evaluate(
        reqs, [review(1, "ameliohin", "APPROVED")],
        head_sha="head", solo_mode=True, is_member=users_only,
    )  # fmt: skip
    assert verdict.approved and verdict.title() == "Approved"

    strict = await evaluate(
        reqs, [review(1, "ameliohin", "APPROVED")],
        head_sha="head", solo_mode=False, is_member=users_only,
    )  # fmt: skip
    assert not strict.approved  # without solo mode each role needs its own person
    assert "Waiting for 1 of 2" in strict.title()


async def test_only_current_human_approvals_count() -> None:
    reqs = [
        requirements(
            POLICY, [RoleRef(role="feature_owner")], feature_owners=["ameliohin"],
            packages=[], codeowners=OWNERS,
        )[0]
    ]  # fmt: skip
    stale = await evaluate(
        reqs, [review(1, "ameliohin", "APPROVED", sha="old")],
        head_sha="head", solo_mode=True, is_member=users_only,
    )  # fmt: skip
    assert not stale.approved and "⏳ @ameliohin" in stale.summary()

    changed_mind = await evaluate(
        reqs,
        [review(1, "ameliohin", "APPROVED"), review(2, "ameliohin", "CHANGES_REQUESTED")],
        head_sha="head", solo_mode=True, is_member=users_only,
    )  # fmt: skip
    assert not changed_mind.approved and changed_mind.changes_requested == ["ameliohin"]

    commented_after = await evaluate(
        reqs, [review(1, "ameliohin", "APPROVED"), review(2, "ameliohin", "COMMENTED")],
        head_sha="head", solo_mode=True, is_member=users_only,
    )  # fmt: skip
    assert commented_after.approved  # a comment isn't a decision

    excluded = await evaluate(
        reqs, [review(1, "ameliohin", "APPROVED")],
        head_sha="head", solo_mode=True, is_member=users_only, excluded=["ameliohin"],
    )  # fmt: skip
    assert not excluded.approved


def test_feature_owner_falls_back_from_a_bot_author() -> None:
    from datetime import UTC, datetime

    from sf.orchestrator.feature import Feature

    now = datetime.now(UTC)
    f = Feature(repo=REPO, number=3, title="t", state=S.SPEC_APPROVAL, started_by="ameliohin",
                created_at=now, updated_at=now)  # fmt: skip
    assert feature_owners({"user": {"login": "sf[bot]"}, "assignees": []}, f) == ["ameliohin"]
    assert feature_owners({"user": {"login": "bob"}, "assignees": []}, f) == ["bob"]
    assert feature_owners({"user": {"login": "bob"}, "assignees": [{"login": "eve"}]}, f) == ["eve"]


def test_review_and_close_events_route() -> None:
    [r] = route(event(EventKind.REVIEW_SUBMITTED, review_id=5, state="approved"))
    assert r.kind == "pr.review" and r.payload == {"repo": REPO, "number": 7}
    [c] = route(event(EventKind.PR_MERGED, is_pr=True))
    assert c.kind == "pr.closed" and c.payload["merged"] is True
    [c] = route(event(EventKind.PR_CLOSED, is_pr=True))
    assert c.payload["merged"] is False


# ---- the review cycle through the flow -------------------------------------------------


@pytest.fixture
def gh() -> FakeGitHub:
    return FakeGitHub()


class Mirror:
    """A checkout of the repo fixture; `show` reads the same files at any ref."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.path = root

    async def sync(self) -> None:
        pass

    async def show(self, ref: str, path: str) -> str | None:
        if ref == "refs/heads/main" and path.startswith("specs/"):
            return None  # the spec isn't on main yet
        f = self.root / path
        return f.read_text() if f.is_file() else None

    @contextlib.asynccontextmanager
    async def checkout(self, ref: str = "main", *, fetch: bool = True) -> AsyncIterator[Workspace]:
        self.checked_out = ref
        yield Workspace(path=self.root, sha="abc123def4567890", mirror=self.root)


class FakeRepo:
    """The spec PR on GitHub: branch files, reviews, comments and check runs."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.head = "c1"
        self.reviews_: list[dict[str, Any]] = []
        self.review_comments_: dict[int, list[dict[str, Any]]] = {}
        self.replies: list[tuple[int, str]] = []
        self.requested: list[str] = []
        self.checks: dict[str, dict[str, Any]] = {}
        self.state, self.merged = "open", False
        self.gh = None
        self.auto_merge_enabled = 0
        self.disabled_by: str | None = None
        self.enable_error: str | None = None
        self.merged_via_api: list[str] = []

    def pr(self) -> dict[str, Any]:
        return {
            "number": 20, "node_id": "PR_20", "html_url": "u", "state": self.state,
            "head": {"sha": self.head, "ref": "sf/spec/3-draft-1"}, "base": {"ref": "main"},
            "user": {"login": "orgmeliohin-software-factory[bot]"},
            "merge_commit_sha": "m1" if self.merged else None, "merged_at": "2026-12-06T12:00:00Z",
        }  # fmt: skip

    async def create_branch(self, branch: str, sha: str) -> str:
        return sha

    async def put_file(self, path: str, *, branch: str, text: str, message: str) -> str:
        (self.root / path).parent.mkdir(parents=True, exist_ok=True)
        (self.root / path).write_text(text)
        self.head = f"c{int(self.head[1:]) + 1}"
        self.last_message = message
        return self.head

    async def open_pull(self, **kw: Any) -> dict[str, Any]:
        return self.pr()

    async def enable_auto_merge(self, node_id: str, method: str = "SQUASH") -> str | None:
        self.auto_merge_enabled += 1
        return self.enable_error

    async def merge(self, number: int, sha: str, method: str = "squash") -> str | None:
        self.merged_via_api.append(sha)
        return None

    async def auto_merge_disabled_by(self, number: int) -> str | None:
        return self.disabled_by

    async def pull(self, number: int) -> dict[str, Any]:
        return self.pr()

    async def reviews(self, number: int) -> list[dict[str, Any]]:
        return self.reviews_

    async def review_comments(self, number: int, review_id: int) -> list[dict[str, Any]]:
        return self.review_comments_.get(review_id, [])

    async def pull_comments(self, number: int) -> list[dict[str, Any]]:
        return [{"body": b} for _, b in self.replies]

    async def reply_to_review_comment(self, number: int, comment_id: int, body: str) -> None:
        self.replies.append((comment_id, body))

    async def request_reviewers(self, number: int, users: list[str]) -> None:
        self.requested += users

    async def report_check_run(self, *, name: str, sha: str, conclusion: str | None,
                               title: str, summary: str) -> dict[str, Any]:  # fmt: skip
        self.checks[sha] = {"conclusion": conclusion, "title": title, "summary": summary}
        return {"id": 1}

    def submit(self, rid: int, state: str, body: str = "", comments: Any = ()) -> None:
        self.reviews_.append(
            {"id": rid, "user": {"login": "ameliohin"}, "state": state,
             "commit_id": self.head, "body": body}
        )  # fmt: skip
        self.review_comments_[rid] = list(comments)


async def run_jobs(flow: PlanningFlow, pool: Pool, kind: str) -> list[dict[str, Any]]:
    """Run (in order) every queued job of `kind`, as the worker would."""
    queue, results = JobQueue(pool), []
    handlers = {
        "spec.draft": flow.draft_spec, "spec.pr": flow.open_spec_pr,
        "pr.review": flow.spec_pr_review, "pr.closed": flow.spec_pr_closed,
    }  # fmt: skip
    while claimed := await queue.claim("w", kinds=[kind]):
        results.append(await handlers[kind](claimed))
        await queue.complete(claimed, "w", results[-1])
    return results


@pytest.fixture
async def at_approval(
    pool: Pool, gh: FakeGitHub, repo: Path
) -> tuple[PlanningFlow, FakeRepo, ScriptedAgent]:
    agent = ScriptedAgent(spec())
    fake = FakeRepo(repo)
    mirror = Mirror(repo)
    mirrors = cast(dict[str, RepoMirror], {REPO: mirror})
    drafts = SpecDraftStore(pool)
    flow = PlanningFlow(
        FeatureStore(pool), JobQueue(pool), lambda r: Issues(cast(GitHubClient, gh), r),
        writer=SpecWriter(agent, mirrors, drafts), drafts=drafts,
        repos=lambda r: cast(Repo, fake),
        approvals=ApprovalsCheck(lambda r: cast(Repo, fake), mirrors),
    )  # fmt: skip
    await start_drafting(flow, gh)
    await run_jobs(flow, pool, "spec.draft")
    await run_jobs(flow, pool, "spec.pr")
    return flow, fake, agent


async def test_approval_of_the_head_commit_passes_the_check(
    at_approval: tuple[PlanningFlow, FakeRepo, ScriptedAgent], pool: Pool
) -> None:
    flow, fake, _ = at_approval
    [first] = await run_jobs(flow, pool, "pr.review")  # queued on entering spec_approval
    assert first["approved"] is False and first["waiting"] == ["feature_owner", "tech_owners (any)"]
    assert fake.checks[fake.head]["conclusion"] is None  # pending, not failed
    assert "Waiting for 2 of 2" in fake.checks[fake.head]["title"]

    fake.submit(1, "APPROVED")
    flow_job = job("pr.review", 20)
    result = await flow.spec_pr_review(flow_job)
    assert result["approved"] and result["state"] == "spec_approval"
    assert fake.checks[fake.head]["conclusion"] == "success"


async def test_changes_requested_revise_the_spec_on_the_same_pr(
    at_approval: tuple[PlanningFlow, FakeRepo, ScriptedAgent], pool: Pool, gh: FakeGitHub
) -> None:
    flow, fake, agent = at_approval
    fake.submit(
        7, "CHANGES_REQUESTED", body="Also cover `notes search`.",
        comments=[{"id": 70, "body": "AC-1 should say exit code 0.", "path": "spec.md", "line": 3}],
    )  # fmt: skip
    result = await flow.spec_pr_review(job("pr.review", 20))
    assert result["state"] == "spec_drafting" and result["revision_round"] == 1
    feature = await FeatureStore(pool).get(REPO, 3)
    assert feature and feature.data["revision"] == {
        "pr": 20, "branch": "sf/spec/3-draft-1", "reviews": [7],
    }  # fmt: skip
    assert "being revised after review" in gh.issues[3]["body"]

    revised = spec().replace("Then only notes", "Then exit code 0 and only notes")
    agent.drafts.append(revised)
    agent.replies = [(70, "AC-1 now requires exit code 0."), (999, "invented id")]
    [drafted] = await run_jobs(flow, pool, "spec.draft")
    assert drafted["valid"] and drafted["state"] == "spec_review"
    prompt = agent.requests[-1].prompt
    assert "This is a revision" in prompt and "PR #20" in prompt
    assert '<review author="ameliohin">\nAlso cover `notes search`.' in prompt
    assert '<comment id="70" author="ameliohin" path="spec.md" line="3">' in prompt
    assert "Filter by two tags" in prompt  # the current draft, from the branch

    [pushed] = await run_jobs(flow, pool, "spec.pr")
    assert pushed == {"state": "spec_approval", "pr": 20, "revised": True}
    assert fake.last_message.startswith("Revise spec for #3 after review (round 1)")
    assert [(cid, body.split("\n")[0]) for cid, body in fake.replies] == [
        (70, "AC-1 now requires exit code 0.")
    ]  # the invented id got no reply
    assert fake.requested == ["ameliohin"]
    assert any("Revised after review (round 1)" in c["body"] for c in gh.comments[20])
    feature = await FeatureStore(pool).get(REPO, 3)
    assert feature and feature.state == S.SPEC_APPROVAL and not feature.data["revision"]

    # The same review doesn't start another round; a new commit needs a new approval.
    result = await flow.spec_pr_review(job("pr.review", 20))
    assert result["state"] == "spec_approval" and not result["approved"]


async def test_merge_approves_and_close_cancels(
    at_approval: tuple[PlanningFlow, FakeRepo, ScriptedAgent], pool: Pool, gh: FakeGitHub
) -> None:
    flow, fake, _ = at_approval
    fake.submit(1, "APPROVED")
    fake.state, fake.merged = "closed", True
    payload = {"repo": REPO, "number": 20, "merged": True}
    merged = job("pr.closed", 20).model_copy(update={"payload": payload})
    result = await flow.spec_pr_closed(merged)
    assert result == {"state": "decomposing", "approvers": ["ameliohin"]}
    feature = await FeatureStore(pool).get(REPO, 3)
    assert feature and feature.spec_version == 1
    assert feature.data["spec_approved"]["approvers"] == ["ameliohin"]
    assert fake.checks[fake.head]["conclusion"] == "success"  # finished, not left pending
    assert gh.labels_of(3) == ["sf:feature", "sf:state/decomposing"]
    assert any("Spec v1 is approved and merged" in c["body"] for c in gh.comments[3])
    assert "ignored" in await flow.spec_pr_closed(merged)  # repeat: nothing more


async def test_merge_without_approval_finishes_the_check_as_neutral(
    at_approval: tuple[PlanningFlow, FakeRepo, ScriptedAgent], pool: Pool
) -> None:
    flow, fake, _ = at_approval  # sf/approvals wasn't required: merged unapproved
    fake.state, fake.merged = "closed", True
    payload = {"repo": REPO, "number": 20, "merged": True}
    result = await flow.spec_pr_closed(job("pr.closed", 20).model_copy(update={"payload": payload}))
    assert result == {"state": "decomposing", "approvers": []}
    check = fake.checks[fake.head]
    assert check["conclusion"] == "neutral"
    assert check["title"].startswith("Merged without the factory's approval (waiting for")


async def test_closing_the_spec_pr_cancels_the_feature(
    at_approval: tuple[PlanningFlow, FakeRepo, ScriptedAgent], pool: Pool, gh: FakeGitHub
) -> None:
    flow, _, _ = at_approval
    payload = {"repo": REPO, "number": 20, "merged": False}
    assert await flow.spec_pr_closed(
        job("pr.closed", 20).model_copy(update={"payload": payload})
    ) == {"state": "cancelled"}
    assert gh.labels_of(3) == ["sf:feature", "sf:state/cancelled"]


async def test_review_rounds_are_limited(
    at_approval: tuple[PlanningFlow, FakeRepo, ScriptedAgent], pool: Pool
) -> None:
    flow, fake, _ = at_approval
    store = FeatureStore(pool)
    feature = await store.get(REPO, 3)
    assert feature
    # Pretend three rounds already happened.
    async with pool.connection() as conn:
        await conn.execute(
            "UPDATE features SET data = data || '{\"review_rounds\": 3}' WHERE number = 3"
        )
    fake.submit(9, "CHANGES_REQUESTED", body="Still not right.")
    result = await flow.spec_pr_review(job("pr.review", 20))
    assert result["state"] == "blocked_human"


async def test_reconciler_queues_each_active_feature_once_per_window(pool: Pool) -> None:
    from sf.orchestrator.reconciler import reconcile_once, tick

    store, queue = FeatureStore(pool), JobQueue(pool)
    for n in (1, 2):
        await store.create(REPO, n, f"F{n}", actor="ameliohin", reason="t")
    done = await store.create(REPO, 3, "F3", actor="ameliohin", reason="t")
    assert done
    await store.transition(done, S.CANCELLED, reason="t")

    assert await reconcile_once(store, queue, REPO, window="w1") == 2
    assert await reconcile_once(store, queue, REPO, window="w1") == 0  # same window
    assert await reconcile_once(store, queue, REPO, window="w2") == 2
    assert tick(1200.0, every_s=600) == "2"


async def test_auto_merge_turned_off_by_github_is_turned_back_on(
    at_approval: tuple[PlanningFlow, FakeRepo, ScriptedAgent],
) -> None:
    flow, fake, _ = at_approval  # auto-merge was enabled when the PR opened
    enabled = fake.auto_merge_enabled
    await flow.pr_review(job("pr.review", 20))
    assert fake.auto_merge_enabled == enabled  # nobody turned it off: nothing to do

    fake.disabled_by = "ameliohin"  # a person turned it off: leave it off
    await flow.pr_review(job("pr.review", 20))
    assert fake.auto_merge_enabled == enabled

    fake.disabled_by = "orgmeliohin-software-factory[bot]"  # GitHub did, on close/reopen
    await flow.pr_review(job("pr.review", 20))
    assert fake.auto_merge_enabled == enabled + 1
    assert fake.merged_via_api == []


async def test_a_pr_already_mergeable_is_merged_through_the_api_once_approved(
    at_approval: tuple[PlanningFlow, FakeRepo, ScriptedAgent], pool: Pool
) -> None:
    flow, fake, _ = at_approval
    fake.disabled_by = "orgmeliohin-software-factory[bot]"
    fake.enable_error = "Pull request Pull request is in clean status"
    await flow.pr_review(job("pr.review", 20))
    assert fake.merged_via_api == []  # sf/approvals hasn't passed: wait

    fake.submit(1, "APPROVED")
    await flow.pr_review(job("pr.review", 20))
    assert fake.merged_via_api == [fake.head]  # pinned to the approved head


# ---- the code gate ---------------------------------------------------------------------


def test_human_review_reasons_for_a_task_pr() -> None:
    from sf.models.policy import CodeGate
    from sf.policy.approvals import code_review_reasons

    gate = CodeGate(human_required_if=[{"touches_paths": ["**/migrations/**"]},
                                       {"diff_lines_gt": 400}])  # fmt: skip

    def f(name: str, lines: int = 10, **kw: Any) -> dict[str, Any]:
        return {"filename": name, "additions": lines, "deletions": 0, **kw}

    assert code_review_reasons(gate, [f("apps/cli/main.py")]) == []
    assert code_review_reasons(gate, [f("db/migrations/1.sql"), f("a.py", 395)]) == [
        "touches `db/migrations/1.sql`", "changes 405 lines (more than 400)",
    ]  # fmt: skip
    # Workflows and .factory always need a human, even renamed away; config can't drop it.
    [fixed] = code_review_reasons(
        CodeGate(), [f("ci.yml", previous_filename=".github/workflows/ci.yml")]
    )
    assert "`.github/workflows/ci.yml`, which always needs a human" in fixed


def test_review_check_events_route_to_pr_review() -> None:
    [r] = route(event(EventKind.CHECKS_COMPLETED, is_pr=True, head_sha="h", state="failure"))
    assert r.kind == "pr.review" and r.payload == {"repo": REPO, "number": 7}
    [d] = route(event(EventKind.DEPLOYMENT_FINISHED, deployment=4, state="success"))
    assert d.kind == "task.deployments" and d.payload == {"repo": REPO}


async def test_code_gate_needs_the_agent_and_humans_only_when_the_policy_says(
    repo: Path,
) -> None:
    from datetime import UTC, datetime

    from sf.orchestrator.feature import Feature

    fake = FakeRepo(repo)
    mirrors = cast(dict[str, RepoMirror], {REPO: Mirror(repo)})
    check = ApprovalsCheck(lambda r: cast(Repo, fake), mirrors)
    now = datetime.now(UTC)
    feature = Feature(repo=REPO, number=3, title="t", state=S.IN_DELIVERY,
                      started_by="ameliohin", created_at=now, updated_at=now)  # fmt: skip
    issue = {"user": {"login": "ameliohin"}, "assignees": []}
    pr = fake.pr()
    small = [{"filename": "packages/notes-core/src/core.py", "additions": 3, "deletions": 1}]

    async def gate(agent: Any, files: list[dict[str, Any]] = small) -> Any:
        found = await check.code_gate(REPO, pr, feature, issue, packages=["packages/notes-core"],
                                      files=files, agent=agent)  # fmt: skip
        return found.verdict

    assert (await gate("approved")).approved  # a small change: the agent's pass is enough
    waiting = await gate("pending")
    assert not waiting.approved and waiting.summary().startswith("Waiting for: code_reviewer ⏳")

    workflow = [{"filename": ".github/workflows/ci.yml", "additions": 1, "deletions": 0}]
    risky = await gate("approved", workflow)
    assert not risky.approved and [r.role for r in risky.requirements] == [
        "code_reviewer", "tech_owners",
    ]  # fmt: skip
    assert "A human must review: the change changes `.github/workflows/ci.yml`" in risky.summary()

    # The agent's rounds ran out: a human approval of the head stands in for it.
    stalled = await gate("exhausted")
    assert [r.role for r in stalled.requirements] == ["tech_owners"] and not stalled.approved
    fake.submit(5, "APPROVED")
    assert (await gate("exhausted")).approved
