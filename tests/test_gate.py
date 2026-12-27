"""The gate (ARCHITECTURE.md §6): its rules, the account directory, and the spec review
cycle in the factory, from a draft to the commit SF merges at once."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast

import pytest

from sf.accounts import TeamStore, UserStore
from sf.db import Pool
from sf.events.models import EventKind
from sf.gate.evaluator import (
    AGENT,
    Approval,
    code_review_reasons,
    evaluate,
    gate_roles,
    requirements,
)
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
from sf.models.common import Risk
from sf.models.policy import CodeGate, RoleRef
from sf.orchestrator.feature import FeatureState, FeatureStore
from sf.orchestrator.notes import NoteStore
from sf.orchestrator.planning import PlanningFlow
from sf.orchestrator.router import route
from sf.pipelines.planning.spec_writer import SpecDraftStore, SpecWriter
from sf.policy import POLICY_PATH, load_policy
from sf.workspace import RepoMirror, Workspace
from tests.test_planning import REPO, event
from tests.test_spec_writer import ScriptedAgent, spec
from tests.test_spec_writer import drafting as start_drafting
from tests.test_spec_writer import repo as repo

S = FeatureState
POLICY_TEXT = """
roles:
  feature_owner: feature_owner_field
  product_approvers: []
  tech_owners: owners_of_affected_packages
  factory_admins: ["alexander"]
owners:
  "*": ["alexander"]
  "apps/**": ["team:web"]
solo_mode: true
gates:
  spec: {require: [feature_owner, product_approvers, tech_owners],
         low_risk_require: [feature_owner, "tech_owners:any"]}
  plan: {require: [tech_owners], low_risk_require: ["tech_owners:any"]}
  code:
    human_required_if: [{touches_paths: ["**/migrations/**"]}, {diff_lines_gt: 400}]
    require: [tech_owners]
