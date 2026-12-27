"""Newer features supersede older ones (ARCHITECTURE.md §5.7): an earlier feature's
acceptance criterion that a new one contradicts is updated, flagged and reviewed, not a
reason to stop."""

from __future__ import annotations

import contextlib
import subprocess
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast

from sf.agents.base import AgentRequest, AgentResult, Usage
from sf.db import Pool
from sf.models.config import Backend
from sf.models.plan import TaskPlan
from sf.models.spec import parse_spec
from sf.orchestrator.delivery import DeliveryFlow
from sf.orchestrator.tasks import TaskState as T
from sf.orchestrator.tasks import TaskStore
from sf.pipelines.delivery.coder import Coder, CoderOutput
from sf.pipelines.delivery.reviewer import Reviewer, ReviewOutput
from sf.pipelines.planning.spec_validation import validate_spec
from sf.supersede import (
    Impact,
    Supersession,
    add_tests_to_plan,
    breaking,
    check_reported,
    covering_files,
    gate_reasons,
    marker_refs,
    merge,
    planned,
    withdraw,
)
from sf.workspace import RepoMirror, Workspace
from tests.test_delivery import (
    GitMirror,
    ReviewingAgent,
    ScriptedTests,
    StubCoder,
    StubReviewer,
    TaskRepo,
    as_job,
    decide,
    done,
    notes_of,
    run_delivery,
    verdict,
)
from tests.test_delivery import in_delivery as in_delivery
from tests.test_feature_actions import as_user
from tests.test_plan_flow import decomposing as decomposing
from tests.test_plan_flow import task
from tests.test_planning import REPO
from tests.test_repos import ui
from tests.test_spec_writer import repo as repo
from tests.test_spec_writer import spec

OLD_TEST = "apps/notes-cli/tests/test_old.py"
CORE = "packages/notes-core/src/core.py"


def with_supersedes(lines: str, *, feature: int = 3) -> str:
    return spec(feature=feature).replace("## Behavior", f"## Supersedes\n{lines}\n## Behavior")


# ---- the spec and the plan --------------------------------------------------------------


def test_the_spec_lists_what_it_supersedes_and_validation_checks_it() -> None:
    s = parse_spec(with_supersedes(
        "- F-2/AC-3 by AC-1: listing now combines tags\n"
        "- F-1/ac-2, by AC-1 — old flag goes\n"
    ))  # fmt: skip
    found, issues = planned(s)
    assert issues == []
    assert found == [
        Supersession(earlier="F-2/AC-3", by="F-3/AC-1", why="listing now combines tags"),
        Supersession(earlier="F-1/AC-2", by="F-3/AC-1", why="old flag goes"),
    ]
    assert planned(parse_spec(spec()))[0] == []  # no section: nothing superseded

    bad = parse_spec(with_supersedes(
        "- F-2/AC-3 replaced\n- F-5/AC-1 by AC-1: later feature\n- F-2/AC-1 by AC-9: nope\n"
    ))  # fmt: skip
    messages = [i.message for i in validate_spec(bad) if i.code == "spec.supersedes"]
    assert len(messages) == 3
    assert "write each as" in messages[0] and "isn't older than F-3" in messages[1]
    assert "AC-9 isn't an acceptance criterion" in messages[2]


