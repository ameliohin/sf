from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any, cast

from sf.checks.validate import Validator, check_spec
from sf.events.models import EventKind
from sf.github.repo import Repo
from sf.orchestrator.feature import FeatureState
from sf.orchestrator.router import route
from sf.workspace import RepoMirror
from tests.test_planning import REPO, event, job
from tests.test_spec_writer import repo as repo
from tests.test_spec_writer import spec

S = FeatureState
PACKAGES = {"apps/notes-cli", "packages/notes-core"}
PATH = "specs/3-tags/spec.md"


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
