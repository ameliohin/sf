from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any, cast

import pytest

from sf.checks.validate import Validator, check_spec
from sf.db import Pool
from sf.events.models import EventKind
from sf.github.repo import Repo
from sf.jobs.queue import JobQueue
from sf.orchestrator.feature import FeatureState, FeatureStore
from sf.orchestrator.router import route
from sf.pipelines.planning.spec_writer import SpecDraftStore
from sf.workspace import RepoMirror
from tests.test_planning import REPO, FakeGitHub, event, job
from tests.test_spec_writer import ScriptedAgent, make_flow, spec
from tests.test_spec_writer import drafting as start_drafting
from tests.test_spec_writer import repo as repo

S = FeatureState
PACKAGES = {"apps/notes-cli", "packages/notes-core"}
PATH = "specs/3-tags/spec.md"


@pytest.fixture
def gh() -> FakeGitHub:
    return FakeGitHub()


# ---- the checks ------------------------------------------------------------------------


def test_check_spec_valid_and_located_problems() -> None:
    assert check_spec(PATH, spec(), known_packages=PACKAGES, previous_text=None).issues == []

    text = spec(questions="- Case-insensitive?\n").replace(
        "### AC-1: Filter by two tags\nGiven", "### AC-1: Filter by two tags\nGivn"
    )
    report = check_spec(PATH, text, known_packages=PACKAGES, previous_text=None)
    codes = [i.code for i in report.issues]
    assert codes == ["spec.ac_format", "spec.open_questions"]
    lines = text.splitlines()
    assert lines[report.lines[0] - 1].startswith("### AC-1")
    assert lines[report.lines[1] - 1] == "## Open questions"


def test_check_spec_path_feature_and_stable_ids() -> None:
    report = check_spec("specs/Tags/spec.md", spec(), known_packages=PACKAGES, previous_text=None)
    assert [i.code for i in report.issues] == ["spec.path"]
    report = check_spec("specs/4-tags/spec.md", spec(), known_packages=PACKAGES, previous_text=None)
    assert [i.code for i in report.issues] == ["spec.feature"]

    two = spec().replace(
        "## Contracts",
        "### AC-2: More\nGiven x\nWhen y\nThen z\n\n## Contracts",
    )
    dropped = spec(version=2)  # AC-2 deleted instead of struck through
    report = check_spec(PATH, dropped, known_packages=PACKAGES, previous_text=two)
    assert [(i.code, i.ref) for i in report.issues] == [("spec.ac_renumbered", "AC-2")]
    report = check_spec(PATH, dropped, known_packages=PACKAGES, previous_text="garbage")
    assert report.issues == []  # a broken base version doesn't block


def test_pr_pushes_route_to_validation_and_approvals() -> None:
    validate, review = route(
        event(EventKind.PR_SYNCHRONIZED, head_sha="abc", head_ref="b", base_ref="main").model_copy(
            update={"actor": "orgmeliohin-software-factory[bot]"}
        )
    )
    assert validate.kind == "pr.validate" and validate.key == f"pr.validate:{REPO}#7:abc"
    assert review.kind == "pr.review" and review.key == f"pr.review:{REPO}#7:abc"


# ---- validation against a real git repo ------------------------------------------------


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=cwd, check=True, capture_output=True, text=True,
    ).stdout.strip()  # fmt: skip


class FakeChecksRepo:
    def __init__(self, pr: dict[str, Any], files: list[str]) -> None:
        self.pr, self.files = pr, files
        self.runs: list[dict[str, Any]] = []

    async def pull(self, number: int) -> dict[str, Any]:
        return self.pr

    async def pull_files(self, number: int) -> list[dict[str, Any]]:
        return [{"filename": f, "status": "modified"} for f in self.files]

    async def check_runs(self, sha: str, name: str) -> list[dict[str, Any]]:
        return [r for r in self.runs if r["sha"] == sha and r["name"] == name]

    async def create_check_run(self, **kw: Any) -> dict[str, Any]:
        self.runs.append({"id": len(self.runs) + 1, **kw})
        return self.runs[-1]


