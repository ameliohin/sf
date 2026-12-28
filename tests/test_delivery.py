"""Delivery: scheduler, path locks, coder, task PR, the code gate, SF merges → dependents
(roadmap 2.1-2.3, 3.6-3.7)."""

from __future__ import annotations

import contextlib
import subprocess
from collections.abc import AsyncIterator
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import pytest

from sf.agents.base import AgentRequest, AgentResult, ToolPolicy, Usage
from sf.db import Pool
from sf.gate.store import ApprovalStore, Item, MergeLog, SnapshotStore, ThreadStore
from sf.github.client import Page
from sf.github.repo import FileChange, Repo
from sf.jobs.queue import JobQueue
from sf.models.config import Backend
from sf.orchestrator.delivery import JOB_TRAILER, DeliveryFlow, TaskRunStore, delivered
from sf.orchestrator.feature import FeatureState, FeatureStore
from sf.orchestrator.notes import Note, NoteStore
from sf.orchestrator.tasks import TaskState, TaskStore
from sf.pipelines.delivery.coder import Coder, CodeResult, CoderOutput, TestResult
from sf.pipelines.delivery.deploys import DeployTracker
from sf.pipelines.delivery.reviewer import Finding, Reviewer, ReviewResult
from sf.repo.paths import allowed, matches, overlap
from sf.sandbox import ExecResult, Mount
from sf.workspace import RepoMirror, Workspace
from tests.test_gate import FakeRepo
from tests.test_plan_flow import GOOD, Planner, task
from tests.test_plan_flow import decomposing as decomposing
from tests.test_planning import REPO, job
from tests.test_spec_writer import repo as repo
from tests.test_spec_writer import spec

T = TaskState

# ---- paths -----------------------------------------------------------------------------


def test_globs() -> None:
    assert matches("apps/cli/src/main.py", "apps/cli/src/**")
    assert matches("apps/cli/src/a/b.py", "apps/cli/**/*.py")
    assert matches("apps/cli/src/x.py", "apps/cli/src")  # a plain directory covers its files
    assert not matches("apps/cli/tests/x.py", "apps/cli/src/**")
    assert not matches("apps/cli/src/a/b.py", "apps/cli/src/*.py")
    assert allowed(".venv/lib/x.py", ["**/.venv/**"])

    assert overlap(["apps/cli/src/**"], ["apps/cli/src/main.py"])
    assert overlap(["apps/cli/**"], ["apps/cli/src/**"])
    assert not overlap(["apps/cli/src/**"], ["packages/core/src/**"])
    assert not overlap(["packages/core/src/store.py"], ["packages/core/tests/test_store.py"])
    assert overlap(["**/*.py"], ["apps/x.py"])  # unanchored: could be anything


# ---- the coder -------------------------------------------------------------------------


def git_repo(root: Path) -> None:
    for cmd in (["init", "-q"], ["add", "-A"], ["-c", "user.email=t@t", "-c", "user.name=t",
                                                "commit", "-qm", "init"]):  # fmt: skip
        subprocess.run(["git", *cmd], cwd=root, check=True)


class EditingAgent:
    """Each run applies the next scripted edit to the working copy."""

    name = Backend.CLAUDE

    def __init__(self, *edits: dict[str, str | None]) -> None:
        self.edits = list(edits)
        self.requests: list[AgentRequest] = []

    async def run(self, request: AgentRequest) -> AgentResult:
        self.requests.append(request)
        for path, text in self.edits.pop(0).items():
            f = request.workdir / path
            if text is None:
                f.unlink()
            else:
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_text(text)
        return AgentResult(
            backend=self.name,
            output=CoderOutput(status="done", summary="Adds tag filters.",
                               commit_message="Filter notes by all tags"),
            changed_files=[], usage=Usage(cost_usd=0.4),
        )  # fmt: skip


class ScriptedTests:
    isolated = True

    def __init__(self, *codes: int) -> None:
        self.codes = list(codes)
        self.commands: list[list[str]] = []

    async def exec(self, argv: list[str], *, workdir: Path, stdin: bytes | None = None,
                   env: dict[str, str] | None = None, mounts: list[Mount] | None = None,
                   timeout_s: float = 1800, read_only: bool = False,
                   stdout_path: Path | None = None) -> ExecResult:  # fmt: skip
        self.commands.append(argv)
        code = self.codes.pop(0)
        return ExecResult(
            code, b"1 passed" if code == 0 else b"FAILED test_store.py::test_tags", b""
        )


class GitMirror:
    def __init__(self, root: Path) -> None:
        self.root = root

    @contextlib.asynccontextmanager
    async def checkout(self, ref: str = "main", *, fetch: bool = True) -> AsyncIterator[Workspace]:
        self.ref = ref
        yield Workspace(path=self.root, sha="base123456789", mirror=self.root)


async def test_coder_retries_on_paths_and_tests_then_hands_over_the_change(repo: Path) -> None:
    git_repo(repo)
    core = "packages/notes-core/src/core.py"
    agent = EditingAgent(
        {core: "x = 1\n", "README.md": "oops\n"},  # outside the task's paths
        {"README.md": None},  # reverted, but the tests fail
        {core: "x = 2\n", "packages/notes-core/src/__pycache__/core.pyc": "bytes"},
    )
    tests = ScriptedTests(1, 0)
    planned = task("T1", "packages/notes-core")
    coder = Coder(agent, cast(dict[str, RepoMirror], {REPO: GitMirror(repo)}), tests)
    result = await coder.run(REPO, feature=3, task=planned, spec_path="s.md", spec_text=spec())

    assert result.status == "done" and result.attempts == 3
    assert result.changed == [core]  # the build leftover is not part of the change
    assert result.files == {core: FileChange(b"x = 2\n", "100644")}
    assert "outside the task's allowed paths" in result.problems[0]
    assert "README.md" in result.problems[0] and "the tests failed" in result.problems[1]
    assert tests.commands == [["uv", "run", "pytest", "apps/notes-cli", "packages/notes-core"]] * 2
    first, last = agent.requests[0], agent.requests[-1]
    assert first.tools == ToolPolicy.EDIT_AND_SHELL and first.allowed_paths == planned.touches
    assert "`packages/notes-core/src/**`" in first.prompt and "### AC-1" in first.prompt
    assert "FAILED test_store.py::test_tags" in last.prompt
    assert result.cost_usd == Decimal("1.2")


