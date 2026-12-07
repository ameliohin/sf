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
from sf.orchestrator.delivery import JOB_TRAILER, DeliveryFlow, TaskRunStore, delivered
from sf.orchestrator.feature import FeatureState, FeatureStore
from sf.orchestrator.planning import PlanningFlow
from sf.orchestrator.tasks import TaskState, TaskStore
from sf.pipelines.delivery.coder import Coder, CodeResult, CoderOutput, TestResult
from sf.pipelines.delivery.deploys import DeployTracker
from sf.pipelines.delivery.reviewer import Finding, Reviewer, ReviewResult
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
                   timeout_s: float = 1800, read_only: bool = False) -> ExecResult:  # fmt: skip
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
        self.ci: dict[str, list[dict[str, Any]]] = {}  # head sha → check runs
        self.named_checks: dict[tuple[str, str], dict[str, Any]] = {}  # (name, sha) → run
        self.posted: list[dict[str, Any]] = []  # reviews SF posted
        self.files = [{"filename": "packages/notes-core/src/core.py", "status": "modified",
                       "additions": 2, "deletions": 1,
                       "patch": "@@ -1,2 +1,3 @@\n x = 1\n+y = 2\n z = 3"}]  # fmt: skip

    async def get(self, url: str, **_: Any) -> Page:  # repo.gh.get for commit messages
        return Page(200, {"message": self.messages[url.rsplit("/", 1)[1]]})

    async def branch_sha(self, branch: str) -> str | None:
        return self.branches.get(branch)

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
            return await super().open_pull(**kw)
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

    async def post_review(self, number: int, *, sha: str, body: str,
                          comments: list[dict[str, Any]]) -> dict[str, Any]:  # fmt: skip
        review = {
            "id": 900 + len(self.posted),
            "user": {"login": "sf[bot]"},
            "state": "COMMENTED",
            "commit_id": sha,
            "body": body,
            "comments": comments,
        }
        self.posted.append(review)
        self.reviews_.append(review)
        return review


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
    handlers = {"task.schedule": d.schedule, "task.code": d.code, "task.review": d.review,
                "pr.review": d.pr_review, "feature.retry": d.retry,
                "task.deployments": d.deployments}  # fmt: skip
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
    assert result == {"state": "merged", "unblocked": [101], "deploy_targets": []}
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
    head = coded["commit"]
    # No reviewer agent configured here: the code gate is the humans' alone.
    assert await delivery.pr_review(review) == {
        "gate": "Approved", "waiting": "no approval of the head commit yet"
    }  # fmt: skip
    fake.reviews_.append({"id": 5, "user": {"login": "ameliohin"}, "state": "APPROVED",
                          "commit_id": head})  # fmt: skip
    assert await delivery.pr_review(review) == {
        "gate": "Approved", "merged": True, "approvers": ["ameliohin"]
    }  # fmt: skip
    assert fake.merged_via_api == [head]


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
    in_delivery: tuple[DeliveryFlow, TaskRepo, StubCoder], pool: Pool, gh: Any
) -> None:
    delivery, fake, coder = in_delivery
    reviewer = StubReviewer()
    delivery.reviewer = cast(Reviewer, reviewer)
    tasks = TaskStore(pool)
    await run_delivery(delivery, pool, "task.schedule")
    coder.results.append(done())
    [coded] = await run_delivery(delivery, pool, "task.code")
    c1 = coded["commit"]

    # The reviewer finds a bug: a review with the finding on its line, and sf/review fails.
    reviewer.results.append(verdict(
        Finding(path=CORE, line=2, severity="blocking", body="y is never used"),
        Finding(path=CORE, line=40, severity="suggestion", body="Name it better"),
    ))  # fmt: skip
    [reviewed] = await run_delivery(delivery, pool, "task.review")
    assert reviewed["verdict"] == "request_changes" and reviewer.calls[0]["head_sha"] == c1
    [posted] = fake.posted
    assert posted["commit_id"] == c1 and "1 blocking issue**" in posted["body"]
    assert "`packages/notes-core/src/core.py:40`: Name it better" in posted["body"]
    assert posted["comments"] == [{"path": CORE, "line": 2, "side": "RIGHT",
                                   "body": "**blocking**: y is never used"}]  # fmt: skip
    assert fake.named_checks[("sf/review", c1)]["conclusion"] == "failure"

    # The follow-up pr.review sends it back: round 1, with the findings as feedback.
    results = await run_delivery(delivery, pool, "pr.review")
    [back] = [r for r in results if "round" in r]  # the other queued checks find it moved
    assert all("ignored" in r for r in results if r is not back)
    assert back["round"] == 1 and back["because"] == [f"agent:{c1}"]
    t1 = await tasks.by_issue(REPO, 100)
    assert t1 and t1.state == T.IN_PROGRESS and "y is never used" in t1.data["feedback"]
    assert "Back to the coder (the code reviewer), round 1 of 3" in gh.comments[30][-1]["body"]

    coder.results.append(done())
    [fixed] = await run_delivery(delivery, pool, "task.code")
    c2 = fixed["commit"]
    assert coder.calls[-1]["ref"] == "refs/heads/sf/task-100"
    assert "y is never used" in coder.calls[-1]["feedback"]
    assert gh.comments[30][-1]["body"].startswith(f"🛠️ Pushed {c2[:7]}: Adds the filter.")

    # The reviewer is happy with c2, but CI fails on it: round 2, with the CI output.
    fake.ci[c2] = [{"id": 7, "name": "ci", "status": "completed", "conclusion": "failure"},
                   {"id": 8, "name": "sf/validate", "status": "completed",
                    "conclusion": "success"}]  # fmt: skip
    reviewer.results.append(verdict())
    await run_delivery(delivery, pool, "task.review")
    assert fake.named_checks[("sf/review", c2)]["conclusion"] == "success"
    results = await run_delivery(delivery, pool, "pr.review")
    assert [r.get("round") for r in results if "round" in r] == [2]
    t1 = await tasks.by_issue(REPO, 100)
    assert t1 and t1.state == T.IN_PROGRESS
    feedback = t1.data["feedback"]
    assert f"CI failed on commit {c2[:12]}" in feedback and "### ci (failure)" in feedback
    assert "a.py:3: E501 Line too long" in feedback and "Found 1 error." in feedback
    assert "##[group]" not in feedback and "2026-12-06T" not in feedback

    # c3 passes CI and review: the gate passes, with no human needed for this change.
    coder.results.append(done())
    [fixed] = await run_delivery(delivery, pool, "task.code")
    c3 = fixed["commit"]
    fake.ci[c3] = [{"id": 9, "name": "ci", "status": "completed", "conclusion": "success"}]
    reviewer.results.append(verdict())
    await run_delivery(delivery, pool, "task.review")
    final = (await run_delivery(delivery, pool, "pr.review"))[-1]
    assert final["gate"] == "Approved"
    assert fake.named_checks[("sf/approvals", c3)]["conclusion"] == "success"
    t1 = await tasks.by_issue(REPO, 100)
    assert t1 and t1.state == T.IN_REVIEW and t1.data["rounds"] == 2
    assert t1.cost_usd == Decimal("1.5") + Decimal("0.6")  # three coder runs, three reviews