def test_the_plan_adds_the_old_tests_to_the_task_that_builds_the_new_criterion(
    tmp_path: Path,
) -> None:
    (tmp_path / "apps/notes-cli/tests").mkdir(parents=True)
    (tmp_path / OLD_TEST).write_text("# covers: F-2/AC-3\ndef test_x():\n    pass\n")
    (tmp_path / "apps/notes-cli/tests/test_other.py").write_text("# covers: F-2/AC-4\n")
    (tmp_path / ".venv/lib").mkdir(parents=True)
    (tmp_path / ".venv/lib/x.py").write_text("# covers: F-2/AC-3\n")
    tests = covering_files(tmp_path, ["F-2/AC-3"])
    assert tests == {"F-2/AC-3": [OLD_TEST]}
    assert marker_refs("# covers: F-2/AC-3, f-3/ac-1\nx = 1  # F-9/AC-9") == {
        "F-2/AC-3", "F-3/AC-1"}  # fmt: skip

    plan = TaskPlan(feature=3, title="t", spec_version=1, spec_sha="abc1234", revision=1, tasks=[
        task("T1", "packages/notes-core"),
        task("T2", "apps/notes-cli", implements=["AC-2"]),
    ])  # fmt: skip
    sups = [Supersession(earlier="F-2/AC-3", by="F-3/AC-1")]
    added = add_tests_to_plan(plan, sups, tests)
    assert added.tasks[0].touches == ["packages/notes-core/src/**", OLD_TEST]
    assert added.tasks[1].touches == ["apps/notes-cli/src/**"]  # builds another criterion
    assert add_tests_to_plan(added, sups, tests) == added  # covered already: added once


# ---- what the coder reports -------------------------------------------------------------


def test_a_file_outside_the_paths_is_accepted_only_as_a_superseded_criterions_test() -> None:
    old = "# covers: F-2/AC-3\ndef test_x(): ...\n"
    reported = [Supersession(earlier="f-2/ac-3", by="AC-1", why="paths change",
                             files=[OLD_TEST, OLD_TEST])]  # fmt: skip
    accepted, problems = check_reported(
        reported, feature=3, acs={"AC-1"}, outside=[OLD_TEST], before={OLD_TEST: old}
    )
    assert problems == [] and accepted == [
        Supersession(earlier="F-2/AC-3", by="F-3/AC-1", why="paths change", files=[OLD_TEST])
    ]
    _, problems = check_reported([], feature=3, acs={"AC-1"}, outside=["README.md"],
                                 before={"README.md": "x"})  # fmt: skip
    assert "outside the task's allowed paths" in problems[0] and "supersedes" in problems[0]
    _, problems = check_reported(reported, feature=3, acs={"AC-1"}, outside=[OLD_TEST],
                                 before={OLD_TEST: "def test_x(): ...\n"})  # fmt: skip
    assert "had no `covers:` marker naming F-2/AC-3" in problems[0]
    own = [Supersession(earlier="F-3/AC-1", by="F-3/AC-1")]
    assert "this feature's own criteria" in check_reported(
        own, feature=3, acs={"AC-1"}, outside=[], before={})[1][0]  # fmt: skip
    wrong = [Supersession(earlier="F-2/AC-3", by="F-3/AC-7")]
    assert "one of this spec's" in check_reported(
        wrong, feature=3, acs={"AC-1"}, outside=[], before={})[1][0]  # fmt: skip

    merged = merge([{"earlier": "F-2/AC-3", "by": "F-3/AC-1", "why": "a", "files": ["x.py"]}],
                   [Supersession(earlier="F-2/AC-3", by="F-3/AC-1", files=["y.py"])])  # fmt: skip
    assert merged == [{"earlier": "F-2/AC-3", "by": "F-3/AC-1", "why": "a",
                       "files": ["x.py", "y.py"]}]  # fmt: skip


class Superseding:
    """The coder agent: changes the core and an earlier feature's test, then reports it."""

    name = Backend.CLAUDE

    def __init__(self, *runs: tuple[Any, ...]) -> None:
        self.runs = list(runs)
        self.requests: list[AgentRequest] = []

    async def run(self, request: AgentRequest) -> AgentResult:
        self.requests.append(request)
        edits, sups, *rest = self.runs.pop(0)
        withdrawn: list[str] = rest[0] if rest else []
        for path, text in edits.items():
            (request.workdir / path).parent.mkdir(parents=True, exist_ok=True)
            (request.workdir / path).write_text(text)
        return AgentResult(backend=self.name, changed_files=[], usage=Usage(cost_usd=0.1),
                           output=CoderOutput(status="done", summary="s", commit_message="m",
                                              supersedes=sups, withdrawn=withdrawn))  # fmt: skip