async def test_coder_runs_the_repos_lint_checks_before_the_tests(repo: Path) -> None:
    root = repo / "pyproject.toml"
    root.write_text(root.read_text() + "[tool.ruff]\nline-length = 100\n")
    git_repo(repo)
    core = "packages/notes-core/src/core.py"
    agent = EditingAgent({core: "x  =  1\n"}, {core: "x = 1\n"})
    sandbox = ScriptedTests(0, 1, 0, 0, 0)  # lint ok, format fails; then all pass
    coder = Coder(agent, cast(dict[str, RepoMirror], {REPO: GitMirror(repo)}), sandbox)
    result = await coder.run(
        REPO, feature=3, task=task("T1", "packages/notes-core"), spec_path="s.md", spec_text=spec()
    )

    assert result.status == "done" and result.attempts == 2
    check = ["uv", "run", "ruff", "check", "--force-exclude", core]
    fmt = ["uv", "run", "ruff", "format", "--check", "--force-exclude", core]
    tests = ["uv", "run", "pytest", "apps/notes-cli", "packages/notes-core"]
    assert sandbox.commands == [check, fmt, check, fmt, tests]
    assert "the check `uv run ruff format --check" in result.problems[0]
    assert "`uv run ruff check --force-exclude`" in agent.requests[0].prompt
    assert [c.passed for c in result.checks] == [True, True]


# ---- the flow --------------------------------------------------------------------------


class TaskRepo(FakeRepo):
    """Adds branches, API commits and task PRs to the planning fake."""

    def __init__(self) -> None:
        super().__init__()
        self.branches: dict[str, str] = {}
        self.messages: dict[str, str] = {}
        self.commits: list[tuple[str, dict[str, Any]]] = []
        self.pulls: dict[str, dict[str, Any]] = {}
        self.base = "/repos/o/r"
        self.gh = cast(Any, self)
        self.ci: dict[str, list[dict[str, Any]]] = {}  # head sha → check runs
        self.named_checks: dict[tuple[str, str], dict[str, Any]] = {}  # (name, sha) → run
        self.task_merges: list[str] = []
        self.files = [{"filename": "packages/notes-core/src/core.py", "status": "modified",
                       "additions": 2, "deletions": 1,
                       "patch": "@@ -1,2 +1,3 @@\n x = 1\n+y = 2\n z = 3"}]  # fmt: skip

    async def get(self, url: str, **_: Any) -> Page:  # repo.gh.get for commit messages
        return Page(200, {"message": self.messages[url.rsplit("/", 1)[1]]})

    async def branch_sha(self, branch: str) -> str | None:
        return self.branches.get(branch, "main0" if branch == "main" else None)

    async def commit_files(self, branch: str, *, parent: str, files: dict[str, Any],
                           message: str) -> str:  # fmt: skip
        sha = f"c{len(self.commits) + 1:039d}"
        self.commits.append((branch, files))
        self.branches[branch], self.messages[sha] = sha, message
        if branch in self.pulls:
            self.pulls[branch]["head"]["sha"] = sha
        return sha

    async def find_pull(self, head: str, *, state: str = "open") -> dict[str, Any] | None:
        return self.pulls.get(head)

    async def open_pull(self, **kw: Any) -> dict[str, Any]:
        if not kw["head"].startswith("sf/task-"):
            return await super().open_pull(**kw)  # a spec or plan commit PR
        n = 30 + len(self.pulls)
        pr = {**kw, "number": n, "head": {"ref": kw["head"], "sha": self.branches[kw["head"]]},
              "base": {"ref": "main"}, "user": {"login": "sf[bot]"},
              "node_id": f"PR_{n}", "state": "open"}  # fmt: skip
        self.pulls[kw["head"]] = pr
        return pr

    async def pull(self, number: int) -> dict[str, Any]:
        for pr in self.pulls.values():
            if pr["number"] == number:
                return pr
        return await super().pull(number)

    async def pull_files(self, number: int) -> list[dict[str, Any]]:
        return self.files

    async def all_check_runs(self, sha: str) -> list[dict[str, Any]]:
        return self.ci.get(sha, [])

    async def check_annotations(self, run_id: int) -> list[dict[str, Any]]:
        return [{"path": "a.py", "start_line": 3, "message": "E501 Line too long"}]

    async def job_log(self, job_id: int) -> str:
        return "2026-12-06T10:00:00.1Z ##[group]Run ruff\n2026-12-06T10:00:01.2Z Found 1 error.\n"

    async def report_check_run(self, *, name: str, sha: str, conclusion: str | None,
                               title: str, summary: str) -> dict[str, Any]:  # fmt: skip
        self.named_checks[(name, sha)] = {"conclusion": conclusion, "title": title,
                                          "summary": summary}  # fmt: skip
        return await super().report_check_run(
            name=name, sha=sha, conclusion=conclusion, title=title, summary=summary
        )

    async def merge_at(self, number: int, sha: str, method: str = "squash") -> tuple[Any, Any]:
        pr = next((p for p in self.pulls.values() if p["number"] == number), None)
        if pr is None:
            return await super().merge_at(number, sha, method)
        assert pr["head"]["sha"] == sha, "the merge must be pinned to the head"
        self.task_merges.append(sha)
        merge_sha = f"t{len(self.task_merges)}".ljust(40, "0")
        pr.update(state="closed", merge_commit_sha=merge_sha, merged_at="2026-12-23T12:00:00Z")
        return merge_sha, None


class StubCoder:
    def __init__(self, *results: CodeResult) -> None:
        self.results = list(results)
        self.calls: list[dict[str, Any]] = []

    async def run(self, repo: str, **kw: Any) -> CodeResult:
        self.calls.append(kw)
        return self.results.pop(0)


