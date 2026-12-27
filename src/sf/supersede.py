"""Newer features supersede older ones (ARCHITECTURE.md §5.7).

A feature changes the product on purpose, so where one of its acceptance criteria
contradicts an earlier feature's, the newer one wins. That is not a spec problem:
- planning lists them in the spec's `## Supersedes` section (`- F-16/AC-3 by AC-5: …`),
  people approve them with the spec, and the plan adds the tests that cover the old
  criteria (found by their `covers:` markers) to the task that builds the new one;
- delivery handles what planning missed: the coder updates the old test, adds the new
  criterion to its marker and reports the supersession. SF accepts a change outside the
  task's paths only for such a test: one whose marker names the superseded criterion.
The review agent checks each one and rates its impact. A contained one is only flagged
(the task and feature screens show it). One that can break an existing feature (other
code, clients or stored data rely on the old behaviour) needs a person's approval at the
code gate before SF merges.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from sf.models.common import ValidationIssue
from sf.models.plan import TaskPlan
from sf.models.spec import Spec
from sf.repo.paths import allowed

SECTION = "supersedes"
_REF = re.compile(r"\bF-(\d+)/(AC-\d+)\b", re.IGNORECASE)
_COVERS = re.compile(r"covers:(.*)", re.IGNORECASE)
_LINE = re.compile(
    r"^[-*]\s*F-(?P<feature>\d+)/(?P<ac>AC-\d+)\s*,?\s+by\s+(?P<by>(?:F-\d+/)?AC-\d+)"
    r"\s*[:\u2014\u2013-]?\s*(?P<why>.*)$",
    re.IGNORECASE,
)
_SKIP = (".git/**", "**/.venv/**", "**/node_modules/**", "**/__pycache__/**")
_TEXT = (".py", ".ts", ".tsx", ".js", ".jsx", ".go", ".rs", ".java", ".kt", ".rb", ".sh")


class Supersession(BaseModel):
    """An earlier feature's acceptance criterion that a newer one replaces."""

    earlier: str = Field(description="The earlier criterion, e.g. `F-16/AC-3`")
    by: str = Field(description="This feature's criterion that replaces it, e.g. `F-19/AC-5`")
    why: str = Field(default="", description="What changes, in one sentence")
    files: list[str] = Field(
        default_factory=list[str], description="The earlier criterion's test files you changed"
    )

    def label(self) -> str:
        return f"{self.earlier} (by {self.by})"


class Impact(BaseModel):
    """The review agent's rating of one reported supersession."""

    earlier: str = Field(description="The superseded criterion, as reported, e.g. `F-16/AC-3`")
    impact: Literal["contained", "breaking"] = Field(
        description="`breaking` if it can break an existing feature, else `contained`"
    )
    reason: str = Field(default="", description="Why, in one sentence")


def breaking(
    reported: Sequence[Supersession], impacts: Sequence[Impact]
) -> list[tuple[Supersession, str]]:
    """The supersessions that need a person, with why. One the review didn't rate counts
    as breaking: nobody has said it is safe."""
    rated = {i.earlier.strip().upper(): i for i in impacts}
    out = []
    for s in reported:
        i = rated.get(s.earlier.upper())
        if i is None:
            out.append((s, "the review agent didn't rate it"))
        elif i.impact == "breaking":
            out.append((s, i.reason.strip() or "it can break an existing feature"))
    return out


def gate_reasons(task_data: dict[str, Any], head: str) -> list[str]:
    """Why the code gate needs a person for the task's head commit, from its
    supersessions and the review of that commit (none until the review has run)."""
    review: dict[str, Any] = task_data.get("review") or {}
    reported: list[dict[str, Any]] = task_data.get("supersedes") or []
    if review.get("sha") != head or not reported:
        return []
    sups = [Supersession.model_validate(s) for s in reported]
    impacts = [Impact.model_validate(i) for i in review.get("supersessions") or []]
    return [f"{s.by} supersedes {s.earlier}, which can break an existing feature ({why})"
            for s, why in breaking(sups, impacts)]  # fmt: skip


def ref(feature: int, ac: str) -> str:
    return f"F-{feature}/{ac.upper()}"


def feature_of(reference: str) -> int | None:
    m = _REF.fullmatch(reference.strip())
    return int(m[1]) if m else None


def planned(spec: Spec) -> tuple[list[Supersession], list[ValidationIssue]]:
    """The spec's `## Supersedes` bullets, and what's wrong with them (`spec.supersedes`)."""
    found: list[Supersession] = []
    issues: list[ValidationIssue] = []
    active = {ac.id for ac in spec.active_acs}
    number = spec.front.feature
    for raw in spec.sections.get(SECTION, "").splitlines():
        line = raw.strip()
        if not line or line.startswith("<!--") or line.lower() in ("none", "none.", "- none"):
            continue
        m = _LINE.match(line)
        if m is None:
            issues.append(ValidationIssue(
                code="spec.supersedes", ref=line[:60],
                message="write each as `- F-<n>/AC-<k> by AC-<m>: what changes`",
            ))  # fmt: skip
            continue
        earlier, by = int(m["feature"]), m["by"].upper().split("/")[-1]
        if earlier >= number:
            issues.append(ValidationIssue(
                code="spec.supersedes", ref=ref(earlier, m["ac"]),
                message=f"only an earlier feature's criterion can be superseded (F-{earlier} "
                f"isn't older than F-{number})",
            ))  # fmt: skip
            continue
        if by not in active:
            issues.append(ValidationIssue(
                code="spec.supersedes", ref=by,
                message=f"{by} isn't an acceptance criterion of this spec",
            ))  # fmt: skip
            continue
        found.append(Supersession(earlier=ref(earlier, m["ac"]), by=ref(number, by),
                                  why=m["why"].strip()))  # fmt: skip
    return found, issues