class HeadMirror:
    """A checkout of the repo as it is, at its real HEAD."""

    def __init__(self, root: Path) -> None:
        self.root = root

    @contextlib.asynccontextmanager
    async def checkout(self, ref: str = "main", *, fetch: bool = True) -> AsyncIterator[Workspace]:
        sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.root, check=True,
                             capture_output=True, text=True).stdout.strip()  # fmt: skip
        yield Workspace(path=self.root, sha=sha, mirror=self.root)


async def test_the_coder_updates_an_earlier_features_test_instead_of_stopping(repo: Path) -> None:
    (repo / OLD_TEST).parent.mkdir(parents=True, exist_ok=True)
    (repo / OLD_TEST).write_text("# covers: F-2/AC-3\ndef test_old():\n    assert True\n")
    (repo / "apps/notes-cli/tests/test_plain.py").write_text("def test_plain(): ...\n")
    for cmd in (["init", "-q"], ["add", "-A"], ["-c", "user.email=t@t", "-c", "user.name=t",
                                                "commit", "-qm", "init"]):  # fmt: skip
        subprocess.run(["git", *cmd], cwd=repo, check=True)
    new_test = "# covers: F-2/AC-3, F-3/AC-1\ndef test_old():\n    assert 1\n"
    sup = Supersession(earlier="F-2/AC-3", by="AC-1", why="tags combine",
                       files=[OLD_TEST, "apps/notes-cli/tests/test_plain.py"])  # fmt: skip
    agent = Superseding(
        ({CORE: "x = 1\n", OLD_TEST: new_test}, []),  # not reported: sent back
        ({"apps/notes-cli/tests/test_plain.py": "def test_plain(): 1\n"}, [sup]),  # no marker
        ({"apps/notes-cli/tests/test_plain.py": "def test_plain(): ...\n"}, [sup]),  # reverted
    )
    coder = Coder(agent, cast(dict[str, RepoMirror], {REPO: HeadMirror(repo)}), ScriptedTests(0))
    result = await coder.run(REPO, feature=3, task=task("T1", "packages/notes-core"),
                             spec_path="s.md", spec_text=spec())  # fmt: skip

    assert result.status == "done" and result.attempts == 3
    assert "`apps/notes-cli/tests/test_old.py` is outside" in result.problems[0]
    assert "had no `covers:` marker naming F-2/AC-3" in result.problems[1]
    assert sorted(result.files) == [OLD_TEST, CORE]
    assert result.supersedes == [Supersession(earlier="F-2/AC-3", by="F-3/AC-1",
                                              why="tags combine", files=[OLD_TEST])]  # fmt: skip
    prompt = agent.requests[0].prompt
    assert "A newer feature wins over older ones" in prompt
    assert "An earlier feature's criterion is never a reason to stop" in prompt


def test_a_withdrawn_supersession_is_dropped_and_recorded_ones_still_cover_files() -> None:
    old = [{"earlier": "F-2/AC-3", "by": "F-3/AC-1", "files": ["a.py"]},
           {"earlier": "F-1/AC-5", "by": "F-3/AC-1", "files": ["a.py"]}]  # fmt: skip
    kept, removed = withdraw(old, ["f-1/ac-5 "])
    assert kept == old[:1] and removed == old[1:]
    # A fix round touches a.py again without reporting it twice: the recorded one covers it.
    recorded = [Supersession.model_validate(old[0])]
    accepted, problems = check_reported([], feature=3, acs={"AC-1"}, outside=["a.py"],
                                        before={"a.py": "# covers: F-2/AC-3\n"},
                                        recorded=recorded)  # fmt: skip
    assert accepted == [] and problems == []


