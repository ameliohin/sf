"""Feature verification (roadmap 4.3): each AC's tests found by their `covers:` markers and
run on main; an AC without tests judged by the verifier agent; done, or a person decides."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

from sf.agents.base import AgentRequest, AgentResult, ToolPolicy, Usage
from sf.db import Pool
from sf.jobs.queue import JobQueue
from sf.models.config import AgentRole, Backend
from sf.orchestrator.feature import FeatureState, FeatureStore
from sf.orchestrator.notes import NoteStore
from sf.orchestrator.planning import PlanningFlow
from sf.pipelines.delivery.verifier import (
    Judgement,
    VerificationStore,
    Verifier,
    VerifierOutput,
    find_markers,
    followups,
)
from sf.sandbox import ExecResult, Mount
from sf.workspace import RepoMirror, Workspace
from tests.db_fixtures import new_feature
from tests.test_feature_actions import act, as_user, jobs, put
from tests.test_repos import ui
from tests.test_spec_writer import repo as repo
from tests.test_spec_writer import spec, write

S = FeatureState
REPO = "o/r"
ACS = (
    "### AC-1: Filter by two tags\nGiven notes tagged a and b\nWhen I list with both\n"
    "Then only notes with both tags are listed\n\n"
    "### AC-2: No match\nGiven no note has both tags\nWhen I list with both\n"
    "Then the list is empty\n\n"
    "### AC-3: Help text\nGiven the CLI\nWhen I run --help\nThen --tag is documented\n"
)
SPEC = spec(feature=3, acs=ACS)
TESTS = """\
import pytest


# covers: F-3/AC-1
def test_two_tags():
    pass


@pytest.mark.slow
# covers: F-3/AC-1, F-3/AC-2 and F-9/AC-1
async def test_both(tmp_path):
    pass


class TestEmpty:
    def test_nothing(self):
        # covers: f-3/ac-2
        assert True