limits: {max_review_rounds: 2}
"""
POLICY = load_policy(POLICY_TEXT)


class Members:
    """A directory from a fixed table."""

    def __init__(self, table: dict[str, set[str]]) -> None:
        self.table = table

    async def members(self, member: str) -> set[str]:
        return self.table.get(member, set())


PEOPLE = Members({"alexander": {"alexander"}, "team:web": {"dana", "alexander"},
                  "dana": {"dana"}})  # fmt: skip


def said(user: str, verdict: str = "approve", subject: str = "s1") -> Approval:
    return Approval(username=user, verdict=verdict, subject=subject)  # type: ignore[arg-type]


# ---- the rules -------------------------------------------------------------------------


def test_requirements_follow_risk_and_owners() -> None:
    packages = ["apps/notes-cli", "packages/notes-core"]
    low = requirements(POLICY, gate_roles(POLICY.gates.spec, Risk.LOW),
                       feature_owner="alexander", packages=packages)  # fmt: skip
    assert [(r.label, r.members) for r in low] == [
        ("feature_owner", ["alexander"]),
        ("tech_owners (any)", ["alexander", "team:web"]),
    ]
    high = requirements(POLICY, gate_roles(POLICY.gates.spec, Risk.HIGH),
                        feature_owner=None, packages=packages)  # fmt: skip
    # No owner: the admins decide. product_approvers is empty, so it isn't required.
    assert [(r.label, r.members) for r in high] == [
        ("feature_owner", ["alexander"]),
        ("tech_owners (apps/notes-cli)", ["team:web"]),
        ("tech_owners (packages/notes-core)", ["alexander"]),
    ]
    # A policy without `owners` falls back to CODEOWNERS.
    owners = '  "*": ["alexander"]\n  "apps/**": ["team:web"]\n'
    legacy = load_policy(POLICY_TEXT.replace("owners:\n" + owners, "owners: {}\n"))
    assert legacy.owners == {}
    [any_owner] = requirements(legacy, [RoleRef(role="tech_owners")], feature_owner=None,
                               packages=["apps/x"], codeowners=lambda p: ["@octo"])  # fmt: skip
    assert any_owner.members == ["@octo"]


async def test_solo_mode_and_matching() -> None:
    reqs = requirements(POLICY, gate_roles(POLICY.gates.spec, Risk.HIGH),
                        feature_owner="alexander", packages=["apps/a", "packages/b"])  # fmt: skip
    solo = await evaluate(reqs, [said("alexander")], subject="s1", solo_mode=True,
                          directory=PEOPLE)  # fmt: skip
    assert solo.approved and solo.title() == "Approved"

    strict = await evaluate(reqs, [said("alexander")], subject="s1", solo_mode=False,
                            directory=PEOPLE)  # fmt: skip
    assert not strict.approved and strict.title() == "Waiting for 2 of 3 approvals"
    # Dana fills the web package, which lets Alexander fill the other two.
    both = await evaluate(reqs, [said("alexander"), said("dana")], subject="s1",
                          solo_mode=False, directory=PEOPLE)  # fmt: skip
    assert not both.approved  # three roles, two people: one is still open
    one_role = [r for r in reqs if r.role == "tech_owners"]
    assert (await evaluate(one_role, [said("alexander"), said("dana")], subject="s1",
                           solo_mode=False, directory=PEOPLE)).approved  # fmt: skip


async def test_only_the_current_subject_counts() -> None:
    reqs = requirements(POLICY, [RoleRef(role="feature_owner")], feature_owner="alexander",
                        packages=[])  # fmt: skip

    async def verdict(*approvals: Approval, **kw: Any) -> Any:
        return await evaluate(reqs, approvals, subject="s2", solo_mode=True, directory=PEOPLE,
                              **kw)  # fmt: skip

    stale = await verdict(said("alexander", subject="s1"))
    assert not stale.approved and "⏳ alexander" in stale.summary()
    changed_mind = await verdict(said("alexander", subject="s2"),
                                 said("alexander", "request_changes", "s2"))  # fmt: skip
    assert not changed_mind.approved and changed_mind.changes_requested == ["alexander"]
    withdrawn = await verdict(said("alexander", subject="s2"), said("alexander", "withdraw", "s2"))
    assert not withdrawn.approved and not withdrawn.changes_requested
    assert not (await verdict(said("alexander", subject="s2"), excluded=["alexander"])).approved
    blocked = await verdict(said("alexander", subject="s2"), problems=["spec.parse: broken"])
    assert not blocked.approved and blocked.title().startswith("Blocked")
    # A stranger's change request is noted but doesn't hold anyone's role: it still blocks.
    assert not (await verdict(said("alexander", subject="s2"),
                              said("mallory", "request_changes", "s2"))).approved  # fmt: skip


async def test_solo_self_approval_only_when_nobody_else_can() -> None:
    reqs = requirements(POLICY, [RoleRef(role="tech_owners")], feature_owner=None,
                        packages=["apps/a", "packages/b"])  # fmt: skip

    async def verdict(*approvals: Approval, last_resort: list[str]) -> Any:
        return await evaluate(reqs, approvals, subject="s1", solo_mode=True, directory=PEOPLE,
                              excluded=["alexander"], last_resort=last_resort)  # fmt: skip

    # Without the rule the author never counts, and packages/b has nobody to ask.
    strict = await verdict(said("alexander"), last_resort=[])
    assert not strict.approved and "(nobody: fix the policy)" in strict.summary()
    # With it, the author fills packages/b (they're its only owner), and that's noted...
    solo = await verdict(said("alexander"), last_resort=["alexander"])
    b = next(r for r in solo.requirements if r.scope == "packages/b")
    assert b.people == ["alexander"] and b.approved_by == "alexander"
    assert any("may approve their own change for tech_owners (packages/b)" in n
               for n in solo.notes)  # fmt: skip
    # ...but not apps/a, where Dana holds the role too: it still waits for her.
    a = next(r for r in solo.requirements if r.scope == "apps/a")
    assert a.people == ["dana"] and a.approved_by is None and not solo.approved
    both = await verdict(said("alexander"), said("dana"), last_resort=["alexander"])
    assert both.approved


def test_human_review_reasons() -> None:
    gate = CodeGate(human_required_if=[{"touches_paths": ["**/migrations/**"]},
                                       {"diff_lines_gt": 400}])  # fmt: skip

    def f(name: str, lines: int = 10, **kw: Any) -> dict[str, Any]:
        return {"filename": name, "additions": lines, "deletions": 0, **kw}

    assert code_review_reasons(gate, [f("apps/cli/main.py")]) == []
    assert code_review_reasons(gate, [f("db/migrations/1.sql"), f("a.py", 395)]) == [
        "touches `db/migrations/1.sql`", "changes 405 lines (more than 400)",
    ]  # fmt: skip
    [fixed] = code_review_reasons(
        CodeGate(), [f("ci.yml", previous_filename=".github/workflows/ci.yml")]
    )
    assert "`.github/workflows/ci.yml`, which always needs a human" in fixed


def test_code_events_route() -> None:
    [c] = route(event(EventKind.PR_MERGED, is_pr=True))
    assert c.kind == "pr.closed" and c.payload["merged"] is True
    [r] = route(event(EventKind.CHECKS_COMPLETED, is_pr=True, head_sha="h", state="failure"))
    assert r.kind == "pr.review" and r.payload == {"repo": REPO, "number": 7}
    [d] = route(event(EventKind.DEPLOYMENT_FINISHED, deployment=4, state="success"))
    assert d.kind == "task.deployments" and d.payload == {"repo": REPO}


# ---- the stores --------------------------------------------------------------------------


async def test_account_directory(pool: Pool) -> None:
    users, teams = UserStore(pool), TeamStore(pool)
    await users.create("alexander", "correct horse battery")
    await users.create("dana", "correct horse battery")
    await users.set_github("dana", "Dana-GH")
    await teams.create("web")
    await teams.add("web", "dana")
    await teams.add("web", "alexander")
    directory = AccountDirectory(users, teams)
    assert await directory.members("alexander") == {"alexander"}
    assert await directory.members("team:web") == {"alexander", "dana"}
    assert await directory.members("@dana-gh") == {"dana"}
    assert await directory.members("nobody") == set()
    await users.set_disabled("dana", True)
    fresh = AccountDirectory(users, teams)
    assert await fresh.members("team:web") == {"alexander"}
    assert await fresh.members("@Dana-GH") == set()


async def test_approvals_and_threads_are_kept_per_item(pool: Pool) -> None:
    approvals, threads = ApprovalStore(pool), ThreadStore(pool)
    spec_item = Item(repo=REPO, gate="spec", feature=3)
    task_item = Item(repo=REPO, gate="code", feature=3, task_key="T1")
    await approvals.record(spec_item, subject="sha256:a", username="alexander", verdict="approve")
    await approvals.record(task_item, subject="c1", username=AGENT, verdict="approve")
    [a] = await approvals.for_item(spec_item)
    assert a.username == "alexander" and a.subject == "sha256:a"
    root = await threads.comment(spec_item, "AC-1 is vague", subject="sha256:a",
                                 author="alexander", anchor="AC-1")  # fmt: skip
    await threads.comment(spec_item, "Clarified", subject="sha256:b", author=None,
                          parent=root.id)  # fmt: skip
    [t] = await threads.open_threads(spec_item)
    assert t.root.anchor == "AC-1" and [r.body for r in t.replies] == ["Clarified"]
    await threads.set_resolved(spec_item, root.id, by="alexander")
    assert await threads.open_threads(spec_item) == []
    assert await threads.threads(task_item) == []
    assert content_hash("x") == content_hash("x") != content_hash("y")


# ---- the spec review cycle through the flow ------------------------------------------


class Mirror:
    """A checkout of the repo fixture; `show` reads the same files at any ref."""

    def __init__(self, root: Path) -> None:
        self.root = root

    async def show(self, ref: str, path: str) -> str | None:
        if ref == "refs/heads/main" and path.startswith("specs/"):
            return None  # the spec isn't on main yet
        f = self.root / path
        return f.read_text() if f.is_file() else None

    @contextlib.asynccontextmanager
    async def checkout(self, ref: str = "main", *, fetch: bool = True) -> AsyncIterator[Workspace]:
        yield Workspace(path=self.root, sha="abc123def4567890", mirror=self.root)


class FakeRepo:
    """GitHub, reduced to code: branches, one commit PR, checks and the pinned merge."""

    def __init__(self) -> None:
        self.main: dict[str, str] = {POLICY_PATH: POLICY_TEXT}
        self.branch: dict[str, str] = {}
        self.head, self.state, self.merged_at = "c0", "open", None
        self.checks: dict[str, dict[str, Any]] = {}
        self.merges: list[str] = []
        self.merge_error: str | None = None
        self.opened, self.number = 0, 19

    @staticmethod
    def merge_sha(n: int) -> str:
        return "m1" + "0" * 38 if n == 1 else f"m{n}".ljust(40, "0")

    def pr(self) -> dict[str, Any]:
        return {"number": self.number, "html_url": "u", "state": self.state,
                "head": {"sha": self.head, "ref": self.branch_name}, "base": {"ref": "main"},
                "merge_commit_sha": self.merge_sha(len(self.merges)) if self.merges else None,
                "merged_at": self.merged_at}  # fmt: skip

    async def branch_sha(self, branch: str) -> str | None:
        return "main0"

    branch_name = ""

    async def create_branch(self, branch: str, sha: str) -> str:
        if branch != self.branch_name:  # a new commit PR
            self.branch_name, self.opened, self.state = branch, 0, "open"
        return sha

    async def put_file(self, path: str, *, branch: str, text: str, message: str) -> str:
        self.branch[path] = text
        self.head = f"c{int(self.head[1:]) + 1}"
        self.last_message = message
        return self.head

    async def find_pull(self, head: str, *, state: str = "open") -> dict[str, Any] | None:
        return self.pr() if self.opened else None

    async def open_pull(self, **kw: Any) -> dict[str, Any]:
        self.opened += 1
        self.number += 1
        self.pr_body = kw["body"]
        return self.pr()

    async def pull(self, number: int) -> dict[str, Any]:
        return self.pr()

    async def file(self, path: str, ref: str) -> tuple[str, str] | None:
        files = self.main if ref == "main" else self.branch
        return (files[path], "blob") if path in files else None

    async def report_check_run(self, *, name: str, sha: str, conclusion: str | None,
                               title: str, summary: str) -> dict[str, Any]:  # fmt: skip
        self.checks[sha] = {"name": name, "conclusion": conclusion, "title": title,
                           "summary": summary}  # fmt: skip
        return {"id": 1}

    async def merge_at(self, number: int, sha: str, method: str = "squash") -> tuple[Any, Any]:
        if self.merge_error:
            return None, self.merge_error
        assert sha == self.head, "the merge must be pinned to the head"
        self.merges.append(sha)
        self.state, self.merged_at = "closed", "2026-12-23T12:00:00Z"
        return self.merge_sha(len(self.merges)), None


class Cycle:
    def __init__(self, pool: Pool, flow: PlanningFlow, fake: FakeRepo, agent: ScriptedAgent):
        self.pool, self.flow, self.fake, self.agent = pool, flow, fake, agent
        self.item = Item(repo=REPO, gate="spec", feature=3)
        self.first_check: list[dict[str, Any]] = []

    async def run(self, kind: str) -> list[dict[str, Any]]:
        """Run (in order) every queued job of `kind`, as the worker would."""
        queue, results = JobQueue(self.pool), []
        handlers = {"spec.draft": self.flow.draft_spec, "gate.check": self.flow.gate_check,
                    "spec.edit": self.flow.edit, "pr.review": self.flow.pr_review}  # fmt: skip
        while claimed := await queue.claim("w", kinds=[kind]):
            results.append(await handlers[kind](claimed))
            await queue.complete(claimed, "w", results[-1])
        return results

    async def subject(self) -> str:
        draft = await SpecDraftStore(self.pool).latest(REPO, 3)
        assert draft is not None
        return content_hash(draft.markdown)

    async def decide(self, verdict: str, body: str = "", user: str = "alexander") -> None:
        """What the spec screen does: record the decision, then ask the gate."""
        await ApprovalStore(self.pool).record(
            self.item, subject=await self.subject(), username=user, verdict=verdict,  # type: ignore[arg-type]
            body=body,
        )  # fmt: skip
        await JobQueue(self.pool).enqueue("gate.check", {"repo": REPO, "number": 3}, key=None)

    async def feature(self) -> Any:
        return await FeatureStore(self.pool).get(REPO, 3)


@pytest.fixture
async def cycle(pool: Pool, repo: Path) -> Cycle:
    await UserStore(pool).create("alexander", "correct horse battery")
    await UserStore(pool).create("dana", "correct horse battery")
    agent = ScriptedAgent(spec())
    fake = FakeRepo()
    mirrors = cast(dict[str, RepoMirror], {REPO: Mirror(repo)})
    drafts = SpecDraftStore(pool)
    gatekeeper = Gatekeeper(
        lambda r: cast(Repo, fake), ApprovalStore(pool), MergeLog(pool),
        directory=lambda: AccountDirectory(UserStore(pool), TeamStore(pool)),
    )  # fmt: skip
    flow = PlanningFlow(
        FeatureStore(pool), JobQueue(pool), NoteStore(pool), ui_url="https://sf.example",
        writer=SpecWriter(agent, mirrors, drafts), drafts=drafts,
        repos=lambda r: cast(Repo, fake), gatekeeper=gatekeeper, threads=ThreadStore(pool),
    )  # fmt: skip
    await start_drafting(flow, pool)
    c = Cycle(pool, flow, fake, agent)
    await c.run("spec.draft")
    c.first_check = await c.run("gate.check")  # the one the new revision queued
    return c


async def test_a_draft_waits_for_approval_in_the_factory(cycle: Cycle) -> None:
    feature = await cycle.feature()
    assert feature.state == S.SPEC_APPROVAL
    notes = await NoteStore(cycle.pool).for_feature(REPO, 3)
    [ask] = [n for n in notes if n.kind == "question"]
    assert "https://sf.example/features/3/spec" in ask.body and "spec v1" in ask.body
    [waiting] = cycle.first_check
    assert waiting["approved"] is False and waiting["waiting"] == [
        "feature_owner", "tech_owners (any)",
    ]  # fmt: skip
    feature = await cycle.feature()
    assert feature.data["gate"]["title"] == "Waiting for 2 of 2 approvals"
    assert cycle.fake.opened == 0  # nothing reaches GitHub before approval


async def test_approval_commits_the_spec_through_a_pr_sf_merges(cycle: Cycle) -> None:
    await cycle.decide("approve")
    [result] = await cycle.run("gate.check")
    assert result["state"] == "decomposing" and result["merged"] == FakeRepo.merge_sha(1)
    fake = cycle.fake
    assert fake.branch_name == "sf/spec-3" and fake.merges == ["c1"]
    [path] = fake.branch
    assert path.startswith("specs/3-") and content_hash(fake.branch[path]) == await cycle.subject()
    assert "Approved in the factory by alexander." in fake.last_message
    assert "https://sf.example/features/3/spec" in fake.pr_body
    assert (
        fake.checks["c1"].items()
        >= {"name": "sf/gate", "conclusion": "success", "title": "Approved"}.items()
    )
    feature = await cycle.feature()
    assert feature.data["spec_approved"]["merge_sha"] == FakeRepo.merge_sha(1)
    assert feature.data["spec_approved"]["approvers"] == ["alexander"]
    assert feature.spec_version == 1
    assert feature.data["committing"] is None  # the step line's record, cleared once merged
    [logged] = await MergeLog(cycle.pool).recent(REPO)
    assert logged.kind == "spec" and logged.head_sha == "c1" and logged.approvers == ["alexander"]


async def test_a_merge_waiting_on_ci_is_retried(cycle: Cycle) -> None:
    cycle.fake.merge_error = "Required status check 'ci' is expected."
    await cycle.decide("approve")
    [waiting] = await cycle.run("gate.check")
    assert waiting["waiting"].startswith("Required status check")
    feature = await cycle.feature()
    assert feature.state == S.SPEC_APPROVAL
    committing = feature.data["committing"]  # for the step line (7.1)
    assert committing["doc"] == "spec" and committing["step"] == "waiting"
    assert committing["pr"] == cycle.fake.number and committing["reason"].startswith("Required")
    assert cycle.fake.checks["c1"]["conclusion"] == "success"  # ready, from the gate's side
    cycle.fake.merge_error = None
    queue = JobQueue(cycle.pool)
    await queue.enqueue("pr.review", {"repo": REPO, "number": cycle.fake.number}, key=None)
    [merged] = await cycle.run("pr.review")
    assert merged["state"] == "decomposing" and cycle.fake.opened == 1


async def test_a_changed_branch_is_restored_not_merged(cycle: Cycle) -> None:
    cycle.fake.merge_error = "checks pending"
    await cycle.decide("approve")
    await cycle.run("gate.check")
    [path] = cycle.fake.branch
    cycle.fake.branch[path] += "\nsneaky edit\n"
    cycle.fake.merge_error = None
    await JobQueue(cycle.pool).enqueue("gate.check", {"repo": REPO, "number": 3}, key=None)
    [restored] = await cycle.run("gate.check")
    assert restored["waiting"] == "the branch changed: restored" and cycle.fake.merges == []
    assert content_hash(cycle.fake.branch[path]) == await cycle.subject()


async def test_changes_requested_revise_with_the_open_threads(cycle: Cycle) -> None:
    threads = ThreadStore(cycle.pool)
    first = await cycle.subject()
    root = await threads.comment(cycle.item, "Say what happens with zero tags.",
                                 subject=first, author="alexander", anchor="AC-1")  # fmt: skip
    cycle.agent.drafts.append(spec().replace("One tag is not enough.", "Zero tags: all notes."))
    cycle.agent.replies = [(root.id, "Added: zero tags list every note.")]
    await cycle.decide("request_changes", "Cover the empty case.")
    [sent_back] = await cycle.run("gate.check")
    assert sent_back["state"] == "spec_drafting" and sent_back["revision_round"] == 1

    await cycle.run("spec.draft")
    revision = cycle.agent.requests[-1].prompt
    assert "Cover the empty case." in revision and "Say what happens with zero tags." in revision
    assert "One tag is not enough." in revision  # the revision under review, from the DB
    feature = await cycle.feature()
    assert feature.state == S.SPEC_APPROVAL and feature.data.get("revision") is None
    second = await cycle.subject()
    assert second != first
    [t] = await threads.open_threads(cycle.item)
    assert [r.body for r in t.replies] == ["Added: zero tags list every note."]
    # The change request was on the old revision: the new one waits for a fresh decision.
    [waiting] = await cycle.run("gate.check")
    assert waiting["approved"] is False and "revision_round" not in waiting


async def test_review_rounds_are_limited(cycle: Cycle) -> None:
    for _ in range(2):
        cycle.agent.drafts.append(spec())
        await cycle.decide("request_changes", "Again.")
        await cycle.run("gate.check")
        await cycle.run("spec.draft")
    await cycle.decide("request_changes", "Again.")
    await cycle.run("gate.check")
    feature = await cycle.feature()
    assert feature.state == S.BLOCKED_HUMAN and feature.blocked_from == S.SPEC_APPROVAL
    notes = await NoteStore(cycle.pool).for_feature(REPO, 3)
    assert "2 review rounds, the policy's limit" in notes[-1].body


async def test_a_persons_edit_is_a_new_revision(cycle: Cycle) -> None:
    await cycle.decide("approve")  # of the agent's revision; the edit makes it stale
    base = await SpecDraftStore(cycle.pool).latest(REPO, 3)
    assert base is not None
    # (the approval's gate.check is still queued; drop it to edit first)
    async with cycle.pool.connection() as conn:
        await conn.execute("DELETE FROM jobs WHERE kind = 'gate.check'")
    edited = base.markdown.replace("One tag is not enough.", "One tag is rarely enough.")
    queue = JobQueue(cycle.pool)
    await queue.enqueue("spec.edit", {"repo": REPO, "number": 3, "kind": "spec", "base": base.id,
                                      "actor": "dana", "markdown": edited}, key=None)  # fmt: skip
    [result] = await cycle.run("spec.edit")
    assert result["valid"] is True
    draft = await SpecDraftStore(cycle.pool).latest(REPO, 3)
    assert draft is not None and draft.author == "dana" and draft.id != base.id
    assert (await cycle.feature()).data["spec_draft"]["id"] == draft.id
    [waiting] = await cycle.run("gate.check")
    assert waiting["approved"] is False  # the approval was of the agent's revision

    broken = edited.replace("## Scope", "## Scop")
    await queue.enqueue("spec.edit", {"repo": REPO, "number": 3, "kind": "spec", "base": draft.id,
                                      "actor": "dana", "markdown": broken}, key=None)  # fmt: skip
    [invalid] = await cycle.run("spec.edit")
    assert invalid["valid"] is False
    await cycle.decide("approve")
    *_, blocked = await cycle.run("gate.check")
    assert blocked["approved"] is False and cycle.fake.opened == 0
    assert (await cycle.feature()).data["gate"]["title"].startswith("Blocked")
    stale = {"repo": REPO, "number": 3, "kind": "spec", "base": base.id, "actor": "dana",
             "markdown": edited + "x"}  # fmt: skip
    await queue.enqueue("spec.edit", stale, key=None)
    assert await cycle.run("spec.edit") == [{"ignored": "edited from an older revision"}]


# ---- the code gate ---------------------------------------------------------------------


async def test_code_gate_needs_the_agent_and_humans_only_when_the_policy_says(
    pool: Pool,
) -> None:
    await UserStore(pool).create("alexander", "correct horse battery")
    fake = FakeRepo()
    approvals = ApprovalStore(pool)
    keeper = Gatekeeper(
        lambda r: cast(Repo, fake), approvals, MergeLog(pool),
        directory=lambda: AccountDirectory(UserStore(pool), TeamStore(pool)),
    )  # fmt: skip
    item = Item(repo=REPO, gate="code", feature=3, task_key="T1")
    small = [{"filename": "packages/notes-core/src/core.py", "additions": 3, "deletions": 1}]

    async def gate(agent: Any, files: list[dict[str, Any]] = small, **kw: Any) -> Any:
        verdict, _ = await keeper.code_verdict(
            item, head_sha="h1", feature_owner="alexander", author=None,
            packages=["packages/notes-core"], files=files, agent=agent, **kw,
        )  # fmt: skip
        return verdict

    assert (await gate("approved")).approved  # a small change: the agent's pass is enough
    waiting = await gate("pending")
    assert not waiting.approved and waiting.summary().startswith("Waiting for: code_reviewer ⏳")
    migration = [{"filename": "db/migrations/2.sql", "additions": 1, "deletions": 0}]
    risky = await gate("approved", migration)
    assert not risky.approved and [r.role for r in risky.requirements] == [
        "code_reviewer", "tech_owners",
    ]  # fmt: skip
    assert "A human must review: the change touches `db/migrations/2.sql`." in risky.summary()
    assert not (await gate("approved", always_human=True)).approved

    # The agent's rounds ran out: a human approval of the head stands in for it.
    stalled = await gate("exhausted")
    assert [r.role for r in stalled.requirements] == ["tech_owners"] and not stalled.approved
    await approvals.record(item, subject="h1", username="alexander", verdict="approve")
    assert (await gate("exhausted")).approved
    assert (await gate("none")).approved  # no reviewer agent: people review it all
    # An approval of an older commit doesn't carry over.
    verdict, _ = await keeper.code_verdict(
        item, head_sha="h2", feature_owner="alexander", author=None,
        packages=["packages/notes-core"], files=small, agent="exhausted",
    )  # fmt: skip
    assert not verdict.approved

    pr = {"number": 9, "head": {"sha": "c0"}}
    outcome = await keeper.merge(REPO, pr, verdict, kind="task", feature=3, task_key="T1")
    assert not outcome.merged and outcome.blocked and fake.merges == []
    keeper.guard = lambda repo: _foreign()
    approved = await gate("approved")
    outcome = await keeper.merge(REPO, pr, approved, kind="task", feature=3, task_key="T1")
    assert outcome.blocked == "a foreign commit on main" and fake.merges == []
    keeper.guard = None
    outcome = await keeper.merge(REPO, pr, approved, kind="task", feature=3, task_key="T1")
    assert outcome.merged and outcome.merge_sha == FakeRepo.merge_sha(1) and fake.merges == ["c0"]
    assert fake.checks["c0"]["conclusion"] == "success"
    logged = await MergeLog(pool).by_merge_sha(REPO, FakeRepo.merge_sha(1))
    assert logged and logged.task_key == "T1" and logged.approvers == []


async def _foreign() -> str | None:
    return "a foreign commit on main"
