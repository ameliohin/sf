"""Delivery: scheduler, path locks, coder, task PR, merge → dependents (roadmap 2.1-2.3)."""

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
from sf.github.client import Page
from sf.github.repo import FileChange, Repo
from sf.jobs.queue import JobQueue
from sf.models.config import Backend
from sf.orchestrator.delivery import JOB_TRAILER, DeliveryFlow, TaskRunStore
from sf.orchestrator.feature import FeatureState, FeatureStore
from sf.orchestrator.planning import PlanningFlow
from sf.orchestrator.tasks import TaskState, TaskStore
from sf.pipelines.delivery.coder import Coder, CodeResult, CoderOutput, TestResult
from sf.repo.paths import allowed, matches, overlap
from sf.sandbox import ExecResult, Mount
from sf.workspace import RepoMirror, Workspace
from tests.test_plan_flow import GOOD, PlanRepo, closed, task
from tests.test_plan_flow import decomposing as decomposing
from tests.test_plan_flow import gh as gh
from tests.test_plan_flow import run_jobs as run_planning_jobs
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
                   timeout_s: float = 1800) -> ExecResult:  # fmt: skip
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


class TaskRepo(PlanRepo):
    """Adds branches, API commits and task PRs to the planning fake."""

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.branches: dict[str, str] = {}
        self.messages: dict[str, str] = {}
        self.commits: list[tuple[str, dict[str, Any]]] = []
        self.pulls: dict[str, dict[str, Any]] = {}
        self.base = "/repos/o/r"
        self.gh = cast(Any, self)

    async def get(self, url: str, **_: Any) -> Page:  # repo.gh.get for commit messages
        return Page(200, {"message": self.messages[url.rsplit("/", 1)[1]]})

    async def branch_sha(self, branch: str) -> str | None:
        return self.branches.get(branch)

    async def commit_files(self, branch: str, *, parent: str, files: dict[str, Any],
                           message: str) -> str:  # fmt: skip
        sha = f"c{len(self.commits) + 1:039d}"
        self.commits.append((branch, files))
        self.branches[branch], self.messages[sha] = sha, message
        return sha

    async def find_pull(self, head: str, *, state: str = "open") -> dict[str, Any] | None:
        return self.pulls.get(head)

    async def open_pull(self, **kw: Any) -> dict[str, Any]:
        if not kw["head"].startswith("sf/task-"):
            return await super().open_pull(**kw)
        n = 30 + len(self.pulls)
        pr = {**kw, "number": n, "head": {"ref": kw["head"], "sha": "t1"},
              "node_id": f"PR_{n}", "state": "open"}  # fmt: skip
        self.pulls[kw["head"]] = pr
        return pr

    async def pull(self, number: int) -> dict[str, Any]:
        for pr in self.pulls.values():
            if pr["number"] == number:
                return pr
        return await super().pull(number)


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
    decomposing: tuple[PlanningFlow, Any, Any, Any], pool: Pool, gh: Any, repo: Path
) -> tuple[DeliveryFlow, TaskRepo, StubCoder]:
    """The plan from test_plan_flow merged: T1 (#100) ready, T2 (#101) blocked."""
    flow, _, agent, _ = decomposing
    fake = TaskRepo(repo)
    assert flow.repos is not None
    fake.__dict__.update({k: v for k, v in vars(flow.repos(REPO)).items()
                          if k not in fake.__dict__})  # fmt: skip
    flow.repos = lambda r: cast(Repo, fake)
    flow.approvals.repos = flow.repos  # type: ignore[union-attr]
    agent.plans.append(GOOD)
    await run_planning_jobs(flow, pool, "plan.draft")
    await run_planning_jobs(flow, pool, "plan.pr")
    fake.submit(9, "APPROVED")
    fake.state, fake.merged = "closed", True
    await flow.pr_closed(closed(21))
    await run_planning_jobs(flow, pool, "plan.apply")
    coder = StubCoder()
    delivery = DeliveryFlow(
        flow.store, TaskStore(pool), TaskRunStore(pool), JobQueue(pool),
        flow.issues, flow.repos, planning=flow, coder=cast(Coder, coder), max_parallel=2,
    )  # fmt: skip
    return delivery, fake, coder


async def run_delivery(d: DeliveryFlow, pool: Pool, kind: str) -> list[dict[str, Any]]:
    queue, results = JobQueue(pool), []
    handlers = {"task.schedule": d.schedule, "task.code": d.code}
    while claimed := await queue.claim("w", kinds=[kind]):
        results.append(await handlers[kind](claimed))
        await queue.complete(claimed, "w", results[-1])
    return results


def merged_job(pr: int) -> Any:
    return closed(pr)