def done(files: dict[str, Any] | None = None) -> CodeResult:
    return CodeResult(
        status="done", summary="Adds the filter.", commit_message="Filter by all tags",
        notes="", base_sha="main123", changed=sorted(files or {"a.py": None}),
        tests=TestResult(command=["uv", "run", "pytest"], exit_code=0), problems=[], attempts=1,
        cost_usd=Decimal("0.5"), transcripts=[],
        files=files or {"packages/notes-core/src/core.py": FileChange(b"x\n")},
    )  # fmt: skip


@pytest.fixture
async def in_delivery(
    decomposing: tuple[Planner, Any, Any], pool: Pool
) -> tuple[DeliveryFlow, TaskRepo, StubCoder]:
    """The plan from test_plan_flow approved and committed: F-3/T1 ready, F-3/T2 blocked."""
    planner, agent, _ = decomposing
    flow = planner.flow
    fake = TaskRepo()
    shared = ("main", "branch", "merges")
    fake.__dict__.update({k: v for k, v in vars(planner.fake).items()
                          if k not in fake.__dict__ or k in shared})  # fmt: skip
    fake.task_merges = []
    flow.repos = lambda r: cast(Repo, fake)
    assert flow.gatekeeper is not None
    flow.gatekeeper.repos = flow.repos
    planner.fake = fake
    agent.plans.append(GOOD)
    await planner.run("plan.draft")
    await planner.decide_plan("approve")
    await planner.run("gate.check")
    await planner.run("plan.apply")
    coder = StubCoder()
    delivery = DeliveryFlow(
        flow.store, TaskStore(pool), TaskRunStore(pool), JobQueue(pool),
        flow.notes, flow.repos, planning=flow, gatekeeper=flow.gatekeeper,
        threads=ThreadStore(pool), snapshots=SnapshotStore(pool),
        coder=cast(Coder, coder), max_parallel=2,
    )  # fmt: skip
    return delivery, fake, coder


T1_ITEM = Item(repo=REPO, gate="code", feature=3, task_key="T1")


async def decide(pool: Pool, sha: str, verdict: str = "approve", body: str = "") -> None:
    """What the task screen does: record the decision on the head commit."""
    await ApprovalStore(pool).record(T1_ITEM, subject=sha, username="alexander",
                                     verdict=verdict, body=body)  # type: ignore[arg-type]  # fmt: skip


async def run_delivery(d: DeliveryFlow, pool: Pool, kind: str) -> list[dict[str, Any]]:
    queue, results = JobQueue(pool), []
    handlers = {"task.schedule": d.schedule, "task.code": d.code, "task.review": d.review,
                "pr.review": d.pr_review, "feature.retry": d.retry,
                "task.deployments": d.deployments}  # fmt: skip
    while claimed := await queue.claim("w", kinds=[kind]):
        results.append(await handlers[kind](claimed))
        await queue.complete(claimed, "w", results[-1])
    return results


def merged_job(pr: int) -> Any:
    return job("pr.closed", pr).model_copy(
        update={"payload": {"repo": REPO, "number": pr, "merged": True}}
    )


def task_job(kind: str, key: str, jid: int = 1) -> Any:
    return job(kind, 3).model_copy(update={
        "id": jid, "key": f"{kind}-{jid}", "payload": {"repo": REPO, "feature": 3, "key": key},
    })  # fmt: skip


async def notes_of(pool: Pool, key: str | None = None) -> list[Note]:
    return [n for n in await NoteStore(pool).for_feature(REPO, 3) if key in (None, n.task_key)]


async def test_task_goes_from_ready_to_merged_and_unblocks_its_dependent(
    in_delivery: tuple[DeliveryFlow, TaskRepo, StubCoder], pool: Pool
) -> None:
    delivery, fake, coder = in_delivery
    tasks = TaskStore(pool)
    assert "Ready tasks start automatically" in (await notes_of(pool))[-1].body

    # The plan's apply queued a schedule: T1 starts, T2 waits for it.
    [scheduled] = await run_delivery(delivery, pool, "task.schedule")
    assert scheduled == {"started": ["F-3/T1"], "waiting": {}}
    t1 = await tasks.get(REPO, 3, "T1")
    assert t1 and t1.state == T.IN_PROGRESS and t1.attempts == 1

    # The coder's change becomes an API commit on sf/task-3-t1 and a PR.
    coder.results.append(done())
    [coded] = await run_delivery(delivery, pool, "task.code")
    assert coded["state"] == "in_review" and coded["pr"] == 30
    [(branch, files)] = fake.commits
    assert branch == "sf/task-3-t1" and list(files) == ["packages/notes-core/src/core.py"]
    message = fake.messages[coded["commit"]]
    assert (
        message.startswith("Filter by all tags\n\nAdds the filter.")
        and f"Task F-3/T1\n{JOB_TRAILER}:" in message
    )
    pr = fake.pulls["sf/task-3-t1"]
    assert pr["body"].startswith("Task F-3/T1: Filter by all tags in the core")
    assert "Closes #" not in pr["body"]
    assert pr["title"] == "Filter by all tags in the core (F-3/T1)"
    assert coder.calls[0]["task"].key == "T1" and "### AC-1" in coder.calls[0]["spec_text"]
    t1 = await tasks.get(REPO, 3, "T1")
    assert t1 and t1.pr == 30 and t1.cost_usd == Decimal("0.5")
    [implemented] = await notes_of(pool, "T1")
    assert implemented.body.startswith("T1 is implemented in [PR #30]")

    # Merged: T1 done, T2 ready and scheduled next.
    result = await delivery.pr_closed(merged_job(30))
    assert result == {"state": "merged", "unblocked": ["T2"], "deploy_targets": []}
    t2 = await tasks.get(REPO, 3, "T2")
    assert t2 and t2.state == T.READY
    [scheduled] = await run_delivery(delivery, pool, "task.schedule")
    assert scheduled["started"] == ["F-3/T2"]

    coder.results.append(done({"apps/notes-cli/src/cli.py": FileChange(b"y\n")}))
    [coded] = await run_delivery(delivery, pool, "task.code")
    assert (await delivery.pr_closed(merged_job(coded["pr"])))["state"] == "merged"
    feature = await FeatureStore(pool).get(REPO, 3)
    assert feature and feature.state == FeatureState.VERIFYING  # every task merged
    # Its code is on main: the drafts waiting for it are checked now (§5.9).
    ready = [j for j in await JobQueue(pool).list() if j.kind == "feature.start_ready"]
    assert [j.payload for j in ready] == [{"repo": REPO}]


