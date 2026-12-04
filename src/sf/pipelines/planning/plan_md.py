"""Render a TaskPlan to plan.md and parse it back (ARCHITECTURE.md §5.3).

SF renders plan.md itself so the format is exact. Humans may edit the task
sections in the PR; the generated summary block is rebuilt from them.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

from pydantic import ValidationError

from sf.markdown import MarkdownError, dump_front_matter, split_front_matter, split_sections
from sf.models.plan import PlannedTask, TaskPlan

GENERATED_START = "<!-- sf:generated: summary, rebuilt from the task sections below -->"
GENERATED_END = "<!-- /sf:generated -->"

_TASK_HEADING_RE = re.compile(r"^(?P<strike>~~)?(?P<key>T\d+):\s*(?P<title>.+?)(?:~~)?$")
_FIELD_RE = re.compile(r"^-\s+(?P<name>[a-z_]+):\s*(?P<value>.*)$")
_LIST_FIELDS = ("touches", "implements", "depends_on")
_SCALAR_FIELDS = ("kind", "package", "size", "reason")
_BLOCKS = {"**acceptance**": "acceptance", "**tests**": "tests"}
_EMPTY = {"", "—", "-", "none"}


class PlanParseError(ValueError):
    def __init__(self, problems: list[str]) -> None:
        super().__init__("; ".join(problems))
        self.problems = problems


# --- rendering -------------------------------------------------------------------------------


def render_plan(plan: TaskPlan, spec_ac_ids: Sequence[str] | None = None) -> str:
    """Render plan.md. `spec_ac_ids` (active ACs of the spec) adds the coverage line."""
    front = dump_front_matter(
        {
            "feature": plan.feature,
            "spec_version": plan.spec_version,
            "spec_sha": plan.spec_sha,
            "revision": plan.revision,
        }
    )
    parts = [
        front,
        f"# Plan: {plan.title}\n",
        render_summary(plan, spec_ac_ids),
        "## Tasks\n",
        *(_render_task(t) for t in plan.tasks),
    ]
    return "\n".join(parts).rstrip() + "\n"


def render_summary(plan: TaskPlan, spec_ac_ids: Sequence[str] | None = None) -> str:
    active = plan.active_tasks
    lines = [
        GENERATED_START,
        "| Task | Kind | Package | Implements | Depends on | Size |",
        "|------|------|---------|------------|------------|------|",
    ]
    for t in active:
        lines.append(
            f"| {t.key} | {t.kind} | {t.package} | {_join(t.implements)} "
            f"| {_join(t.depends_on)} | {t.size} |"
        )
    lines += ["", "```mermaid", "graph LR"]
    edges = [f"  {dep} --> {t.key}" for t in active for dep in t.depends_on]
    linked = {k for t in active for k in (t.key, *t.depends_on) if t.depends_on}
    lines += edges + [f"  {t.key}" for t in active if t.key not in linked]
    lines += ["```", ""]
    if spec_ac_ids is not None:
        cover = []
        for ac in spec_ac_ids:
            by = [t.key for t in active if ac in t.implements]
            cover.append(f"{ac} ✅ {', '.join(by)}" if by else f"{ac} ❌ not covered")
        lines += ["AC coverage: " + " · ".join(cover), ""]
    cancelled = [t.key for t in plan.tasks if not t.active]
    if cancelled:
        lines += ["Cancelled: " + ", ".join(cancelled), ""]
    lines += [GENERATED_END, ""]
    return "\n".join(lines)


def _render_task(t: PlannedTask) -> str:
    heading = f"{t.key}: {t.title}"
    if not t.active:
        heading = f"~~{heading}~~"
    lines = [
        f"### {heading}",
        f"- kind: {t.kind}",
        f"- package: {t.package}",
        f"- touches: {', '.join(f'`{p}`' for p in t.touches) or '—'}",
        f"- implements: {_join(t.implements)}",
        f"- depends_on: {_join(t.depends_on)}",
        f"- size: {t.size}",
    ]
    if t.reason:
        lines.append(f"- reason: {t.reason}")
    for header, items in (("**Acceptance**", t.acceptance), ("**Tests**", t.tests)):
        lines += ["", header, *(f"- {item}" for item in items)]
    return "\n".join(lines) + "\n"


def _join(items: Sequence[str]) -> str:
    return ", ".join(items) if items else "—"


# --- parsing ---------------------------------------------------------------------------------


def parse_plan(text: str) -> TaskPlan:
    """Parse plan.md. The generated summary block is ignored; task sections are the source."""
    problems: list[str] = []
    try:
        front, body = split_front_matter(text)
    except MarkdownError as exc:
        raise PlanParseError([str(exc)]) from exc

    preamble, sections = split_sections(body, level=2)
    title = next(
        (ln.removeprefix("# Plan:").strip() for ln in preamble.splitlines() if ln.startswith("# ")),
        None,
    )
    if title is None:
        problems.append("missing '# Plan: <title>' heading")

    tasks_section = next((s for s in sections if s.heading.lower() == "tasks"), None)
    if tasks_section is None:
        raise PlanParseError([*problems, "missing '## Tasks' section"])

    _, task_sections = split_sections(tasks_section.body, level=3)
    raw_tasks: list[dict[str, Any]] = []
    for sec in task_sections:
        try:
            raw_tasks.append(_parse_task(sec.heading, sec.body))
        except PlanParseError as exc:
            problems += exc.problems

    if problems:
        raise PlanParseError(problems)
    try:
        return TaskPlan.model_validate({**front, "title": title, "tasks": raw_tasks})
    except ValidationError as exc:
        raise PlanParseError([_describe(e, raw_tasks) for e in exc.errors()]) from exc


def _parse_task(heading: str, body: str) -> dict[str, Any]:
    match = _TASK_HEADING_RE.match(heading)
    if match is None:
        raise PlanParseError([f"task heading must look like 'T<n>: title': {heading!r}"])
    key = match["key"]
    task: dict[str, Any] = {
        "key": key,
        "title": match["title"].strip(),
        "status": "cancelled" if match["strike"] else "active",
        "acceptance": [],
        "tests": [],
    }
    problems: list[str] = []
    block: str | None = None
    for raw in body.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.lower() in _BLOCKS:
            block = _BLOCKS[line.lower()]
            continue
        if block is not None:
            if line.startswith("- "):
                task[block].append(line[2:].strip())
            else:
                problems.append(f"{key}: expected a '- ' list item under {block}: {line!r}")
            continue
        field = _FIELD_RE.match(line)
        if field is None:
            problems.append(f"{key}: expected '- name: value', got {line!r}")
            continue
        name, value = field["name"], field["value"].strip()
        if name in _LIST_FIELDS:
            task[name] = [v.strip().strip("`") for v in value.split(",") if v.strip() not in _EMPTY]
        elif name in _SCALAR_FIELDS:
            if value not in _EMPTY:
                task[name] = value
        else:
            problems.append(f"{key}: unknown field {name!r}")
    if problems:
        raise PlanParseError(problems)
    return task


def _describe(error: Any, raw_tasks: list[dict[str, Any]]) -> str:
    loc = list(error["loc"])
    if len(loc) >= 2 and loc[0] == "tasks" and isinstance(loc[1], int) and loc[1] < len(raw_tasks):
        loc[1] = raw_tasks[loc[1]]["key"]
    return f"{'.'.join(str(p) for p in loc)}: {error['msg']}"