async def test_the_coder_withdraws_a_supersession_review_found_not_real(repo: Path) -> None:
    """A fix round (7.4): the coder sees what is recorded, withdraws one, and must put back
    a file only that one allowed it to change."""
    (repo / OLD_TEST).parent.mkdir(parents=True, exist_ok=True)
    original = "# covers: F-2/AC-3\ndef test_old():\n    assert True\n"
    (repo / OLD_TEST).write_text(original)
    git = ["-c", "user.email=t@t", "-c", "user.name=t"]
    for cmd in (["init", "-q"], ["add", "-A"], [*git, "commit", "-qm", "main"],
                ["update-ref", "refs/remotes/origin/main", "HEAD"]):  # fmt: skip
        subprocess.run(["git", *cmd], cwd=repo, check=True)
    # The task's branch: its first round changed the earlier test and reported it.
    (repo / OLD_TEST).write_text("# covers: F-2/AC-3, F-3/AC-1\ndef test_old():\n    assert 1\n")
    for cmd in (["add", "-A"], [*git, "commit", "-qm", "round 1"]):
        subprocess.run(["git", *cmd], cwd=repo, check=True)
    recorded = [Supersession(earlier="F-2/AC-3", by="F-3/AC-1", why="x", files=[OLD_TEST])]
    agent = Superseding(
        ({CORE: "x = 2\n"}, [], ["F-9/AC-9"]),  # not recorded
        ({CORE: "x = 3\n"}, [], ["F-2/AC-3"]),  # withdrawn, the test still changed
        ({OLD_TEST: original}, [], ["F-2/AC-3"]),  # restored
    )
    coder = Coder(agent, cast(dict[str, RepoMirror], {REPO: HeadMirror(repo)}), ScriptedTests(0))
    result = await coder.run(REPO, feature=3, task=task("T1", "packages/notes-core"),
                             spec_path="s.md", spec_text=spec(), feedback="Not real.",
                             recorded=recorded)  # fmt: skip
    assert result.status == "done" and result.attempts == 3, result.problems
    assert result.problems[0].startswith("withdrawn: F-9/AC-9 isn't recorded")
    assert (
        f"`{OLD_TEST}` is outside the task's allowed paths and only the withdrawn"
        in (result.problems[1])
    )
    assert result.withdrawn == ["F-2/AC-3"] and result.supersedes == []
    prompt = agent.requests[0].prompt
    assert f"- F-2/AC-3 by F-3/AC-1: x (`{OLD_TEST}`)" in prompt
    assert "list its earlier criterion under `withdrawn`" in prompt


# ---- the flow and the screens -----------------------------------------------------------