"""


def test_markers_name_the_tests_that_cover_each_ac(tmp_path: Path) -> None:
    write(tmp_path, "apps/notes-cli/tests/test_list.py", TESTS)
    write(tmp_path, "packages/notes-core/tests/test_whole.py", "# covers: F-3/AC-3\n\nx = 1\n")
    write(tmp_path, ".venv/lib/test_x.py", "# covers: F-3/AC-1\ndef test_x(): pass\n")
    write(tmp_path, "notes.md", "covers: F-3/AC-1\n")  # not Python: not a test
    found = find_markers(tmp_path, 3)
    f = "apps/notes-cli/tests/test_list.py"
    assert found == {
        "AC-1": [f"{f}::test_both", f"{f}::test_two_tags"],
        "AC-2": [f"{f}::TestEmpty::test_nothing", f"{f}::test_both"],
        "AC-3": ["packages/notes-core/tests/test_whole.py"],  # no test function: the file
    }
    assert find_markers(tmp_path, 9) == {"AC-1": [f"{f}::test_both"]}


class Main:
    def __init__(self, root: Path) -> None:
        self.root = root

    @contextlib.asynccontextmanager
    async def checkout(self, ref: str = "main", *, fetch: bool = True) -> AsyncIterator[Workspace]:
        yield Workspace(path=self.root, sha="main123456789", mirror=self.root)


class SandboxTests:
    """The sandbox: a test command passes unless it names a failing test."""

    isolated = True

    def __init__(self, failing: str = "") -> None:
        self.failing = failing
        self.commands: list[list[str]] = []

    async def exec(self, argv: list[str], *, workdir: Path, stdin: bytes | None = None,
                   env: dict[str, str] | None = None, mounts: list[Mount] | None = None,
                   timeout_s: float = 1800, read_only: bool = False,
                   stdout_path: Path | None = None) -> ExecResult:  # fmt: skip
        self.commands.append(argv)
        if self.failing and any(self.failing in a for a in argv):
            return ExecResult(1, f"FAILED {self.failing} - assert 2 == 1".encode(), b"")
        return ExecResult(0, b"2 passed", b"")


class Judge:
    name = Backend.CLAUDE

    def __init__(self, **met: bool) -> None:
        self.met = met
        self.requests: list[AgentRequest] = []

    async def run(self, request: AgentRequest) -> AgentResult:
        self.requests.append(request)
        acs = [Judgement(id=k.replace("_", "-"), met=v, evidence=f"see cli.py for {k}")
               for k, v in self.met.items()]  # fmt: skip
        return AgentResult(backend=self.name, output=VerifierOutput(acs=acs), changed_files=[],
                           usage=Usage(cost_usd=0.3))  # fmt: skip


def verifier(pool: Pool, root: Path, tests: SandboxTests, judge: Judge) -> Verifier:
    return Verifier(judge, cast(dict[str, RepoMirror], {REPO: Main(root)}), tests,
                    VerificationStore(pool))  # fmt: skip


async def test_tests_decide_where_they_exist_and_the_agent_judges_the_rest(
    pool: Pool, repo: Path
) -> None:
    write(repo, "apps/notes-cli/tests/test_list.py", TESTS)
    tests, judge = SandboxTests(failing="TestEmpty"), Judge(AC_3=True)
    v = await verifier(pool, repo, tests, judge).verify(
        7, REPO, feature=3, spec_path="specs/3/spec.md", spec_text=SPEC
    )
    assert [(r.id, r.status) for r in v.report] == [
        ("AC-1", "passed"), ("AC-2", "failed"), ("AC-3", "judged"),
    ]  # fmt: skip
    assert not v.passed and [r.id for r in v.failing] == ["AC-2"]
    f = "apps/notes-cli/tests/test_list.py"
    assert tests.commands == [
        ["uv", "run", "pytest", f"{f}::test_both", f"{f}::test_two_tags"],
        ["uv", "run", "pytest", f"{f}::TestEmpty::test_nothing", f"{f}::test_both"],
    ]
    assert "assert 2 == 1" in v.report[1].output and v.report[0].output == ""
    (asked,) = judge.requests  # only the AC without tests
    assert asked.role == AgentRole.VERIFIER and asked.tools == ToolPolicy.READ_ONLY
    assert "### AC-3: Help text" in asked.prompt and "### AC-1" not in asked.prompt.split("~~~~")[0]
    assert (asked.repo, asked.feature) == (REPO, 3)
    assert v.cost_usd == Decimal("0.3") and v.sha == "main123456789"
    assert await VerificationStore(pool).for_job(7) == v
    assert "AC-2 (No match): its tests fail" in followups(v)


async def test_no_agent_run_when_every_ac_has_tests_and_unjudged_acs_are_unmet(
    pool: Pool, repo: Path
) -> None:
    write(
        repo,
        "apps/notes-cli/tests/test_list.py",
        TESTS + "\n# covers: F-3/AC-3\ndef test_help(): pass\n",
    )
    judge = Judge()
    v = await verifier(pool, repo, SandboxTests(), judge).verify(
        1, REPO, feature=3, spec_path="s.md", spec_text=SPEC
    )
    assert v.passed and judge.requests == [] and v.cost_usd == 0

    write(repo, "apps/notes-cli/tests/test_list.py", "x = 1\n")  # no markers at all
    v = await verifier(pool, repo, SandboxTests(), Judge(AC_1=True, AC_2=False)).verify(
        2, REPO, feature=3, spec_path="s.md", spec_text=SPEC
    )
    assert [(r.id, r.status) for r in v.report] == [
        ("AC-1", "judged"), ("AC-2", "unmet"), ("AC-3", "unmet"),
    ]  # fmt: skip
    assert v.report[2].evidence == "the verifier gave no verdict"


# ---- the flow ---------------------------------------------------------------------------


class SpecOnMain:
    async def file(self, path: str, ref: str) -> tuple[str, str] | None:
        return (SPEC, "sha") if (path, ref) == ("specs/3/spec.md", "main") else None


def flow(
    pool: Pool, repo: Path, tests: SandboxTests, judge: Judge, *, decomposer: Any = None
) -> PlanningFlow:
    return PlanningFlow(FeatureStore(pool), JobQueue(pool), NoteStore(pool),
                        repos=lambda r: SpecOnMain(),  # type: ignore[arg-type,return-value]
                        verifier=verifier(pool, repo, tests, judge),
                        decomposer=decomposer)  # fmt: skip


async def verifying(pool: Pool) -> Any:
    return await put(pool, await new_feature(pool, 3, repo=REPO), S.VERIFYING,
                     spec_draft={"path": "specs/3/spec.md"})  # fmt: skip


async def test_every_ac_met_makes_the_feature_done(pool: Pool, repo: Path) -> None:
    write(repo, "apps/notes-cli/tests/test_list.py", TESTS)
    planning = flow(pool, repo, SandboxTests(), Judge(AC_3=True))
    feature = await verifying(pool)
    await planning.advance(feature)
    assert [k for k, _ in await jobs(pool)] == ["feature.verify"]

    result = await planning.verify(act("feature.verify", 3, repo=REPO))
    assert result["state"] == "done" and result["passed"]
    done = await FeatureStore(pool).get(REPO, 3)
    assert done and done.cost_usd == Decimal("0.3")
    history = await FeatureStore(pool).history(REPO, 3)
    assert history[-1].reason == "verified: all 3 acceptance criteria met (1 judged without tests)"
    (note,) = await NoteStore(pool).for_feature(REPO, 3)
    assert note.kind == "success" and "| AC-3 | Help text | ✅ judged met |" in note.body


async def test_a_failed_verification_waits_for_a_person_then_plans_follow_ups(
    pool: Pool, repo: Path
) -> None:
    write(repo, "apps/notes-cli/tests/test_list.py", TESTS)
    planning = flow(pool, repo, SandboxTests(failing="TestEmpty"), Judge(AC_3=False))
    await verifying(pool)
    result = await planning.verify(act("feature.verify", 3, repo=REPO))
    assert result["state"] == "blocked_human" and not result["passed"]
    blocked = await FeatureStore(pool).get(REPO, 3)
    assert blocked and blocked.blocked_from == S.VERIFYING
    history = await FeatureStore(pool).history(REPO, 3)
    assert history[-1].reason == "verification: AC-2 tests fail, AC-3 not met"
    (note,) = await NoteStore(pool).for_feature(REPO, 3)
    assert note.kind == "warning" and "**Plan follow-ups**" in note.body

    async with ui(pool, [REPO]) as client:
        await as_user(pool, client, "alexander", admin=True)
        page = (await client.get("/features/3")).text
        assert "Verification" in page and "tests fail" in page and "judged met" not in page
        assert "Plan follow-ups…" in page and "AC-3 (Help text): no test covers it" in page

    reason = "Add the help text and a test for it."
    replanned = await planning.replan(act("feature.replan", 3, repo=REPO, reason=reason))
    assert replanned["state"] == "decomposing"
    feature = await FeatureStore(pool).get(REPO, 3)
    assert feature and feature.data["replan"]["reason"] == reason


async def test_a_failed_verification_plans_follow_ups_by_itself_a_few_times(
    pool: Pool, repo: Path
) -> None:
    """With a decomposer, a failed verification starts a follow-up plan revision itself
    (it still goes to the plan gate), up to `limits.max_followup_rounds` (2 by default)."""
    write(repo, "apps/notes-cli/tests/test_list.py", TESTS)
    planning = flow(pool, repo, SandboxTests(failing="TestEmpty"), Judge(AC_3=False),
                    decomposer=object())  # fmt: skip
    await verifying(pool)
    result = await planning.verify(act("feature.verify", 3, repo=REPO))
    assert result["state"] == "decomposing" and not result["passed"]
    feature = await FeatureStore(pool).get(REPO, 3)
    assert feature and feature.data["followup_rounds"] == 1
    replan = feature.data["replan"]
    assert replan["auto"] and replan["by"] is None
    assert "- AC-2 (No match): its tests fail" in replan["reason"]
    history = await FeatureStore(pool).history(REPO, 3)
    assert history[-1].reason == "verification: AC-2, AC-3 not met; planning follow-ups"
    (note,) = await NoteStore(pool).for_feature(REPO, 3)
    assert "Planning follow-up tasks for what is missing (round 1 of 2)" in note.body
    assert [k for k, _ in await jobs(pool)] == ["plan.draft"]

    # Out of rounds: a person decides, as without a decomposer.
    await put(pool, feature, S.VERIFYING, followup_rounds=2)
    result = await planning.verify(act("feature.verify", 3, repo=REPO))
    assert result["state"] == "blocked_human"
    note = (await NoteStore(pool).for_feature(REPO, 3))[-1]
    assert (
        "already planned 2 rounds of follow-ups" in note.body and "**Plan follow-ups**" in note.body
    )


class BrokenSandbox(SandboxTests):
    """The install fails before the tests run (no network): uv exits with 2."""

    async def exec(self, argv: list[str], *, workdir: Path, stdin: bytes | None = None,
                   env: dict[str, str] | None = None, mounts: list[Mount] | None = None,
                   timeout_s: float = 1800, read_only: bool = False,
                   stdout_path: Path | None = None) -> ExecResult:  # fmt: skip
        self.commands.append(argv)
        return ExecResult(2, b"", b"error: Failed to download `sentry-sdk==3.0.2`\n dns error")


async def test_tests_that_could_not_run_are_tried_again_never_followed_up(
    pool: Pool, repo: Path
) -> None:
    write(repo, "apps/notes-cli/tests/test_list.py", TESTS)
    planning = flow(pool, repo, BrokenSandbox(), Judge(AC_3=True), decomposer=object())
    await verifying(pool)

    result = await planning.verify(act("feature.verify", 3, repo=REPO).model_copy(update={"id": 1}))
    assert result["again"] == 1 and result["state"] == "verifying"
    v = await VerificationStore(pool).for_job(1)
    assert v and [(r.id, r.status) for r in v.report] == [
        ("AC-1", "error"), ("AC-2", "error"), ("AC-3", "judged"),
    ]  # fmt: skip
    [(kind, payload)] = await jobs(pool)  # again later, not plan.draft
    assert kind == "feature.verify" and payload == {"repo": REPO, "number": 3}
    note = (await NoteStore(pool).for_feature(REPO, 3))[-1]
    assert "couldn't run (exit code 2)" in note.body and "retry 1 of 2" in note.body

    await planning.verify(act("feature.verify", 3, repo=REPO).model_copy(update={"id": 2}))
    result = await planning.verify(act("feature.verify", 3, repo=REPO).model_copy(update={"id": 3}))
    assert result["state"] == "blocked_human"
    feature = await FeatureStore(pool).get(REPO, 3)
    assert feature and feature.blocked_from == S.VERIFYING
    assert feature.data["verify_retries"] == 0 and "followup_rounds" not in feature.data
    history = await FeatureStore(pool).history(REPO, 3)
    assert history[-1].reason == "verification: the tests of AC-1, AC-2 couldn't run"
    note = (await NoteStore(pool).for_feature(REPO, 3))[-1]
    assert "⚠️ tests couldn't run" in note.body and "no follow-ups are planned" in note.body
    assert "dns error" in note.body