def marker_refs(text: str) -> set[str]:
    """Every `F-<n>/AC-<k>` named by a `covers:` marker in the text."""
    refs: set[str] = set()
    for line in text.splitlines():
        if "covers:" in line.lower() and (m := _COVERS.search(line)):
            refs |= {ref(int(n), ac) for n, ac in _REF.findall(m[1])}
    return refs


def covering_files(root: Path, wanted: Iterable[str]) -> dict[str, list[str]]:
    """Criterion → the files whose `covers:` markers name it, under `root`."""
    wanted = {w.upper() for w in wanted}
    found: dict[str, list[str]] = {}
    if not wanted:
        return found
    for file in sorted(root.rglob("*")):
        rel = file.relative_to(root).as_posix()
        if file.suffix not in _TEXT or not file.is_file() or allowed(rel, _SKIP):
            continue
        try:
            text = file.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for r in marker_refs(text) & wanted:
            found.setdefault(r, []).append(rel)
    return found


def add_tests_to_plan(
    plan: TaskPlan, supersessions: Sequence[Supersession], tests: dict[str, list[str]]
) -> TaskPlan:
    """Each superseded criterion's test files join the `touches` of the tasks that build
    the criterion replacing it (unless their paths cover them already)."""
    tasks = []
    for task in plan.tasks:
        extra = [
            f for s in supersessions if s.by.split("/")[-1] in task.implements
            for f in tests.get(s.earlier.upper(), []) if not allowed(f, task.touches)
        ]  # fmt: skip
        if extra and task.active:
            task = task.model_copy(update={"touches": [*task.touches, *dict.fromkeys(extra)]})
        tasks.append(task)
    return plan.model_copy(update={"tasks": tasks})


def check_reported(
    reported: Sequence[Supersession],
    *,
    feature: int,
    acs: set[str],
    outside: list[str],
    before: dict[str, str | None],
    changed: Sequence[str] | None = None,
    recorded: Sequence[Supersession] = (),
) -> tuple[list[Supersession], list[str]]:
    """The coder's supersessions, made exact, and the problems to send back.

    `acs`: this spec's active criteria; `outside`: changed files outside the task's paths;
    `before`: each such file's text at the base commit (None: it didn't exist). A file
    outside the paths is accepted only if a reported supersession lists it and its marker
    named the superseded criterion before the change. Listed files the change doesn't
    touch (`changed`, when given) are dropped. `recorded`: the task's supersessions from
    earlier rounds (minus any withdrawn now), which still cover their files: a fix round
    may touch such a file again without reporting it twice."""
    problems: list[str] = []
    accepted: list[Supersession] = []
    for s in reported:
        earlier, by = s.earlier.strip().upper(), s.by.strip().upper()
        if "/" not in by:
            by = ref(feature, by)
        old = feature_of(earlier)
        if old is None or feature_of(by) != feature or by.split("/")[-1] not in acs:
            problems.append(
                f"supersedes: `{s.earlier}` by `{s.by}` must name an earlier feature's "
                f"criterion and one of this spec's (F-{feature}/AC-<n>)"
            )
            continue
        if old >= feature:
            problems.append(f"supersedes: {earlier} isn't an earlier feature's criterion; "
                            "this feature's own criteria are changed through its spec")  # fmt: skip
            continue
        touched = set(outside if changed is None else changed)
        files = sorted(set(s.files) & touched)
        accepted.append(Supersession(earlier=earlier, by=by, why=s.why.strip(), files=files))
    for path in outside:
        claims = [s for s in [*accepted, *recorded] if path in s.files]
        text = before.get(path)
        if not claims:
            problems.append(
                f"`{path}` is outside the task's allowed paths. Revert it, or if it holds an "
                "earlier feature's test that this spec supersedes, list it under `supersedes`; "
                "return `blocked` if the task really needs it"
            )
        elif text is None or not any(s.earlier in marker_refs(text) for s in claims):
            named = ", ".join(s.earlier for s in claims)
            problems.append(f"`{path}` is outside the task's allowed paths and had no "
                            f"`covers:` marker naming {named}: only the test of a superseded "
                            "criterion may be changed outside them. Revert it")  # fmt: skip
    return accepted, problems


def withdraw(
    old: Sequence[dict[str, object]], withdrawn: Sequence[str]
) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    """A task's recorded supersessions split into the ones kept and the ones the coder
    withdrew (by the earlier criterion, e.g. `F-19/AC-5`)."""
    gone = {w.strip().upper() for w in withdrawn}
    kept = [s for s in old if str(s.get("earlier", "")).upper() not in gone]
    return kept, [s for s in old if str(s.get("earlier", "")).upper() in gone]


def merge(old: Sequence[dict[str, object]], new: Sequence[Supersession]) -> list[dict[str, object]]:
    """A task's supersessions so far plus new ones, one per (earlier, by), files joined."""
    by_key: dict[tuple[str, str], Supersession] = {}
    for s in [*(Supersession.model_validate(o) for o in old), *new]:
        key = (s.earlier, s.by)
        if key in by_key:
            was = by_key[key]
            s = s.model_copy(update={"files": sorted({*was.files, *s.files}),
                                     "why": s.why or was.why})  # fmt: skip
        by_key[key] = s
    return [s.model_dump() for s in by_key.values()]