async def test_a_supersession_is_flagged_on_the_pr_the_feature_and_to_the_reviewer(
    in_delivery: tuple[DeliveryFlow, TaskRepo, StubCoder], pool: Pool, tmp_path: Path
) -> None:
    delivery, fake, coder = in_delivery
    await run_delivery(delivery, pool, "task.schedule")
    result = done().model_copy(update={"supersedes": [Supersession(
        earlier="F-2/AC-3", by="F-3/AC-1", why="tags combine", files=[OLD_TEST])]})  # fmt: skip
    coder.results.append(result)
    [coded] = await run_delivery(delivery, pool, "task.code")
    body = fake.pulls["sf/task-3-t1"]["body"]
    assert "the tests of superseded criteria" in body
    assert f"- F-2/AC-3 (by F-3/AC-1): tags combine (`{OLD_TEST}`)" in body
    t1 = await TaskStore(pool).get(REPO, 3, "T1")
    assert t1 and t1.data["supersedes"] == [
        {"earlier": "F-2/AC-3", "by": "F-3/AC-1", "why": "tags combine", "files": [OLD_TEST]}
    ]
    flagged = [n for n in await notes_of(pool, "T1") if "supersedes" in n.body]
    assert len(flagged) == 1 and flagged[0].kind == "info"
    assert "**F-2/AC-3** by F-3/AC-1: tags combine" in flagged[0].body

    assert coded["state"] == "in_review"

    agent = ReviewingAgent(ReviewOutput(summary="Fine.", findings=[]))
    reviewer = Reviewer(agent, cast(dict[str, RepoMirror], {REPO: GitMirror(tmp_path)}))
    kw: dict[str, Any] = {"feature": 3, "task": task("T1", "packages/notes-core"),
                          "spec_path": "s.md", "spec_text": spec(), "branch": "b",
                          "head_sha": "base123456789", "files": []}  # fmt: skip
    await reviewer.review(REPO, **kw)
    assert "may be superseded" in agent.requests[0].prompt
    assert "The coder reports" not in agent.requests[0].prompt  # nothing reported
    sups = [Supersession.model_validate(s) for s in t1.data["supersedes"]]
    await reviewer.review(REPO, supersedes=sups, **kw)
    prompt = agent.requests[1].prompt
    assert f"- F-2/AC-3 by F-3/AC-1: tags combine ({OLD_TEST})" in prompt
    assert "not weakened or deleted" in prompt

    async with ui(pool, [REPO]) as client:
        await as_user(pool, client, "reviewer2", admin=True)
        feature = (await client.get("/features/3")).text
        assert "Supersedes earlier criteria" in feature and "<strong>F-2/AC-3</strong>" in feature
        assert 'href="/features/3/tasks/T1" class="id">T1</a>' in feature
        page = (await client.get("/features/3/tasks/T1")).text
        assert "Supersedes earlier criteria" in page and f"<code>{OLD_TEST}</code>" in page

    # A fix round withdraws it (7.4): gone from the record and the reviewer, kept as history.
    t1 = await TaskStore(pool).get(REPO, 3, "T1")
    assert t1
    await TaskStore(pool).move(t1, T.IN_PROGRESS, data={"feedback": "F-2/AC-3 isn't real."})
    coder.results.append(done().model_copy(update={"withdrawn": ["F-2/AC-3"]}))
    await delivery.queue.enqueue("task.code", {"repo": REPO, "feature": 3, "key": "T1"},
                                 key="task.code:again")  # fmt: skip
    await run_delivery(delivery, pool, "task.code")
    assert [r.earlier for r in coder.calls[-1]["recorded"]] == ["F-2/AC-3"]
    t1 = await TaskStore(pool).get(REPO, 3, "T1")
    assert t1 and t1.data["supersedes"] == []
    [gone] = t1.data["withdrawn_supersedes"]
    assert gone["earlier"] == "F-2/AC-3" and gone["at"]
    assert any("no longer supersedes **F-2/AC-3**" in n.body for n in await notes_of(pool, "T1"))
    async with ui(pool, [REPO]) as client:
        await as_user(pool, client, "reviewer3", admin=True)
        page = (await client.get("/features/3/tasks/T1")).text
        assert "<s><strong>F-2/AC-3</strong> by F-3/AC-1</s>" in page and ">withdrawn " in page


# ---- the impact: contained ones are flagged, breaking ones need a person ----------------


def test_unrated_or_breaking_supersessions_need_a_person() -> None:
    sups = [Supersession(earlier="F-2/AC-3", by="F-3/AC-1"),
            Supersession(earlier="F-1/AC-1", by="F-3/AC-1")]  # fmt: skip
    rated = [Impact(earlier="f-2/ac-3", impact="contained", reason="only the order")]
    assert breaking(sups, rated) == [(sups[1], "the review agent didn't rate it")]
    data: dict[str, Any] = {"supersedes": [s.model_dump() for s in sups],
                            "review": {"sha": "c1", "supersessions": [
                                {"earlier": "F-2/AC-3", "impact": "contained"},
                                {"earlier": "F-1/AC-1", "impact": "breaking",
                                 "reason": "the CLI parses this output"}]}}  # fmt: skip
    assert gate_reasons(data, "c1") == [
        "F-3/AC-1 supersedes F-1/AC-1, which can break an existing feature "
        "(the CLI parses this output)"
    ]
    assert gate_reasons(data, "c2") == []  # the head isn't reviewed yet: the gate waits anyway
    assert gate_reasons({"review": data["review"]}, "c1") == []