async def test_a_retried_job_reuses_its_commit(
    in_delivery: tuple[DeliveryFlow, TaskRepo, StubCoder], pool: Pool
) -> None:
    delivery, fake, coder = in_delivery
    await run_delivery(delivery, pool, "task.schedule")
    claimed = await JobQueue(pool).claim("w", kinds=["task.code"])
    assert claimed is not None
    # The first attempt committed, then died before opening the PR.
    fake.branches["sf/task-3-t1"] = "c" * 40
    fake.messages["c" * 40] = f"Filter\n\n{JOB_TRAILER}: {claimed.id}"
    async with pool.connection() as conn:
        await conn.execute(
            "INSERT INTO task_runs (repo, feature, key, job_id, status, summary, base_sha,"
            " commit_sha, attempts) VALUES (%s, 3, 'T1', %s, 'done', 'Did it.', 'b', %s, 1)",
            (REPO, claimed.id, "c" * 40),
        )
    result = await delivery.code(claimed)
    assert result["commit"] == "c" * 40 and coder.calls == [] and fake.commits == []
    assert "> Did it." in fake.pulls["sf/task-3-t1"]["body"]


async def test_path_locks_and_blocked_tasks(
    in_delivery: tuple[DeliveryFlow, TaskRepo, StubCoder], pool: Pool
) -> None:
    delivery, _, coder = in_delivery
    tasks = TaskStore(pool)
    t2 = await tasks.get(REPO, 3, "T2")
    assert t2 is not None
    await tasks.move(t2, T.READY)  # pretend T2 didn't depend on T1
    await delivery._planned(t2)  # pyright: ignore[reportPrivateUsage]
    delivery._plans[(REPO, 3, "1")].tasks[1].touches = ["packages/notes-core/src/**"]
    [scheduled] = await run_delivery(delivery, pool, "task.schedule")
    assert scheduled == {"started": ["F-3/T1"], "waiting": {"F-3/T2": "paths locked by F-3/T1"}}

    # The coder gives up: the task waits for a human, and Retry brings it back.
    coder.results.append(done().model_copy(update={"status": "failed", "files": {},
                                                   "problems": ["the tests failed"]}))  # fmt: skip
    [result] = await run_delivery(delivery, pool, "task.code")
    assert result["state"] == "blocked_human"
    asked = (await notes_of(pool, "T1"))[-1]
    assert asked.kind == "question" and "press **Retry**" in asked.body
    assert "the tests failed" in asked.body
    retry = task_job("feature.retry", "T1")
    retry.payload |= {"actor": "alexander", "allow": ["services/api/tests/test_api.py"]}
    assert await delivery.retry(retry) == {"state": "ready"}
    # Allow files: the coder gets the wider paths from now on, and the feature hears why.
    t1 = await TaskStore(pool).get(REPO, 3, "T1")
    assert t1 and t1.data["allowed_extra"] == ["services/api/tests/test_api.py"]
    assert (await notes_of(pool, "T1"))[-1].body == (
        "alexander allowed T1 to change `services/api/tests/test_api.py` as well, on top of "
        "the plan's paths."
    )
    planned = await delivery._planned(t1)  # pyright: ignore[reportPrivateUsage]
    assert planned.touches[-1] == "services/api/tests/test_api.py"
    assert "services/api/tests/test_api.py" not in delivery._plans[(REPO, 3, "1")].tasks[0].touches


async def test_sf_merges_a_task_once_the_gate_passes_and_ci_is_green(
    in_delivery: tuple[DeliveryFlow, TaskRepo, StubCoder], pool: Pool
) -> None:
    delivery, fake, coder = in_delivery
    await run_delivery(delivery, pool, "task.schedule")
    coder.results.append(done())
    [coded] = await run_delivery(delivery, pool, "task.code")
    review, head = job("pr.review", coded["pr"]), coded["commit"]
    assert "Review this change on the task's screen" in fake.pulls["sf/task-3-t1"]["body"]

    # No reviewer agent configured here: the code gate is the people's alone.
    waiting = await delivery.pr_review(review)
    assert waiting == {"gate": "Waiting for 1 of 1 approvals"}
    assert fake.named_checks[("sf/gate", head)]["conclusion"] is None  # pending, not failed
    snapshot = await SnapshotStore(pool).get(REPO, coded["pr"], head)
    assert snapshot and snapshot.files[0]["filename"] == CORE

    await decide(pool, head)
    fake.ci[head] = [{"id": 1, "name": "ci", "status": "in_progress", "conclusion": None}]
    assert await delivery.pr_review(review) == {"gate": "Approved", "waiting": "CI pending"}
    assert fake.task_merges == []
    fake.ci[head] = [{"id": 1, "name": "ci", "status": "completed", "conclusion": "success"}]
    merged = await delivery.pr_review(review)
    assert merged["merged"] is True and merged["approvers"] == ["alexander"]
    assert merged["unblocked"] == ["T2"] and fake.task_merges == [head]
    assert fake.named_checks[("sf/gate", head)]["conclusion"] == "success"
    t1 = await TaskStore(pool).get(REPO, 3, "T1")
    assert t1 and t1.state == T.MERGED and t1.data["merge_sha"].startswith("t1")
    logged = await MergeLog(pool).by_merge_sha(REPO, t1.data["merge_sha"])
    assert logged and logged.kind == "task" and logged.task_key == "T1"
    # The close event that follows finds the task already merged.
    assert await delivery.pr_closed(merged_job(coded["pr"])) == {"ignored": "task is merged"}


# ---- the review loop ---------------------------------------------------------------------