async def test_task_goes_from_ready_to_merged_and_unblocks_its_dependent(
    in_delivery: tuple[DeliveryFlow, TaskRepo, StubCoder], pool: Pool, gh: Any
) -> None:
    delivery, fake, coder = in_delivery
    tasks = TaskStore(pool)
    assert "Ready tasks start automatically" in gh.comments[3][-1]["body"]

    # The plan's apply queued a schedule: T1 starts, T2 waits for it.
    [scheduled] = await run_delivery(delivery, pool, "task.schedule")
    assert scheduled == {"started": [100], "waiting": {}}
    t1 = await tasks.by_issue(REPO, 100)
    assert t1 and t1.state == T.IN_PROGRESS and t1.attempts == 1
    assert gh.labels_of(100) == ["sf:state/in_progress", "sf:task"]

    # The coder's change becomes an API commit on sf/task-100 and a PR.
    coder.results.append(done())
    [coded] = await run_delivery(delivery, pool, "task.code")
    assert coded["state"] == "in_review" and coded["pr"] == 30
    [(branch, files)] = fake.commits
    assert branch == "sf/task-100" and list(files) == ["packages/notes-core/src/core.py"]
    message = fake.messages[coded["commit"]]
    assert (
        message.startswith("Filter by all tags\n\nAdds the filter.")
        and f"{JOB_TRAILER}:" in message
    )
    pr = fake.pulls["sf/task-100"]
    assert pr["body"].startswith("Closes #100 · Part of #3 · Plan key T1")
    assert pr["title"] == "Filter by all tags in the core (#3 T1)"
    assert coder.calls[0]["task"].key == "T1" and "### AC-1" in coder.calls[0]["spec_text"]
    t1 = await tasks.by_issue(REPO, 100)
    assert t1 and t1.pr == 30 and t1.cost_usd == Decimal("0.5")
    assert "**PR:** #30" in gh.issues[100]["body"]
    assert any("Implemented in #30" in c["body"] for c in gh.comments[100])
    assert "in review: #100" in gh.issues[3]["body"]

    # Merged: T1 done, T2 ready and scheduled next.
    result = await delivery.pr_closed(merged_job(30))
    assert result == {"state": "merged", "unblocked": [101]}
    assert gh.labels_of(101) == ["sf:state/ready", "sf:task"]
    [scheduled] = await run_delivery(delivery, pool, "task.schedule")
    assert scheduled["started"] == [101]

    coder.results.append(done({"apps/notes-cli/src/cli.py": FileChange(b"y\n")}))
    [coded] = await run_delivery(delivery, pool, "task.code")
    assert (await delivery.pr_closed(merged_job(coded["pr"])))["state"] == "merged"
    feature = await FeatureStore(pool).get(REPO, 3)
    assert feature and feature.state == FeatureState.VERIFYING  # every task merged
    assert "2/2 done" in gh.issues[3]["body"]


async def test_a_retried_job_reuses_its_commit(
    in_delivery: tuple[DeliveryFlow, TaskRepo, StubCoder], pool: Pool
) -> None:
    delivery, fake, coder = in_delivery
    await run_delivery(delivery, pool, "task.schedule")
    claimed = await JobQueue(pool).claim("w", kinds=["task.code"])
    assert claimed is not None
    # The first attempt committed, then died before opening the PR.
    fake.branches["sf/task-100"] = "c" * 40
    fake.messages["c" * 40] = f"Filter\n\n{JOB_TRAILER}: {claimed.id}"
    async with pool.connection() as conn:
        await conn.execute(
            "INSERT INTO task_runs (repo, feature, key, job_id, status, summary, base_sha,"
            " commit_sha, attempts) VALUES (%s, 3, 'T1', %s, 'done', 'Did it.', 'b', %s, 1)",
            (REPO, claimed.id, "c" * 40),
        )
    result = await delivery.code(claimed)
    assert result["commit"] == "c" * 40 and coder.calls == [] and fake.commits == []
    assert "> Did it." in fake.pulls["sf/task-100"]["body"]


async def test_path_locks_and_blocked_tasks(
    in_delivery: tuple[DeliveryFlow, TaskRepo, StubCoder], pool: Pool, gh: Any
) -> None:
    delivery, _, coder = in_delivery
    tasks = TaskStore(pool)
    t2 = await tasks.by_issue(REPO, 101)
    assert t2 is not None
    await tasks.move(t2, T.READY)  # pretend T2 didn't depend on T1
    await delivery._planned(t2)  # pyright: ignore[reportPrivateUsage]
    delivery._plans[(REPO, 3, "1")].tasks[1].touches = ["packages/notes-core/src/**"]
    [scheduled] = await run_delivery(delivery, pool, "task.schedule")
    assert scheduled == {"started": [100], "waiting": {"T2": "paths locked by T1"}}

    # The coder gives up: the task waits for a human, and /sf retry brings it back.
    coder.results.append(done().model_copy(update={"status": "failed", "files": {},
                                                   "problems": ["the tests failed"]}))  # fmt: skip
    [result] = await run_delivery(delivery, pool, "task.code")
    assert result["state"] == "blocked_human"
    assert gh.labels_of(100) == ["sf:human", "sf:state/blocked_human", "sf:task"]
    assert "comment `/sf retry`" in gh.comments[100][-1]["body"]
    retried = await delivery.retry(job("feature.retry", 100))
    assert retried == {"state": "ready"}


async def test_task_prs_merge_on_approval(
    in_delivery: tuple[DeliveryFlow, TaskRepo, StubCoder], pool: Pool
) -> None:
    delivery, fake, coder = in_delivery
    await run_delivery(delivery, pool, "task.schedule")
    coder.results.append(done())
    [coded] = await run_delivery(delivery, pool, "task.code")
    assert fake.auto_merge_enabled >= 1  # armed when the PR opened
    t1 = await TaskStore(pool).by_issue(REPO, 100)
    assert t1 and t1.data["auto_merge"] == "enabled"

    # Closed and reopened: GitHub turned auto-merge off, and the PR is already mergeable.
    fake.disabled_by = "orgmeliohin-software-factory[bot]"
    fake.enable_error = "Pull request Pull request is in clean status"
    review = job("pr.review", coded["pr"])
    assert await delivery.pr_review(review) == {"waiting": "no approval of the head commit yet"}
    fake.reviews_.append({"id": 5, "user": {"login": "ameliohin"}, "state": "APPROVED",
                          "commit_id": "t1"})  # fmt: skip
    assert await delivery.pr_review(review) == {"merged": True, "approvers": ["ameliohin"]}
    assert fake.merged_via_api == ["t1"]