async def test_a_breaking_supersession_waits_for_a_person_and_a_contained_one_merges(
    in_delivery: tuple[DeliveryFlow, TaskRepo, StubCoder], pool: Pool
) -> None:
    delivery, fake, coder = in_delivery
    reviewer = StubReviewer()
    delivery.reviewer = cast(Reviewer, reviewer)
    await run_delivery(delivery, pool, "task.schedule")
    sup = Supersession(earlier="F-2/AC-3", by="F-3/AC-1", why="tags combine", files=[OLD_TEST])
    coder.results.append(done().model_copy(update={"supersedes": [sup]}))
    [coded] = await run_delivery(delivery, pool, "task.code")
    c1 = coded["commit"]
    fake.ci[c1] = [{"id": 1, "name": "ci", "status": "completed", "conclusion": "success"}]

    reviewer.results.append(
        verdict().model_copy(
            update={
                "supersessions": [
                    Impact(
                        earlier="F-2/AC-3", impact="breaking", reason="the CLI reads the old format"
                    )
                ]
            }
        )
    )
    await run_delivery(delivery, pool, "task.review")
    assert [s.earlier for s in reviewer.calls[0]["supersedes"]] == ["F-2/AC-3"]
    [gate] = [r for r in await run_delivery(delivery, pool, "pr.review") if "gate" in r]
    assert not gate.get("merged") and fake.task_merges == []
    summary = fake.named_checks[("sf/gate", c1)]["summary"]
    assert "A human must review: F-3/AC-1 supersedes F-2/AC-3, which can break" in summary
    [warned] = [n for n in await notes_of(pool, "T1") if n.kind == "warning"]
    assert "**F-2/AC-3** by F-3/AC-1: the CLI reads the old format" in warned.body

    async with ui(pool, [REPO]) as client:
        await as_user(pool, client, "reviewer2", admin=True)
        page = (await client.get("/features/3/tasks/T1")).text
        assert '<span class="tag warn">can break existing features</span>' in page
        assert "Review: the CLI reads the old format" in page

    await decide(pool, c1)  # a person approves the head commit
    gate = await delivery.pr_review(as_job("pr.review", coded["pr"], 900))
    assert gate["merged"] and fake.task_merges == [c1]


async def test_a_contained_supersession_is_only_flagged(
    in_delivery: tuple[DeliveryFlow, TaskRepo, StubCoder], pool: Pool
) -> None:
    delivery, fake, coder = in_delivery
    reviewer = StubReviewer()
    delivery.reviewer = cast(Reviewer, reviewer)
    await run_delivery(delivery, pool, "task.schedule")
    sup = Supersession(earlier="F-2/AC-3", by="F-3/AC-1", files=[OLD_TEST])
    coder.results.append(done().model_copy(update={"supersedes": [sup]}))
    c1 = (await run_delivery(delivery, pool, "task.code"))[0]["commit"]
    fake.ci[c1] = [{"id": 1, "name": "ci", "status": "completed", "conclusion": "success"}]
    reviewer.results.append(
        verdict().model_copy(
            update={
                "supersessions": [
                    Impact(earlier="F-2/AC-3", impact="contained", reason="only the listing order")
                ]
            }
        )
    )
    await run_delivery(delivery, pool, "task.review")
    [gate] = [r for r in await run_delivery(delivery, pool, "pr.review") if "gate" in r]
    assert gate["merged"] and gate["approvers"] == [] and fake.task_merges == [c1]
    assert not [n for n in await notes_of(pool, "T1") if n.kind == "warning"]
