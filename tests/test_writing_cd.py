"""Writing CD (roadmap 4.4, ARCHITECTURE.md §10): `pipeline` tasks, `.factory/cd.md`, and the
opt-in that lets SF write `.github/workflows/`."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

import pytest

from sf.db import Pool
from sf.doctor import repo_checks
from sf.github.errors import GitHubError
from sf.github.repo import FileChange
from sf.models.plan import TaskPlan
from sf.models.spec import Spec
from sf.orchestrator.delivery import DeliveryFlow
from sf.pipelines.delivery.coder import Coder
from sf.pipelines.delivery.reviewer import WORKFLOW_REVIEW
from sf.pipelines.planning.plan_validation import validate_plan
from sf.policy.editor import edit, form_values
from sf.repo import load_repo_graph
from sf.repo.cd import (
    actionlint,
    pipelines,
    touches_workflows,
    workflow_rules,
    workflows_allowed,
)
from sf.templates import read_template
from sf.workspace import RepoMirror
from tests.conftest import SPEC_SHA, make_plan
from tests.conftest import task as plan_task
from tests.test_delivery import (
    EditingAgent,
    GitMirror,
    ScriptedTests,
    StubCoder,
    TaskRepo,
    done,
    git_repo,
    notes_of,
    run_delivery,
)
from tests.test_delivery import in_delivery as in_delivery
from tests.test_plan_flow import decomposing as decomposing
from tests.test_plan_flow import task
from tests.test_planning import REPO
from tests.test_spec_writer import repo as repo
from tests.test_spec_writer import spec

__all__ = ["decomposing", "in_delivery", "repo"]
OPT_IN = "cd:\n  write_workflows: true\n"


def write(root: Path, path: str, text: str) -> None:
    (root / path).parent.mkdir(parents=True, exist_ok=True)
    (root / path).write_text(text)


def test_the_opt_in_and_which_tasks_reach_workflows() -> None:
    assert workflows_allowed(OPT_IN)
    assert not workflows_allowed(None) and not workflows_allowed("main_protection: ruleset\n")
    assert not workflows_allowed("cd: {write_workflows: maybe}\n")  # unreadable: no
    assert not workflows_allowed("cd: [\n")
    assert [touches_workflows([g]) for g in (
        ".github/workflows/deploy-web.yml", ".github/**", "**", "**/*.yml",
        "apps/web/**", "**/*.py", ".github/CODEOWNERS",
    )] == [True, True, True, True, False, False, False]  # fmt: skip


def test_what_the_decomposer_learns_about_the_repo_s_cd(tmp_path: Path) -> None:
    write(tmp_path, "package.json", json.dumps({"workspaces": ["apps/*", "packages/*"]}))
    for path, extra in (("apps/web", {}), ("apps/api", {"sf": {"deploy_targets": ["prod"]}}),
                        ("apps/admin", {}), ("packages/core", {})):  # fmt: skip
        write(tmp_path, f"{path}/package.json", json.dumps({"name": f"@x/{path[5:]}"} | extra))
    write(tmp_path, ".github/workflows/web.yml",
          "on: push\njobs:\n  deploy:\n    environment: staging\n    steps:\n"
          "      - run: make deploy DIR=apps/web\n")  # fmt: skip
    write(tmp_path, ".github/workflows/prod.yaml",
          "jobs:\n  ship:\n    environment:\n      name: prod\n")  # fmt: skip
    write(tmp_path, ".github/workflows/notes.txt", "apps/admin")  # not a workflow
    cd = pipelines(tmp_path, load_repo_graph(tmp_path))
    assert cd.workflows == {".github/workflows/prod.yaml": ["prod"],
                            ".github/workflows/web.yml": ["staging"]}  # fmt: skip
    # web is named, api deploys to its target; admin has nothing; core isn't deployable
    assert cd.uncovered == ["apps/admin"] and not cd.allowed and cd.conventions is None
    text = cd.describe()
    assert "`.github/workflows/web.yml`: staging" in text and "`apps/admin`" in text
    assert "doesn't let SF write workflows: plan no task" in text

    write(tmp_path, ".factory/config.yaml", OPT_IN)
    write(tmp_path, ".factory/cd.md", "# CD\n\nOne workflow per service.\n")
    text = pipelines(tmp_path, load_repo_graph(tmp_path)).describe()
    assert "This repo lets SF write workflows" in text and "add a `pipeline` task" in text
    assert "One workflow per service." in text


def test_plan_validation_holds_workflows_to_the_opt_in(spec: Spec) -> None:
    plan: TaskPlan = make_plan(
        plan_task("T1", implements=["AC-1", "AC-2", "AC-3"]),
        plan_task("T2", kind="pipeline", implements=[], reason="deploys the new service",
                  touches=[".github/workflows/deploy-export.yml"]),
        plan_task("T3", kind="code", implements=[], touches=[".github/workflows/ci.yml"]),
    )  # fmt: skip

    def issues(allowed: bool | None) -> list[tuple[str, str | None]]:
        found = validate_plan(plan, spec, spec_sha=SPEC_SHA, workflows_allowed=allowed)
        return sorted((i.ref, i.code) for i in found if i.code == "plan.workflows")  # type: ignore[misc]

    assert issues(None) == [("T3", "plan.workflows")]  # unknown: only the kind is checked
    assert issues(True) == [("T3", "plan.workflows")]  # a code task can't change workflows
    assert issues(False) == [("T2", "plan.workflows"), ("T3", "plan.workflows")]
    found = validate_plan(plan, spec, spec_sha=SPEC_SHA, workflows_allowed=False)
    assert "cd.write_workflows" in next(i.message for i in found if i.ref == "T2")


async def test_the_coder_writes_workflows_only_where_allowed(repo: Path) -> None:
    git_repo(repo)
    flow = ".github/workflows/deploy-cli.yml"
    pipeline = task("T3", "apps/notes-cli", kind="pipeline", implements=[],
                    reason="ships the CLI", touches=[flow])  # fmt: skip
    agent = EditingAgent({flow: "on: push\n"})
    coder = Coder(agent, cast(dict[str, RepoMirror], {REPO: GitMirror(repo)}), ScriptedTests())
    refused = await coder.run(REPO, feature=3, task=pipeline, spec_path="s.md", spec_text=spec())
    assert refused.status == "blocked" and refused.attempts == 0 and agent.requests == []
    assert "cd: {write_workflows: true}" in refused.notes

    write(repo, ".factory/config.yaml", OPT_IN)
    write(repo, ".factory/cd.md", "Pin actions to SHAs.\n")
    git_repo(repo)  # committed: the checkout has them, the change doesn't
    sandbox = ScriptedTests(0)  # actionlint passes; no package affected: no tests
    coder = Coder(agent, cast(dict[str, RepoMirror], {REPO: GitMirror(repo)}), sandbox)
    done = await coder.run(REPO, feature=3, task=pipeline, spec_path="s.md", spec_text=spec())
    assert done.status == "done" and done.changed == [flow]
    assert sandbox.commands == [actionlint([flow])]
    prompt = agent.requests[0].prompt
    assert "This is a `pipeline` task" in prompt and "Pin actions to SHAs." in prompt
    assert "pull_request_target" in workflow_rules(repo)


def test_the_reviewer_s_workflow_checklist() -> None:
    assert "pull_request_target" in WORKFLOW_REVIEW and "blocking" in WORKFLOW_REVIEW


async def test_a_commit_github_refuses_for_the_workflows_permission(
    in_delivery: tuple[DeliveryFlow, TaskRepo, StubCoder], pool: Pool
) -> None:
    delivery, fake, coder = in_delivery

    async def refuse(*_: Any, **__: Any) -> str:
        raise GitHubError("GitHub PATCH /repos/o/r/git/refs/heads/x → 404: refusing to allow "
                          "a GitHub App to create or update workflow `.github/workflows/a.yml`"
                          " without `workflows` permission", status=404)  # fmt: skip

    fake.commit_files = refuse  # type: ignore[method-assign]
    coder.results.append(done({".github/workflows/a.yml": FileChange(b"on: push\n")}))
    await run_delivery(delivery, pool, "task.schedule")
    (result,) = await run_delivery(delivery, pool, "task.code")
    assert result["state"] == "blocked_human" and result["status"] == "blocked"
    (note,) = [n for n in await notes_of(pool, "T1") if n.kind == "question"]
    assert "Workflows permission" in note.body and "**Retry**" in note.body


async def test_a_workflow_commit_refused_without_saying_why(
    in_delivery: tuple[DeliveryFlow, TaskRepo, StubCoder], pool: Pool
) -> None:
    delivery, fake, coder = in_delivery

    async def refuse(*_: Any, **__: Any) -> str:
        raise GitHubError("GitHub POST /repos/o/r/git/trees → 403: Resource not accessible by "
                          "integration", status=403)  # fmt: skip

    fake.commit_files = refuse  # type: ignore[method-assign]
    coder.results.append(done({".github/workflows/deploy.yml": FileChange(b"on: push\n")}))
    await run_delivery(delivery, pool, "task.schedule")
    (result,) = await run_delivery(delivery, pool, "task.code")
    assert result["state"] == "blocked_human"
    (note,) = [n for n in await notes_of(pool, "T1") if n.kind == "question"]
    assert "Workflows permission" in note.body


def test_the_policy_editor_s_cd_checkbox() -> None:
    p, c = read_template("factory/policy.yaml"), read_template("factory/config.yaml")
    assert form_values(p, c)["write_workflows"] == ""
    _, config = edit(p, c, form_values(p, c) | {"write_workflows": "1"})
    assert workflows_allowed(config) and config.startswith(c.rstrip("\n"))
    assert edit(p, config, form_values(p, config) | {"write_workflows": ""})[1] != config


class ConfigRepo:
    repo = "o/r"

    def __init__(self, config: str | None) -> None:
        self.config = config

    async def branch_sha(self, branch: str) -> str:
        return "a" * 40

    async def file(self, path: str, ref: str) -> tuple[str, str] | None:
        if path.endswith("config.yaml") and self.config:
            return self.config, "blob"
        return None


class Watch:
    async def protection(self, repo: str) -> Any:
        return type("P", (), {"mode": "ruleset", "problems": []})()


@pytest.mark.parametrize(
    ("config", "granted", "status"),
    [(OPT_IN, {"workflows": "write"}, "ok"), (OPT_IN, {}, "fail"), (None, {}, None)],
)
async def test_doctor_checks_the_permission_an_opted_in_repo_needs(
    config: str | None, granted: dict[str, str], status: str | None
) -> None:
    checks = await repo_checks(cast(Any, None), cast(Any, ConfigRepo(config)), cast(Any, Watch()),
                               migrated=False, granted=granted)  # fmt: skip
    found = [c for c in checks if "workflows" in c.text]
    assert [c.status for c in found] == ([status] if status else [])