class StubReviewer:
    def __init__(self) -> None:
        self.results: list[ReviewResult] = []
        self.calls: list[dict[str, Any]] = []

    async def review(self, repo: str, **kw: Any) -> ReviewResult:
        self.calls.append(kw)
        return self.results.pop(0).model_copy(update={"sha": kw["head_sha"]})


def verdict(*findings: Finding) -> ReviewResult:
    blocking = any(f.severity == "blocking" for f in findings)
    return ReviewResult(
        sha="", verdict="request_changes" if blocking else "approve", summary="Looks focused.",
        findings=list(findings), inline=[f for f in findings if f.line == 2],
        cost_usd=Decimal("0.2"),
    )  # fmt: skip


CORE = "packages/notes-core/src/core.py"


def as_job(kind: str, number: int, jid: int) -> Any:
    return job(kind, number).model_copy(update={"id": jid, "key": f"{kind}-{jid}"})


async def test_findings_and_failed_ci_go_back_to_the_coder_until_the_gate_passes(
    in_delivery: tuple[DeliveryFlow, TaskRepo, StubCoder], pool: Pool
) -> None:
    delivery, fake, coder = in_delivery
    reviewer = StubReviewer()
    delivery.reviewer = cast(Reviewer, reviewer)
    tasks = TaskStore(pool)
    await run_delivery(delivery, pool, "task.schedule")
    coder.results.append(done())
    [coded] = await run_delivery(delivery, pool, "task.code")
    c1 = coded["commit"]

    # The reviewer finds a bug: threads on the lines in the task screen, sf/review fails,
    # and the agent's "changes requested" goes into the approvals log.
    reviewer.results.append(verdict(
        Finding(path=CORE, line=2, severity="blocking", body="y is never used"),
        Finding(path=CORE, line=40, severity="suggestion", body="Name it better"),
    ))  # fmt: skip
    [reviewed] = await run_delivery(delivery, pool, "task.review")
    assert reviewed["verdict"] == "request_changes" and reviewer.calls[0]["head_sha"] == c1
    threads = await ThreadStore(pool).threads(T1_ITEM)
    assert [(t.root.anchor, t.root.body, t.root.author) for t in threads] == [
        (f"{CORE}:2", "**blocking**: y is never used", None),
        (f"{CORE}:40", "**suggestion**: Name it better", None),
    ]
    [agent_said] = await ApprovalStore(pool).for_item(T1_ITEM)
    assert (agent_said.username, agent_said.verdict, agent_said.subject) == (
        "sf:code_reviewer", "request_changes", c1,
    )  # fmt: skip
    assert fake.named_checks[("sf/review", c1)]["conclusion"] == "failure"

    # The follow-up pr.review sends it back: round 1, with the findings as feedback.
    results = await run_delivery(delivery, pool, "pr.review")
    [back] = [r for r in results if "round" in r]  # the other queued checks find it moved
    assert all("ignored" in r for r in results if r is not back)
    assert back["round"] == 1 and back["because"] == [f"agent:{c1}"]
    t1 = await tasks.get(REPO, 3, "T1")
    assert t1 and t1.state == T.IN_PROGRESS and "y is never used" in t1.data["feedback"]
    assert "T1 goes back to the coder (the code reviewer), round 1 of 2." in [
        n.body for n in await notes_of(pool, "T1")
    ]

    coder.results.append(done())
    [fixed] = await run_delivery(delivery, pool, "task.code")
    c2 = fixed["commit"]
    assert coder.calls[-1]["ref"] == "refs/heads/sf/task-3-t1"
    assert "y is never used" in coder.calls[-1]["feedback"]
    assert (await notes_of(pool, "T1"))[-1].body == f"Pushed `{c2[:7]}` to T1: Adds the filter."

    # The reviewer is happy with c2, but CI fails on it: round 2, with the CI output.
    fake.ci[c2] = [{"id": 7, "name": "ci", "status": "completed", "conclusion": "failure"},
                   {"id": 8, "name": "sf/validate", "status": "completed",
                    "conclusion": "success"}]  # fmt: skip
    reviewer.results.append(verdict())
    await run_delivery(delivery, pool, "task.review")
    assert fake.named_checks[("sf/review", c2)]["conclusion"] == "success"
    results = await run_delivery(delivery, pool, "pr.review")
    assert [r.get("round") for r in results if "round" in r] == [2]
    t1 = await tasks.get(REPO, 3, "T1")
    assert t1 and t1.state == T.IN_PROGRESS
    feedback = t1.data["feedback"]
    assert f"CI failed on commit {c2[:12]}" in feedback and "### ci (failure)" in feedback
    assert "a.py:3: E501 Line too long" in feedback and "Found 1 error." in feedback
    assert "##[group]" not in feedback and "2026-12-06T" not in feedback

    # c3 passes CI and review: the gate passes with no human needed, and SF merges.
    coder.results.append(done())
    [fixed] = await run_delivery(delivery, pool, "task.code")
    c3 = fixed["commit"]
    fake.ci[c3] = [{"id": 9, "name": "ci", "status": "completed", "conclusion": "success"}]
    reviewer.results.append(verdict())
    await run_delivery(delivery, pool, "task.review")
    [final] = [r for r in await run_delivery(delivery, pool, "pr.review") if "gate" in r]
    assert final["gate"] == "Approved" and final["merged"] and final["approvers"] == []
    assert fake.named_checks[("sf/gate", c3)]["conclusion"] == "success"
    assert fake.task_merges == [c3]
    t1 = await tasks.get(REPO, 3, "T1")
    assert t1 and t1.state == T.MERGED and t1.data["rounds"] == 2
    assert t1.cost_usd == Decimal("1.5") + Decimal("0.6")  # three coder runs, three reviews


