"""What the review screens show (ARCHITECTURE.md §8.7; roadmap 3.4-3.6), as pure functions:
section anchors for threads, diffs between revisions, the plan's dependency graph, AC
coverage, the plan's changes against the committed one, and a PR file's patch as lines.
"""

from __future__ import annotations

import difflib
import re
from typing import Any, Literal, NamedTuple

from markdown_it import MarkdownIt
from markdown_it.token import Token
from markupsafe import Markup, escape

from sf.models.plan import PlannedTask, TaskPlan
from sf.models.spec import Spec

_HEADING = re.compile(r"^(#{2,4})\s+(.*?)\s*#*\s*$")
_ID = re.compile(r"^~*((?:AC|T)-?\d+)\b")


def anchor_of(heading: str) -> str:
    """The anchor a thread hangs on: an AC or task id (`AC-2`, `T3`), else the heading."""
    text = heading.strip().strip("~").strip()
    found = _ID.match(text)
    return found.group(1) if found else text


def slug(anchor: str) -> str:
    return "a-" + (re.sub(r"[^a-z0-9]+", "-", anchor.lower()).strip("-") or "top")


def anchors(markdown: str) -> list[str]:
    """Every section, AC and task heading, in document order."""
    out: list[str] = []
    in_code = False
    for line in markdown.splitlines():
        if line.startswith("```"):
            in_code = not in_code
        elif not in_code and (m := _HEADING.match(line)):
            a = anchor_of(m.group(2))
            if a not in out:
                out.append(a)
    return out


def _heading_ids(md: MarkdownIt) -> None:
    def rule(state: Any) -> None:
        tokens: list[Token] = state.tokens
        for i, tok in enumerate(tokens[:-1]):
            if tok.type == "heading_open" and tok.tag in ("h2", "h3", "h4"):
                tok.attrSet("id", slug(anchor_of(tokens[i + 1].content)))

    md.core.ruler.push("heading_ids", rule)


_MD = MarkdownIt("commonmark", {"html": False, "linkify": False}).enable(["table", "strikethrough"])
_heading_ids(_MD)


def render_document(markdown: str) -> Markup:
    """A spec or plan as HTML, each heading carrying the id its threads link to. Front
    matter is shown as a code block, not run together as a paragraph."""
    if markdown.startswith("---\n"):
        end = markdown.find("\n---", 4)
        if end > 0:
            front, rest = markdown[4:end], markdown[end + 4 :]
            markdown = f"```yaml\n{front}\n```\n{rest}"
    return Markup(_MD.render(markdown))


class DiffLine(NamedTuple):
    kind: Literal["add", "del", "ctx", "hunk"]
    text: str


def doc_diff(old: str, new: str, context: int = 3) -> list[DiffLine]:
    """Line diff between two revisions ([] when they're the same)."""
    out: list[DiffLine] = []
    diff = difflib.unified_diff(old.splitlines(), new.splitlines(), lineterm="", n=context)
    for line in list(diff)[2:]:  # skip the ---/+++ header
        if line.startswith("@@"):
            out.append(DiffLine("hunk", line))
        elif line.startswith("+"):
            out.append(DiffLine("add", line[1:]))
        elif line.startswith("-"):
            out.append(DiffLine("del", line[1:]))
        else:
            out.append(DiffLine("ctx", line[1:]))
    return out


class PatchLine(NamedTuple):
    kind: Literal["add", "del", "ctx", "hunk"]
    old: int | None
    new: int | None
    text: str


_HUNK = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def patch_lines(patch: str | None) -> list[PatchLine]:
    """A GitHub file patch as numbered lines; comments anchor on `path:new-line`."""
    out: list[PatchLine] = []
    old = new = 0
    for raw in (patch or "").splitlines():
        if m := _HUNK.match(raw):
            old, new = int(m.group(1)), int(m.group(2))
            out.append(PatchLine("hunk", None, None, raw))
        elif raw.startswith("\\"):
            continue  # "\ No newline at end of file"
        elif raw.startswith("+"):
            out.append(PatchLine("add", None, new, raw[1:]))
            new += 1
        elif raw.startswith("-"):
            out.append(PatchLine("del", old, None, raw[1:]))
            old += 1
        else:
            out.append(PatchLine("ctx", old, new, raw[1:]))
            old, new = old + 1, new + 1
    return out


class Coverage(NamedTuple):
    ac: str
    title: str
    tasks: list[str]


def coverage(spec: Spec | None, plan: TaskPlan | None) -> list[Coverage]:
    """Each active AC of the spec and the active tasks that implement it."""
    if spec is None or plan is None:
        return []
    active = [t for t in plan.tasks if t.active]
    return [
        Coverage(ac.id, ac.title, [t.key for t in active if ac.id in t.implements])
        for ac in spec.acceptance_criteria
        if not ac.removed
    ]