async def test_human_change_requests_are_answered_and_the_round_limit_stops_the_loop(
    in_delivery: tuple[DeliveryFlow, TaskRepo, StubCoder], pool: Pool, gh: Any
) -> None:
    delivery, fake, coder = in_delivery
    tasks = TaskStore(pool)
    await run_delivery(delivery, pool, "task.schedule")
    coder.results.append(done())
    [coded] = await run_delivery(delivery, pool, "task.code")
    pr = coded["pr"]

    fake.head = coded["commit"]
    fake.submit(6, "CHANGES_REQUESTED", "Please use a constant.",
                [{"id": 77, "path": CORE, "line": 2, "body": "Magic number"}])  # fmt: skip
    back = await delivery.pr_review(as_job("pr.review", pr, 501))
    assert back["because"] == ["human:6"]
    t1 = await tasks.by_issue(REPO, 100)
    assert t1 and "@ameliohin requested changes:\nPlease use a constant." in t1.data["feedback"]
    assert f"- {CORE}:2: Magic number" in t1.data["feedback"]

    coder.results.append(done())
    [fixed] = await run_delivery(delivery, pool, "task.code")
    assert fake.replies[-1] == (77, f"Addressed in {fixed['commit'][:7]}.")
    assert await delivery.pr_review(as_job("pr.review", pr, 502)) != back  # handled: no repeat
    t1 = await tasks.by_issue(REPO, 100)
    assert t1 and t1.state == T.IN_REVIEW

    # The limit is reached: the factory stops and asks a human, keeping the feedback.
    await tasks.update(t1, data={"rounds": 3})
    fake.head = fixed["commit"]
    fake.submit(7, "CHANGES_REQUESTED", "Still wrong.")
    stalled = await delivery.pr_review(as_job("pr.review", pr, 503))
    assert stalled == {"stalled": True, "rounds": 3}
    t1 = await tasks.by_issue(REPO, 100)
    assert t1 and t1.state == T.IN_REVIEW and t1.data["stalled"]
    assert "Still not passing after 3 rounds" in gh.comments[pr][-1]["body"]
    assert "sf:human" in gh.labels_of(100)

    # /sf retry gives it more rounds and resends the open feedback.
    retried = await delivery.retry(as_job("feature.retry", 100, 504))
    assert retried["round"] == 1
    t1 = await tasks.by_issue(REPO, 100)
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
    in_delivery: tuple[DeliveryFlow, TaskRepo, StubCoder], pool: Pool, gh: Any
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
    fake.pulls["sf/task-100"].update(merge_commit_sha="m1", merged_at="2026-12-06T12:00:00Z")

    result = await delivery.pr_closed(merged_job(coded["pr"]))
    assert result["state"] == "merged" and result["deploy_targets"] == ["staging"]
    assert result["unblocked"] == [101]  # dependents start on merge, not on deploy
    assert "**Deploys:** `staging` ⏳" in gh.issues[100]["body"]
    [checked] = await run_delivery(delivery, pool, "task.deployments")
    assert checked == {"tasks": {"T1": {"staging": "waiting"}}}

    # A deploy from before the merge doesn't count; a later one that failed is reported once.
    deps[:0] = [deployment(2, "m2", "2026-12-06T12:05:00Z", {"state": "failure"}),
                deployment(1, "m0", "2026-12-06T11:00:00Z", {"state": "success"})]  # fmt: skip
    for jid in (1, 2):
        checked = await delivery.deployments(as_job("task.deployments", 0, jid))
        assert checked == {"tasks": {"T1": {"staging": "failure"}}}
    assert sum("❌ The deployment" in c["body"] for c in gh.comments[100]) == 1
    assert "**Deploys:** `staging` ❌" in gh.issues[100]["body"]

    # The next deploy succeeds: it carries the merge, so the task is deployed.
    url = "https://staging.example.test"
    success = {"state": "success", "environment_url": url}
    deps.insert(0, deployment(3, "m3", "2026-12-06T12:10:00Z", {"state": "inactive"}, success))
    checked = await delivery.deployments(as_job("task.deployments", 0, 3))
    assert checked == {"tasks": {"T1": {"staging": "success"}}}
    t1 = await tasks.by_issue(REPO, 100)
    assert t1 and t1.state == T.DEPLOYED and delivered(t1)
    assert gh.comments[100][-1]["body"] == f"🚀 Deployed to [staging]({url})."
    assert gh.labels_of(100) == ["sf:state/deployed", "sf:task"]
    assert f"**Deploys:** [staging]({url}) ✅" in gh.issues[100]["body"]
    assert await delivery.deployments(as_job("task.deployments", 0, 4)) == {"tasks": {}}