async def test_human_change_requests_are_answered_and_the_round_limit_stops_the_loop(
    in_delivery: tuple[DeliveryFlow, TaskRepo, StubCoder], pool: Pool
) -> None:
    delivery, _, coder = in_delivery
    tasks = TaskStore(pool)
    await run_delivery(delivery, pool, "task.schedule")
    coder.results.append(done())
    [coded] = await run_delivery(delivery, pool, "task.code")
    pr = coded["pr"]

    c1 = coded["commit"]
    root = await ThreadStore(pool).comment(T1_ITEM, "Magic number", subject=c1,
                                           author="alexander", anchor=f"{CORE}:2")  # fmt: skip
    await decide(pool, c1, "request_changes", "Please use a constant.")
    back = await delivery.pr_review(as_job("pr.review", pr, 501))
    [request] = await ApprovalStore(pool).for_item(T1_ITEM)
    assert back["because"] == [f"human:{request.id}"]
    t1 = await tasks.get(REPO, 3, "T1")
    assert t1 and "alexander requested changes:\nPlease use a constant." in t1.data["feedback"]
    assert f"- {CORE}:2: alexander: Magic number" in t1.data["feedback"]

    coder.results.append(done())
    [fixed] = await run_delivery(delivery, pool, "task.code")
    [thread] = await ThreadStore(pool).threads(T1_ITEM)
    assert thread.root.id == root.id
    assert [r.body for r in thread.replies] == [f"Addressed in `{fixed['commit'][:7]}`."]
    assert await delivery.pr_review(as_job("pr.review", pr, 502)) != back  # handled: no repeat
    t1 = await tasks.get(REPO, 3, "T1")
    assert t1 and t1.state == T.IN_REVIEW

    # The limit is reached: the factory stops and asks a human, keeping the feedback.
    await tasks.update(t1, data={"rounds": 2})  # the test policy's limit
    await decide(pool, fixed["commit"], "request_changes", "Still wrong.")
    stalled = await delivery.pr_review(as_job("pr.review", pr, 503))
    assert stalled == {"stalled": True, "rounds": 2}
    t1 = await tasks.get(REPO, 3, "T1")
    assert t1 and t1.state == T.IN_REVIEW and t1.data["stalled"]
    stopped = (await notes_of(pool, "T1"))[-1]
    assert stopped.kind == "question" and "press **Retry** on F-3/T1" in stopped.body
    assert "is still not passing after 2 rounds" in stopped.body
    assert stopped.details and "Still wrong." in stopped.details

    # Retry gives it more rounds and resends the open feedback.
    retried = await delivery.retry(task_job("feature.retry", "T1", 504))
    assert retried["round"] == 1
    t1 = await tasks.get(REPO, 3, "T1")
    assert t1 and t1.state == T.IN_PROGRESS and "Still wrong." in t1.data["feedback"]
    assert not t1.data["stalled"]


def test_diff_lines_and_ci_log_tail() -> None:
    from sf.orchestrator.delivery import ci_log_tail
    from sf.pipelines.delivery.reviewer import diff_lines

    patch = (
        "@@ -1,3 +1,4 @@\n a\n-b\n+B\n+C\n c\n@@ -10,2 +11,2 @@\n x\n\\ No newline at end of file"
    )
    assert diff_lines(patch) == {1, 2, 3, 4, 11}
    log = "\n".join([
        "2026-12-06T10:00:00.0000000Z ##[group]Run uv run ruff check",
        "2026-12-06T10:00:01.0000000Z E501 Line too long", "",
        "2026-12-06T10:00:02.0000000Z ##[error]Process completed with exit code 1.",
        "2026-12-06T10:00:03.0000000Z Post job cleanup.", "2026-12-06T10:00:04.0000000Z noise",
    ])  # fmt: skip
    assert ci_log_tail(log) == "E501 Line too long\n##[error]Process completed with exit code 1."


class ReviewingAgent:
    name = Backend.CLAUDE

    def __init__(self, output: Any) -> None:
        self.output = output
        self.requests: list[AgentRequest] = []

    async def run(self, request: AgentRequest) -> AgentResult:
        self.requests.append(request)
        return AgentResult(backend=self.name, output=self.output, changed_files=[],
                           usage=Usage(cost_usd=0.3))  # fmt: skip


async def test_reviewer_keeps_inline_comments_on_diff_lines_and_decides_the_verdict(
    repo: Path,
) -> None:
    from sf.pipelines.delivery.reviewer import ReviewOutput, render_feedback, render_review

    out = ReviewOutput(summary="Mostly right.", findings=[
        Finding(path=CORE, line=2, severity="suggestion", body="Rename y"),
        Finding(path=CORE, line=99, severity="blocking", body="Off-by-one in the loop"),
        Finding(path="", line=0, severity="suggestion", body="  "),  # empty: dropped
    ])  # fmt: skip
    agent = ReviewingAgent(out)
    mirror = GitMirror(repo)
    reviewer = Reviewer(agent, cast(dict[str, RepoMirror], {REPO: mirror}))
    files = [{"filename": CORE, "status": "modified", "patch": "@@ -1,2 +1,3 @@\n x\n+y\n z"}]
    kw: dict[str, Any] = {"feature": 3, "task": task("T1", "packages/notes-core"),
                          "spec_path": "s.md", "spec_text": spec(), "branch": "sf/task-6",
                          "files": files}  # fmt: skip
    assert await reviewer.review(REPO, head_sha="moved-on", **kw) is None  # stale: skipped

    result = await reviewer.review(REPO, head_sha="base123456789", **kw)
    assert result and mirror.ref == "refs/heads/sf/task-6"
    request = agent.requests[0]
    assert request.tools == ToolPolicy.READ_ONLY and "+y" in request.prompt
    assert result.verdict == "request_changes" and len(result.findings) == 2
    assert [f.line for f in result.inline] == [2]  # line 99 isn't in the diff
    body = render_review(result, marker="<!-- m -->")
    assert "1 blocking issue**" in body and "`packages/notes-core/src/core.py:99`" in body
    assert render_feedback(result).endswith(f"- {CORE}:99: Off-by-one in the loop")


class StubDeploys(DeployTracker):
    """Real deployment matching; every change targets `staging`."""

    def __init__(self) -> None:
        super().__init__({})

    async def targets(self, repo: str, sha: str, changed: list[str]) -> list[str]:
        return ["staging"]