class PlanChange(NamedTuple):
    key: str
    title: str
    change: Literal["keep", "modify", "cancel", "add"]
    what: str  # which fields changed


_COMPARED = ("title", "kind", "package", "touches", "implements", "acceptance", "tests",
             "depends_on", "size")  # fmt: skip


def plan_changes(committed: TaskPlan | None, proposed: TaskPlan) -> list[PlanChange]:
    """The proposed plan against the committed one: what each task keeps, changes, drops
    or adds. With nothing committed yet, every task is new."""
    before = {t.key: t for t in committed.tasks} if committed else {}
    out: list[PlanChange] = []
    for t in proposed.tasks:
        old = before.get(t.key)
        if not t.active:
            if old is not None and old.active:
                out.append(PlanChange(t.key, t.title, "cancel", t.reason or ""))
            continue
        if old is None or not old.active:
            out.append(PlanChange(t.key, t.title, "add", ""))
            continue
        changed = [f for f in _COMPARED if getattr(old, f) != getattr(t, f)]
        out.append(PlanChange(t.key, t.title, "modify" if changed else "keep",
                              ", ".join(f.replace("_", " ") for f in changed)))  # fmt: skip
    for key, old in before.items():
        if old.active and key not in {t.key for t in proposed.tasks}:
            out.append(PlanChange(key, old.title, "cancel", "left out of the plan"))
    return out


def _depths(tasks: list[PlannedTask]) -> dict[str, int]:
    by_key = {t.key: t for t in tasks}
    depth: dict[str, int] = {}

    def visit(key: str, seen: frozenset[str]) -> int:
        if key in depth:
            return depth[key]
        if key in seen or key not in by_key:  # a cycle or a dangling dependency
            return 0
        deps = [d for d in by_key[key].depends_on if d in by_key]
        depth[key] = 1 + max((visit(d, seen | {key}) for d in deps), default=-1)
        return depth[key]

    for t in tasks:
        visit(t.key, frozenset())
    return depth


def plan_graph(plan: TaskPlan, states: dict[str, str] | None = None) -> Markup:
    """The task dependency graph as inline SVG, laid out in columns by depth: a task sits
    right of everything it depends on. `states` colours tasks by their current state."""
    tasks = [t for t in plan.tasks if t.active]
    if not tasks:
        return Markup("")
    depth = _depths(tasks)
    columns: dict[int, list[PlannedTask]] = {}
    for t in tasks:
        columns.setdefault(depth[t.key], []).append(t)
    w, h, gap_x, gap_y, pad = 168, 44, 56, 16, 8
    pos: dict[str, tuple[int, int]] = {}
    for col, members in sorted(columns.items()):
        for row, t in enumerate(members):
            pos[t.key] = (pad + col * (w + gap_x), pad + row * (h + gap_y))
    width = pad * 2 + len(columns) * (w + gap_x) - gap_x
    height = pad * 2 + max(len(m) for m in columns.values()) * (h + gap_y) - gap_y
    parts = [
        f'<svg class="graph" viewBox="0 0 {width} {height}" width="{width}" height="{height}"'
        ' role="img" aria-label="Task dependencies">',
        '<defs><marker id="arrow" viewBox="0 0 10 10" refX="10" refY="5" markerWidth="7"'
        ' markerHeight="7" orient="auto-start-reverse"><path d="M0,0 L10,5 L0,10 z"'
        ' class="arrowhead"/></marker></defs>',
    ]
    for t in tasks:
        x2, y2 = pos[t.key]
        for d in t.depends_on:
            if d in pos:
                x1, y1 = pos[d]
                parts.append(
                    f'<line class="edge" x1="{x1 + w}" y1="{y1 + h // 2}" x2="{x2}"'
                    f' y2="{y2 + h // 2}" marker-end="url(#arrow)"/>'
                )
    for t in tasks:
        x, y = pos[t.key]
        state = (states or {}).get(t.key, "")
        title = t.title if len(t.title) <= 22 else t.title[:21] + "…"
        parts.append(
            f'<g class="node{f" node-{escape(state)}" if state else ""}">'
            f"<title>{escape(t.key)}: {escape(t.title)}</title>"
            f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="6"/>'
            f'<text x="{x + 10}" y="{y + 18}" class="key">{escape(t.key)}'
            f'<tspan class="muted"> · {escape(t.size)}</tspan></text>'
            f'<text x="{x + 10}" y="{y + 35}">{escape(title)}</text></g>'
        )
    parts.append("</svg>")
    return Markup("".join(parts))