async def test_validator_checks_the_head_commit_once(tmp_path: Path, repo: Path) -> None:
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "base")
    git(repo, "checkout", "-qb", "sf/spec/3-draft-1")
    (repo / "specs/3-tags").mkdir(parents=True)
    (repo / PATH).write_text(spec().replace("packages/notes-core]", "packages/nope]"))
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "spec")
    sha = git(repo, "rev-parse", "HEAD")

    pr = {
        "state": "open",
        "head": {"sha": sha, "repo": {"full_name": REPO}},
        "base": {"ref": "main"},
    }
    fake = FakeChecksRepo(pr, [PATH, "README.md"])
    mirror = RepoMirror(tmp_path / "state", REPO, remote_url=str(repo))
    validator = Validator(lambda r: cast(Repo, fake), {REPO: mirror})
    payload = job("pr.validate", 9).payload | {"head_sha": sha}
    the_job = job("pr.validate", 9).model_copy(update={"payload": payload})

    result = await validator.handle(the_job)
    assert result == {"check_run": 1, "ok": False, "problems": 1}
    [run] = fake.runs
    assert run["name"] == "sf/validate" and run["sha"] == sha and run["conclusion"] == "failure"
    assert "spec.unknown_package" in run["summary"] and run["title"] == "1 problem found"
    assert run["annotations"][0]["path"] == PATH

    assert (await validator.handle(the_job))["reused"]  # once per commit
    stale = the_job.model_copy(update={"payload": payload | {"head_sha": "old"}})
    assert "superseded" in (await validator.handle(stale))["ignored"]

    fake.files = ["README.md"]
    fake.runs.clear()
    await validator.handle(the_job)
    assert fake.runs[0]["conclusion"] == "success"
    assert fake.runs[0]["title"] == "No factory documents changed"


# ---- opening the spec PR ---------------------------------------------------------------


class FakeRepo:
    def __init__(self) -> None:
        self.branches: dict[str, str] = {}
        self.files: dict[tuple[str, str], str] = {}
        self.pulls: list[dict[str, Any]] = []
        self.commits = 0

    async def create_branch(self, branch: str, sha: str) -> str:
        return self.branches.setdefault(branch, sha)

    async def put_file(self, path: str, *, branch: str, text: str, message: str) -> str | None:
        if self.files.get((branch, path)) == text:
            return None
        self.files[(branch, path)] = text
        self.commits += 1
        self.branches[branch] = f"commit{self.commits}"
        self.last_message = message
        return self.branches[branch]

    async def enable_auto_merge(self, node_id: str, method: str = "SQUASH") -> str | None:
        self.auto_merge = node_id
        return None

    async def open_pull(self, *, head: str, base: str, title: str, body: str) -> dict[str, Any]:
        for pr in self.pulls:
            if pr["head"]["ref"] == head:
                return pr
        pr = {
            "number": 20 + len(self.pulls),
            "node_id": f"PR_{20 + len(self.pulls)}",
            "html_url": f"https://github.com/{REPO}/pull/{20 + len(self.pulls)}",
            "head": {"ref": head, "sha": self.branches[head]},
            "title": title,
            "body": body,
        }
        self.pulls.append(pr)
        return pr


async def test_valid_draft_becomes_a_spec_pr(pool: Pool, gh: FakeGitHub, repo: Path) -> None:
    fake = FakeRepo()
    flow = make_flow(pool, gh, repo, ScriptedAgent(spec()))
    flow.repos = lambda r: cast(Repo, fake)
    await start_drafting(flow, gh)
    await flow.draft_spec(job("spec.draft", 3))

    queue = JobQueue(pool)
    [pr_job] = [j for j in await queue.list() if j.kind == "spec.pr"]
    result = await flow.open_spec_pr(pr_job)
    draft = await SpecDraftStore(pool).latest(REPO, 3)
    assert draft is not None
    branch = f"sf/spec/3-draft-{draft.id}"
    assert result == {"state": "spec_approval", "pr": 20, "branch": branch}

    assert fake.branches[branch] == "commit1"  # branched from the draft's base, then committed
    assert fake.files[(branch, draft.path)] == draft.markdown
    assert fake.last_message.startswith("Spec for #3: Filter notes by several tags (v1)")
    [pr] = fake.pulls
    assert pr["title"] == "Spec: Filter notes by several tags (#3)"
    assert "Spec for #3, version 1" in pr["body"] and "**Approve**" in pr["body"]

    [validate] = [j for j in await queue.list() if j.kind == "pr.validate"]
    assert validate.payload == {"repo": REPO, "number": 20, "head_sha": "commit1"}

    feature = await FeatureStore(pool).get(REPO, 3)
    assert feature and feature.state == S.SPEC_APPROVAL
    assert feature.data["spec_pr"]["number"] == 20
    assert feature.data["spec_pr"]["auto_merge"] == "enabled" and fake.auto_merge == "PR_20"
    assert gh.labels_of(3) == ["sf:feature", "sf:human", "sf:state/spec_approval"]
    assert "draft v1 in #20, waiting for review" in gh.issues[3]["body"]
    assert sum("ready for review in #20" in c["body"] for c in gh.comments[3]) == 1

    # A repeat (retry after a crash) opens nothing new.
    assert "ignored" in await flow.open_spec_pr(pr_job)
    assert len(fake.pulls) == 1 and fake.commits == 1
