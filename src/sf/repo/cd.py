"""Writing CD (ARCHITECTURE.md §10, roadmap 4.4): what the planner and the coder know about a
repo's pipelines, and whether SF may change them.

SF never deploys; the repo's own CD does. When a deployable package a feature touches has
no pipeline, the plan can add a `pipeline` task that writes one under `.github/workflows/`,
following the conventions the repo describes in `.factory/cd.md`. Only if the repo opts in
(`cd: {write_workflows: true}` in `.factory/config.yaml`, which only factory admins can
approve) and the GitHub App has the Workflows permission. Every workflow change needs a
person's approval at the gate, whatever the policy says.
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path

import yaml
from pydantic import ValidationError

from sf.models.config import FactoryConfig
from sf.repo.graph import CONFIG_PATH, BaseGraph
from sf.repo.paths import allowed, matches

WORKFLOWS = ".github/workflows/**"
WORKFLOW_DIR = ".github/workflows"
CD_PATH = ".factory/cd.md"
MAX_CONVENTIONS = 12_000  # characters of cd.md put in a prompt
_ENVIRONMENT = re.compile(
    r"^[ \t]*environment:[ \t]*(?:\n[ \t]*name:[ \t]*)?['\"]?([\w.-]+)", re.MULTILINE
)


def is_workflow(path: str) -> bool:
    return allowed(path, [WORKFLOWS])


_SAMPLES = (".github/workflows/deploy.yml", ".github/workflows/ci.yaml")


def touches_workflows(globs: list[str]) -> bool:
    """Whether a task with these `touches` may change a workflow file."""
    return any(g.strip().strip("/").startswith(WORKFLOW_DIR) or
               any(matches(s, g) for s in _SAMPLES) for g in globs)  # fmt: skip


def workflows_allowed(config_text: str | None) -> bool:
    """Whether the repo lets SF write workflows. A config that can't be read: no."""
    if not config_text:
        return False
    try:
        return FactoryConfig.from_yaml(config_text).cd.write_workflows
    except (yaml.YAMLError, ValidationError):
        return False


def read_config(root: Path) -> str | None:
    path = root / CONFIG_PATH
    return path.read_text() if path.is_file() else None


@dataclass
class Pipelines:
    """The repo's workflows, and the deployable packages none of them seems to deploy."""

    workflows: dict[str, list[str]] = field(default_factory=dict)  # file → environments
    uncovered: list[str] = field(default_factory=list)  # package paths
    conventions: str | None = None  # .factory/cd.md
    allowed: bool = False

    def describe(self) -> str:
        """The CD section of the decomposer's prompt."""
        lines = ["## CD", ""]
        if self.workflows:
            lines.append("Workflows in `.github/workflows/` (and the environments they deploy to):")
            lines += [f"- `{f}`" + (f": {', '.join(e)}" if e else "")
                      for f, e in sorted(self.workflows.items())]  # fmt: skip
        else:
            lines.append("The repo has no GitHub Actions workflows.")
        if self.uncovered:
            lines += ["", "Deployable packages no workflow seems to build or deploy (no workflow "
                      "names their path or package name, or deploys to their environments): "
                      + ", ".join(f"`{p}`" for p in self.uncovered)]  # fmt: skip
        lines.append("")
        if self.allowed:
            lines.append(
                "This repo lets SF write workflows. If the feature makes a deployable package "
                "that has no pipeline (a new one, or one listed above that the feature "
                "touches), add a `pipeline` task that writes it: `touches` names the workflow "
                "file (`.github/workflows/<name>.yml`), `implements` may be empty with a "
                "`reason`. Don't change existing workflows unless the spec asks for it. A "
                "person always approves a workflow change."
            )
        else:
            lines.append(
                "This repo doesn't let SF write workflows: plan no task that touches "
                "`.github/workflows/`. If the feature needs a pipeline, say so in the "
                "summary, so people add it."
            )
        if self.conventions:
            lines += ["", f"The repo's CD conventions (`{CD_PATH}`):", "", "~~~~markdown",
                      self.conventions[:MAX_CONVENTIONS].strip(), "~~~~"]  # fmt: skip
        return "\n".join(lines)


def conventions(root: Path) -> str | None:
    path = root / CD_PATH
    try:
        return path.read_text() if path.is_file() else None
    except (OSError, UnicodeDecodeError):
        return None


def pipelines(root: Path, graph: BaseGraph) -> Pipelines:
    texts: dict[str, str] = {}
    folder = root / WORKFLOW_DIR
    if folder.is_dir():
        for f in sorted(folder.iterdir()):
            if f.suffix in (".yml", ".yaml") and f.is_file():
                try:
                    texts[f"{WORKFLOW_DIR}/{f.name}"] = f.read_text()
                except (OSError, UnicodeDecodeError):
                    continue
    workflows = {f: sorted(set(_ENVIRONMENT.findall(t))) for f, t in texts.items()}
    environments = {e for found in workflows.values() for e in found}
    everything = "\n".join(texts.values())
    uncovered = []
    for p in graph.packages():
        if not p.deployable:
            continue
        named = p.path in everything or (p.name != p.path and p.name in everything)
        deployed = bool(p.deploy_targets) and set(p.deploy_targets) <= environments
        if not (named or deployed):
            uncovered.append(p.path)
    return Pipelines(workflows=workflows, uncovered=uncovered, conventions=conventions(root),
                     allowed=workflows_allowed(read_config(root)))  # fmt: skip


def actionlint(files: list[str]) -> list[str]:
    """Checking workflow files; skipped, saying so, where the image has no actionlint."""
    quoted = " ".join(shlex.quote(f) for f in files)
    return ["sh", "-c", "command -v actionlint >/dev/null || { echo 'actionlint is not "
            f"installed: workflows not checked'; exit 0; }}; actionlint {quoted}"]  # fmt: skip


WORKFLOW_RULES = """
This is a `pipeline` task: it writes CI/CD under `.github/workflows/`. A person approves
every workflow change. Follow the repo's CD conventions{conventions_note}, and:
- No secret values in files: use `${{{{ secrets.NAME }}}}` and say in `notes` which secrets
  and environments people must create.
- Deploy through a GitHub Environment (`environment: production`), so its protection rules
  (required reviewers) apply. Never approve or bypass them.
- Give the workflow the least `permissions:` it needs, set at the top.
- Pin third-party actions to a full commit SHA, or to a version tag the conventions allow.
- Never run code from a pull request with secrets: no `pull_request_target` checking out
  the PR's head.
- `actionlint` checks the workflow files; fix what it reports.
{conventions}"""


def workflow_rules(root: Path) -> str:
    text = conventions(root)
    if not text:
        return WORKFLOW_RULES.format(conventions_note=f" (none in `{CD_PATH}`)", conventions="")
    return WORKFLOW_RULES.format(
        conventions_note=f" (`{CD_PATH}`, below)",
        conventions=f"\n~~~~markdown\n{text[:MAX_CONVENTIONS].strip()}\n~~~~\n",
    )