def deployment(dep_id: int, sha: str, at: str, *statuses: dict[str, Any]) -> dict[str, Any]:
    return {"id": dep_id, "sha": sha, "created_at": at, "statuses": list(statuses)}


async def test_merged_task_is_deployed_when_its_environments_have_it(
    in_delivery: tuple[DeliveryFlow, TaskRepo, StubCoder], pool: Pool
) -> None:
    delivery, fake, coder = in_delivery
    delivery.deploys = StubDeploys()
    deps: list[dict[str, Any]] = []  # newest first
    ancestors = {"m1": {"m1", "m2", "m3"}}

    async def deployments(environment: str, **_: Any) -> list[dict[str, Any]]:
        assert environment == "staging"
        return deps

    async def deployment_statuses(dep_id: int) -> list[dict[str, Any]]:
        return next(d["statuses"] for d in deps if d["id"] == dep_id)

    async def contains(sha: str, commit: str) -> bool:
        return commit in ancestors.get(sha, {sha})

    fake.__dict__.update(deployments=deployments, deployment_statuses=deployment_statuses,
                         contains=contains)  # fmt: skip
    tasks = TaskStore(pool)
    await run_delivery(delivery, pool, "task.schedule")
    coder.results.append(done())
    [coded] = await run_delivery(delivery, pool, "task.code")
    fake.pulls["sf/task-3-t1"].update(merge_commit_sha="m1", merged_at="2026-12-06T12:00:00Z")

    result = await delivery.pr_closed(merged_job(coded["pr"]))
    assert result["state"] == "merged" and result["deploy_targets"] == ["staging"]
    assert result["unblocked"] == ["T2"]  # dependents start on merge, not on deploy
    [checked] = await run_delivery(delivery, pool, "task.deployments")
    assert checked == {"tasks": {"T1": {"staging": "waiting"}}}

    # A deploy from before the merge doesn't count; a later one that failed is reported once.
    deps[:0] = [deployment(2, "m2", "2026-12-06T12:05:00Z", {"state": "failure"}),
                deployment(1, "m0", "2026-12-06T11:00:00Z", {"state": "success"})]  # fmt: skip
    for jid in (1, 2):
        checked = await delivery.deployments(as_job("task.deployments", 0, jid))
        assert checked == {"tasks": {"T1": {"staging": "failure"}}}
    [failed] = [n for n in await notes_of(pool, "T1")
                if n.kind == "warning" and "deployment" in n.body]  # once  # fmt: skip
    assert "The deployment of T1 to `staging` failed" in failed.body

    # The next deploy succeeds: it carries the merge, so the task is deployed.
    url = "https://staging.example.test"
    success = {"state": "success", "environment_url": url}
    deps.insert(0, deployment(3, "m3", "2026-12-06T12:10:00Z", {"state": "inactive"}, success))
    checked = await delivery.deployments(as_job("task.deployments", 0, 3))
    assert checked == {"tasks": {"T1": {"staging": "success"}}}
    t1 = await tasks.get(REPO, 3, "T1")
    assert t1 and t1.state == T.DEPLOYED and delivered(t1)
    deployed = (await notes_of(pool, "T1"))[-1]
    assert (deployed.kind, deployed.body) == ("success", f"T1 is deployed to [staging]({url}).")
    assert await delivery.deployments(as_job("task.deployments", 0, 4)) == {"tasks": {}}


async def test_a_review_skipped_while_github_lagged_is_queued_again(
    in_delivery: tuple[DeliveryFlow, TaskRepo, StubCoder], pool: Pool
) -> None:
    """F-16/T2: the review job ran just after SF's push, GitHub still showed the previous
    head, so the job skipped. The next gate check must queue the review again, not drop it
    as a duplicate of the finished job."""
    delivery, fake, coder = in_delivery
    reviewer = StubReviewer()
    delivery.reviewer = cast(Reviewer, reviewer)
    await run_delivery(delivery, pool, "task.schedule")
    coder.results.append(done())
    [coded] = await run_delivery(delivery, pool, "task.code")
    c1, pr = coded["commit"], fake.pulls["sf/task-3-t1"]

    pr["head"]["sha"] = "0ld" * 8  # GitHub hasn't caught up with the push yet
    [skipped] = await run_delivery(delivery, pool, "task.review")
    assert skipped == {"ignored": "not the head commit any more"} and reviewer.calls == []

    pr["head"]["sha"] = c1  # now it has; a gate check comes (CI finished, the reconciler)
    await delivery.pr_review(as_job("pr.review", coded["pr"], 901))
    reviewer.results.append(verdict())
    [reviewed] = await run_delivery(delivery, pool, "task.review")
    assert reviewed["verdict"] == "approve" and reviewer.calls[0]["head_sha"] == c1
    keys = [j.key or "" for j in await JobQueue(pool).list() if j.kind == "task.review"]
    assert sorted(keys) == [f"task.review:{REPO}#{coded['pr']}:{c1}",
                            f"task.review:{REPO}#{coded['pr']}:{c1}:again-1"]  # fmt: skip

    # Reviewed now: further gate checks queue nothing more.
    await delivery.pr_review(as_job("pr.review", coded["pr"], 902))
    assert len([j for j in await JobQueue(pool).list() if j.kind == "task.review"]) == 2


# ---- review findings as threads across rounds (7.3) -------------------------------------


