"""Deterministic plan checks, run as `sf/validate` on plan PRs (ARCHITECTURE.md §5.3).

The "feature flag if multi-task" and "CD pipeline" rules need judgement or the
repo graph's deploy data; they belong to the plan critic and to Phase 3.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection

from sf.models.common import ValidationIssue
from sf.models.plan import PlannedTask, TaskKind, TaskPlan, TaskSize
from sf.models.spec import Spec
from sf.repo.cd import touches_workflows

_NO_AC_KINDS = {TaskKind.PIPELINE, TaskKind.DOCS}
_FOUNDATION_KINDS = {TaskKind.CONTRACT, TaskKind.MIGRATION}


def validate_plan(
    plan: TaskPlan,
    spec: Spec,
    *,
    spec_sha: str,
    max_tasks: int = 15,
    allow_large: bool = False,
    known_packages: Collection[str] | None = None,
    previous: TaskPlan | None = None,
    shipped: Collection[str] = (),
    changed_acs: Collection[str] = (),
    workflows_allowed: bool | None = None,
) -> list[ValidationIssue]:
    """Return every problem found. An empty list means the plan passes.

    `spec` and `spec_sha` are the merged spec the plan must be built from.
    `previous` is the last merged plan revision, used to check that keys are stable.
    `shipped` are the keys of tasks already merged or deployed: a revision keeps them
    exactly as they are (§5.5), and extends shipped work with new tasks instead.
    `changed_acs` are ACs a spec change added or rewrote: a shipped task built the old
    version, so each needs a task that isn't delivered yet.
    `workflows_allowed`: whether the repo lets SF write `.github/workflows/` (None: not
    checked).
    """
    issues: list[ValidationIssue] = []

    def add(code: str, message: str, ref: str | None = None) -> None:
        issues.append(ValidationIssue(code=code, message=message, ref=ref))

    # Spec pin
    if plan.feature != spec.front.feature:
        add("plan.feature", f"plan is for feature {plan.feature}, spec is for {spec.front.feature}")
    if not same_commit(plan.spec_sha, spec_sha):
        add("plan.spec_pin", f"plan is pinned to {plan.spec_sha}, merged spec is {spec_sha}")
    if plan.spec_version != spec.front.version:
        add(
            "plan.spec_pin",
            f"plan says spec_version {plan.spec_version}, spec is v{spec.front.version}",
        )

    # Keys
    counts = Counter(t.key for t in plan.tasks)
    by_key = {t.key: t for t in plan.tasks}
    for key, n in counts.items():
        if n > 1:
            add("plan.duplicate_key", f"{key} appears {n} times", key)
    if previous is not None:
        for old in previous.tasks:
            new = by_key.get(old.key)
            if new is None:
                add(
                    "plan.key_removed",
                    "task keys are stable: strike the task through instead of deleting it",
                    old.key,
                )
            elif not old.active and new.active:
                add("plan.key_reused", "a cancelled task's key can't be reused", old.key)
            elif old.key in shipped and not new.active:
                add("plan.shipped", "this task is merged: it can't be cancelled; add a "
                    "follow-up task to change what it did", old.key)  # fmt: skip
            elif old.key in shipped and new != old:
                changed = sorted(f for f in PlannedTask.model_fields
                                 if getattr(new, f) != getattr(old, f))  # fmt: skip
                add("plan.shipped", f"this task is merged: it can't change ({', '.join(changed)});"
                    " put further work in a new task", old.key)  # fmt: skip
        if plan.revision <= previous.revision:
            add("plan.revision", f"revision must go up from {previous.revision}")

    active = plan.active_tasks
    active_acs = {ac.id for ac in spec.active_acs}

    # Coverage and traceability
    for ac in sorted(active_acs, key=_ac_number):
        if not any(ac in t.implements for t in active):
            add("plan.coverage", "no active task implements this AC", ac)
    for t in active:
        for ac in t.implements:
            if ac not in active_acs and t.key not in shipped:  # shipped: as it was built
                add("plan.unknown_ac", f"implements {ac}, which is not an active AC", t.key)
        if not t.implements:
            if t.kind not in _NO_AC_KINDS:
                add("plan.traceability", "a task must implement at least one AC", t.key)
            elif not t.reason:
                add("plan.traceability", f"a {t.kind} task with no AC needs a reason", t.key)

    # A spec change: what changed is built again by undelivered tasks
    for ac in sorted(set(changed_acs) & active_acs, key=_ac_number):
        if not any(ac in t.implements for t in active if t.key not in shipped):
            add("plan.spec_change", "the spec changed this AC and merged tasks built the old "
                "version: an undelivered task must implement it (add a follow-up)", ac)  # fmt: skip

    # CD (§10): workflows only where the repo allows them, and only in pipeline tasks
    for t in active:
        if t.key in shipped or not touches_workflows(t.touches):
            continue
        if workflows_allowed is False:
            add("plan.workflows", "this repo doesn't let SF write .github/workflows/ "
                "(`cd.write_workflows` in .factory/config.yaml): drop the workflow from "
                "`touches` and say in the summary that people need to add it", t.key)  # fmt: skip
        elif t.kind != TaskKind.PIPELINE:
            add("plan.workflows", f"a task that changes .github/workflows/ is a pipeline task, "
                f"not {t.kind}", t.key)  # fmt: skip

    # Dependency graph
    for t in active:
        for dep in t.depends_on:
            target = by_key.get(dep)
            if dep == t.key:
                add("plan.graph", "a task can't depend on itself", t.key)
            elif target is None:
                add("plan.graph", f"depends on unknown task {dep}", t.key)
            elif not target.active:
                add("plan.graph", f"depends on cancelled task {dep}", t.key)
    cycle = _find_cycle(active)
    if cycle:
        add("plan.cycle", "dependency cycle: " + " → ".join(cycle))

    # Size
    if len(active) > max_tasks:
        add("plan.too_many_tasks", f"{len(active)} active tasks, the limit is {max_tasks}")
    if not allow_large:
        for t in active:
            if t.size is TaskSize.L:
                add("plan.size", "size L is not allowed: split the task", t.key)

    # Touches and packages
    for t in active:
        if not t.touches:
            add(
                "plan.touches", "list the paths the task will modify (needed for path locks)", t.key
            )
        if known_packages is not None and t.package not in known_packages:
            add("plan.unknown_package", f"package {t.package!r} is not in the repo graph", t.key)

    # Ordering: code that implements an AC must come after the contract/migration
    # tasks for the same AC in the same package.
    if not cycle:
        for t in active:
            if t.kind is not TaskKind.CODE:
                continue
            needed = [
                f
                for f in active
                if f.kind in _FOUNDATION_KINDS
                and f.package == t.package
                and set(f.implements) & set(t.implements)
            ]
            ancestors = _ancestors(t, by_key)
            for f in needed:
                if f.key not in ancestors:
                    add(
                        "plan.ordering",
                        f"must depend on {f.kind} task {f.key} (same package and AC)",
                        t.key,
                    )

    return issues


def same_commit(a: str, b: str) -> bool:
    """Whether two SHAs, either of them abbreviated (7+ characters), name one commit."""
    a, b = a.lower(), b.lower()
    return min(len(a), len(b)) >= 7 and (a.startswith(b) or b.startswith(a))


def _ac_number(ac_id: str) -> int:
    return int(ac_id.removeprefix("AC-"))


def _find_cycle(tasks: list[PlannedTask]) -> list[str] | None:
    graph = {t.key: [d for d in t.depends_on if d != t.key] for t in tasks}
    state: dict[str, int] = {}  # 1 = on stack, 2 = done
    stack: list[str] = []

    def visit(node: str) -> list[str] | None:
        state[node] = 1
        stack.append(node)
        for nxt in graph.get(node, []):
            if nxt not in graph:
                continue
            if state.get(nxt) == 1:
                return [*stack[stack.index(nxt) :], nxt]
            if nxt not in state and (found := visit(nxt)):
                return found
        stack.pop()
        state[node] = 2
        return None

    for key in graph:
        if key not in state and (found := visit(key)):
            return found
    return None


def _ancestors(task: PlannedTask, by_key: dict[str, PlannedTask]) -> set[str]:
    seen: set[str] = set()
    todo = list(task.depends_on)
    while todo:
        key = todo.pop()
        if key in seen or key not in by_key:
            continue
        seen.add(key)
        todo.extend(by_key[key].depends_on)
    return seen
