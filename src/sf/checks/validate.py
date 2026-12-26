"""The `sf/validate` check run (ARCHITECTURE.md §5.2, §8).

Runs on every head commit of every PR. It re-checks the factory documents a PR
changes, so the rules hold after a human edits a spec in the PR too. A PR that
changes no factory documents passes, so the check can be required on `main`.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from sf.github.repo import Repo
from sf.jobs.queue import Job
from sf.models.common import ValidationIssue
from sf.models.spec import Spec, SpecParseError, parse_spec
from sf.pipelines.planning.plan_md import PlanParseError, parse_plan
from sf.pipelines.planning.plan_validation import validate_plan
from sf.pipelines.planning.spec_validation import validate_spec
from sf.policy import POLICY_PATH, load_policy
from sf.repo import load_repo_graph
from sf.repo.cd import workflows_allowed
from sf.repo.graph import CONFIG_PATH
from sf.workspace import GitError, RepoMirror, git

log = logging.getLogger(__name__)

CHECK_NAME = "sf/validate"
SPEC_PATH = re.compile(r"^specs/(?P<number>[1-9]\d*)-[a-z0-9]+(?:-[a-z0-9]+)*/spec\.md$")
PLAN_PATH = re.compile(r"^specs/(?P<number>[1-9]\d*)-[a-z0-9]+(?:-[a-z0-9]+)*/plan\.md$")


class FileReport(BaseModel):
    path: str
    issues: list[ValidationIssue]
    lines: dict[int, int] = {}  # issue index → line, for annotations


class Report(BaseModel):
    sha: str
    files: list[FileReport]

    @property
    def ok(self) -> bool:
        return all(not f.issues for f in self.files)

    @property
    def problems(self) -> int:
        return sum(len(f.issues) for f in self.files)

    def title(self) -> str:
        if not self.files:
            return "No factory documents changed"
        if self.ok:
            n = len(self.files)
            kinds = {f.path.rsplit("/", 1)[-1] for f in self.files}
            what = (
                "spec" if kinds == {"spec.md"} else "plan" if kinds == {"plan.md"} else "document"
            )
            return f"{n} {what}{'s' if n > 1 else ''} valid"
        n = self.problems
        return f"{n} problem{'s' if n > 1 else ''} found"

    def summary(self) -> str:
        if not self.files:
            return (
                "This PR changes no `specs/*/spec.md` or `specs/*/plan.md`, so there is nothing "
                "to validate."
            )
        lines = []
        for f in self.files:
            if not f.issues:
                lines.append(f"- ✅ `{f.path}`")
                continue
            lines.append(f"- ❌ `{f.path}`")
            for issue in f.issues:
                ref = f" ({issue.ref})" if issue.ref else ""
                lines.append(f"  - `{issue.code}`{ref}: {issue.message}")
        return "\n".join(lines)

    def annotations(self) -> list[dict[str, Any]]:
        out = []
        for f in self.files:
            for i, issue in enumerate(f.issues):
                line = f.lines.get(i, 1)
                out.append(
                    {
                        "path": f.path,
                        "start_line": line,
                        "end_line": line,
                        "annotation_level": "failure",
                        "title": issue.code,
                        "message": issue.message,
                    }
                )
        return out


def _line_of(text: str, issue: ValidationIssue) -> int:
    """Where an issue points: the line naming its ref (an AC, a package), else 1."""
    if issue.code == "spec.open_questions":
        needle = "## Open questions"
    elif issue.code == "plan.spec_pin":
        needle = "spec_sha:" if "pinned to" in issue.message else "spec_version:"
    elif issue.ref and issue.code.startswith("plan.") and issue.ref.startswith("T"):
        needle = f"### {issue.ref}:"  # the task's own section, not the summary table
    elif issue.ref:
        needle = issue.ref
    else:
        return 1
    for number, line in enumerate(text.splitlines(), start=1):
        if needle in line:
            return number
    return 1


def check_spec(
    path: str, text: str, *, known_packages: set[str], previous_text: str | None
) -> FileReport:
    issues: list[ValidationIssue] = []
    match = SPEC_PATH.match(path)
    if not match:
        issues.append(
            ValidationIssue(
                code="spec.path",
                message="specs live at specs/<feature number>-<lowercase-slug>/spec.md",
            )
        )
    previous: Spec | None = None
    if previous_text is not None:
        try:
            previous = parse_spec(previous_text)
        except SpecParseError:
            previous = None  # a broken base version can't hold this one back
    try:
        spec = parse_spec(text)
    except SpecParseError as exc:
        issues += [ValidationIssue(code="spec.parse", message=p) for p in exc.problems]
        return FileReport(path=path, issues=issues)
    found = validate_spec(spec, known_packages=known_packages, previous=previous)
    if previous_text is not None and previous is None:
        # There is a base version but it doesn't parse: version history can't be checked.
        found = [i for i in found if i.code != "spec.version"]
    issues += found
    if match and spec.front.feature != int(match["number"]):
        issues.append(
            ValidationIssue(
                code="spec.feature",
                message=f"front matter says feature {spec.front.feature}, "
                f"the directory says {match['number']}",
            )
        )
    return FileReport(
        path=path,
        issues=issues,
        lines={i: _line_of(text, issue) for i, issue in enumerate(issues)},
    )


def check_plan_file(
    path: str,
    text: str,
    *,
    spec_text: str | None,
    spec_sha: str | None,
    known_packages: set[str],
    previous_text: str | None,
    max_tasks: int,
    workflows_allowed: bool | None = None,
) -> FileReport:
    """A plan is checked against the merged spec next to it on the base branch."""
    issues: list[ValidationIssue] = []
    match = PLAN_PATH.match(path)
    if not match:
        issues.append(
            ValidationIssue(
                code="plan.path",
                message="plans live at specs/<feature number>-<lowercase-slug>/plan.md",
            )
        )
    try:
        plan = parse_plan(text)
    except PlanParseError as exc:
        issues += [ValidationIssue(code="plan.parse", message=p) for p in exc.problems]
        return FileReport(path=path, issues=issues)
    spec: Spec | None = None
    try:
        spec = parse_spec(spec_text) if spec_text is not None else None
    except SpecParseError:
        spec = None
    if spec is None or spec_sha is None:
        issues.append(
            ValidationIssue(
                code="plan.no_spec",
                message="the spec next to this plan must be merged (and valid) before the plan",
            )
        )
        return FileReport(path=path, issues=issues)
    previous = None
    if previous_text is not None:
        try:
            previous = parse_plan(previous_text)
        except PlanParseError:
            previous = None
    issues += validate_plan(
        plan,
        spec,
        spec_sha=spec_sha,
        max_tasks=max_tasks,
        known_packages=known_packages,
        previous=previous,
        workflows_allowed=workflows_allowed,
    )
    return FileReport(
        path=path,
        issues=issues,
        lines={i: _line_of(text, issue) for i, issue in enumerate(issues)},
    )


async def _show(mirror: Path, ref: str, path: str) -> str | None:
    try:
        return await git("show", f"{ref}:{path}", cwd=mirror)
    except GitError:
        return None


async def _last_commit(mirror: Path, ref: str, path: str) -> str | None:
    """The commit on `ref` that last changed `path`: for a spec, the one that merged it."""
    try:
        sha = (await git("log", "-1", "--format=%H", ref, "--", path, cwd=mirror)).strip()
    except GitError:
        return None
    return sha or None


class Validator:
    def __init__(self, repos: Callable[[str], Repo], mirrors: dict[str, RepoMirror]) -> None:
        self.repos = repos
        self.mirrors = mirrors

    async def validate(self, repo_name: str, pr: dict[str, Any], files: list[str]) -> Report:
        sha, base = pr["head"]["sha"], pr["base"]["ref"]
        mirror = self.mirrors[repo_name]
        specs = [f for f in files if f.startswith("specs/") and f.endswith("/spec.md")]
        plans = [f for f in files if f.startswith("specs/") and f.endswith("/plan.md")]
        base_ref = f"refs/heads/{base}"
        reports = []
        async with mirror.checkout(sha) as ws:
            known = {p.path for p in load_repo_graph(ws.path).packages()}
            for path in specs:
                text = (ws.path / path).read_text()
                previous = await _show(mirror.path, base_ref, path)
                reports.append(check_spec(path, text, known_packages=known, previous_text=previous))
            policy = load_policy(await _show(mirror.path, base_ref, POLICY_PATH)) if plans else None
            allow_workflows = workflows_allowed(await _show(mirror.path, base_ref, CONFIG_PATH))
            for path in plans:
                spec_path = path.rsplit("/", 1)[0] + "/spec.md"
                reports.append(
                    check_plan_file(
                        path,
                        (ws.path / path).read_text(),
                        spec_text=await _show(mirror.path, base_ref, spec_path),
                        spec_sha=await _last_commit(mirror.path, base_ref, spec_path),
                        known_packages=known,
                        previous_text=await _show(mirror.path, base_ref, path),
                        max_tasks=policy.limits.max_tasks_per_feature if policy else 15,
                        # the base branch's opt-in: a PR can't allow itself
                        workflows_allowed=allow_workflows,
                    )
                )
        return Report(sha=sha, files=reports)

    async def handle(self, job: Job) -> dict[str, Any]:
        """`pr.validate`: report `sf/validate` on the PR's head commit, once per commit."""
        p = job.payload
        repo = self.repos(p["repo"])
        pr = await repo.pull(p["number"])
        sha = pr["head"]["sha"]
        if pr["state"] != "open":
            return {"ignored": "PR is not open"}
        if sha != p.get("head_sha", sha):
            return {"ignored": f"superseded by {sha[:7]}"}  # a newer push has its own job
        if pr["head"]["repo"] is None or pr["head"]["repo"]["full_name"] != p["repo"]:
            return {"ignored": "PRs from forks are not validated yet"}
        if existing := await repo.check_runs(sha, CHECK_NAME):
            return {"check_run": existing[0]["id"], "reused": True}

        changed = [
            f["filename"] for f in await repo.pull_files(p["number"]) if f["status"] != "removed"
        ]
        report = await self.validate(p["repo"], pr, changed)
        run = await repo.create_check_run(
            name=CHECK_NAME,
            sha=sha,
            conclusion="success" if report.ok else "failure",
            title=report.title(),
            summary=report.summary(),
            annotations=report.annotations(),
        )
        log.info("%s on #%s @%s: %s", CHECK_NAME, p["number"], sha[:7], report.title())
        return {"check_run": run["id"], "ok": report.ok, "problems": report.problems}