async def test_the_reviewer_says_which_earlier_findings_are_fixed(repo: Path) -> None:
    from sf.pipelines.delivery.reviewer import (
        OpenFinding,
        PreviousStatus,
        ReviewOutput,
        render_feedback,
    )

    earlier = [OpenFinding(id=7, anchor=f"{CORE}:2", body="**blocking**: y is never used",
                           blocking=True),
               OpenFinding(id=8, anchor=f"{CORE}:9", body="**blocking**: no test",
                           blocking=True)]  # fmt: skip
    out = ReviewOutput(summary="Better.", previous=[
        PreviousStatus(id=7, status="fixed", note="y is gone"),
        PreviousStatus(id=99, status="fixed"),  # not asked about: ignored
    ])  # fmt: skip
    agent = ReviewingAgent(out)
    reviewer = Reviewer(agent, cast(dict[str, RepoMirror], {REPO: GitMirror(repo)}))
    result = await reviewer.review(
        REPO, feature=3, task=task("T1", "packages/notes-core"), spec_path="s.md",
        spec_text=spec(), branch="b", head_sha="base123456789", files=[],
        previous=earlier, answer="Removed y.",
    )  # fmt: skip
    assert result is not None
    prompt = agent.requests[0].prompt
    assert f"- [7] {CORE}:2: **blocking**: y is never used" in prompt
    assert "Coder's summary of the fix: Removed y." in prompt
    # #8 wasn't answered: nobody said it's fixed, so it still blocks.
    assert result.verdict == "request_changes" and [o.id for o in result.still_open] == [8]
    assert [p.id for p in result.previous] == [7]
    assert render_feedback(result).endswith(
        f"- Still open from an earlier round, {CORE}:9: no test"
    )


async def test_findings_stay_one_thread_across_fix_rounds(
    in_delivery: tuple[DeliveryFlow, TaskRepo, StubCoder], pool: Pool
) -> None:
    from sf.pipelines.delivery.reviewer import OpenFinding, PreviousStatus

    delivery, _, coder = in_delivery
    reviewer = StubReviewer()
    delivery.reviewer = cast(Reviewer, reviewer)
    tasks, threads = TaskStore(pool), ThreadStore(pool)
    await run_delivery(delivery, pool, "task.schedule")
    coder.results.append(done())
    await run_delivery(delivery, pool, "task.code")
    reviewer.results.append(verdict(
        Finding(path=CORE, line=2, severity="blocking", body="y is never used"),
        Finding(path=CORE, line=9, severity="blocking", body="No test for the empty case"),
    ))  # fmt: skip
    await run_delivery(delivery, pool, "task.review")
    [first, second] = await threads.threads(T1_ITEM)
    await run_delivery(delivery, pool, "pr.review")

    # Round 1's fix: y is fixed; the test is still missing, and raised again at its line.
    coder.results.append(done().model_copy(update={"summary": "Removed y."}))
    [fixed] = await run_delivery(delivery, pool, "task.code")
    c2 = fixed["commit"]
    still = OpenFinding(id=second.root.id, anchor=f"{CORE}:9",
                        body="**blocking**: No test for the empty case", blocking=True)  # fmt: skip
    reviewer.results.append(verdict(
        Finding(path=CORE, line=9, severity="blocking", body="Still no empty-case test"),
    ).model_copy(update={"previous": [
        PreviousStatus(id=first.root.id, status="fixed", note="y is gone"),
        PreviousStatus(id=second.root.id, status="open", note="no test yet"),
    ], "still_open": [still]}))  # fmt: skip
    await run_delivery(delivery, pool, "task.review")
    call = reviewer.calls[-1]
    assert [o.id for o in call["previous"]] == [first.root.id, second.root.id]
    assert call["answer"] == "Removed y."
    roots = await threads.threads(T1_ITEM)
    assert len(roots) == 2  # no near-copy
    done_thread, open_thread = roots
    assert not done_thread.open and done_thread.root.resolved_by == "code reviewer"
    assert [c.body for c in done_thread.replies] == [f"Fixed in `{c2[:7]}`: y is gone"]
    assert open_thread.open and [c.body for c in open_thread.replies] == [
        f"Still open on `{c2[:7]}`: no test yet",
        f"Still open on `{c2[:7]}`: Still no empty-case test",
    ]
    t1 = await tasks.get(REPO, 3, "T1")
    assert t1 and t1.data["review"]["blocking"] == 2

    # Round 2 and the limit: the note says what stayed open through which fixes.
    await run_delivery(delivery, pool, "pr.review")
    coder.results.append(done())
    [again] = await run_delivery(delivery, pool, "task.code")
    reviewer.results.append(verdict().model_copy(update={
        "verdict": "request_changes", "still_open": [still],
        "previous": [PreviousStatus(id=second.root.id, status="open")]}))  # fmt: skip
    await run_delivery(delivery, pool, "task.review")
    assert again["commit"]
    results = await run_delivery(delivery, pool, "pr.review")
    assert any(r.get("stalled") for r in results)
    t1 = await tasks.get(REPO, 3, "T1")
    assert t1 and len(t1.data["stuck_on"]) == 1
    assert t1.data["stuck_on"][0].startswith(f"`{CORE}:9`: No test for the empty case (raised ")
    assert t1.data["stuck_on"][0].endswith("still open after 2 fixes)")
    stop = (await notes_of(pool, "T1"))[-1].body
    assert "What the coder and the reviewer didn't settle:" in stop


async def test_a_coder_job_that_gives_up_stops_the_task_for_a_person(
    in_delivery: tuple[DeliveryFlow, TaskRepo, StubCoder], pool: Pool
) -> None:
    delivery, _, _ = in_delivery
    await run_delivery(delivery, pool, "task.schedule")
    tasks = TaskStore(pool)
    t1 = await tasks.get(REPO, 3, "T1")
    assert t1 and t1.state == T.IN_PROGRESS
    code = task_job("task.code", "T1", 77).model_copy(update={"attempts": 2})
    error = "Traceback (most recent call last):\n  ...\nGitHubError: → 403: Resource not accessible"
    await delivery.gave_up(code, error)
    t1 = await tasks.get(REPO, 3, "T1")
    assert t1 and t1.state == T.BLOCKED_HUMAN and t1.data["blocked_from"] == "ready"
    assert t1.data["blocked"] == (
        "The factory failed while working on T1 and gave up after 2 tries: "
        "`GitHubError: → 403: Resource not accessible`"
    )
    asked = (await notes_of(pool, "T1"))[-1]
    assert asked.kind == "question" and "press **Retry**" in asked.body
    await delivery.gave_up(code, error)  # already stopped: nothing more
    assert len([n for n in await notes_of(pool, "T1") if n.kind == "question"]) == 1
