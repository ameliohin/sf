from __future__ import annotations

from sf.models.common import ValidationIssue
from sf.models.plan import TaskPlan
from sf.models.spec import Spec
from sf.pipelines.planning.plan_validation import validate_plan

from .conftest import SPEC_SHA, make_plan, task


def check(plan: TaskPlan, spec: Spec, **kwargs: object) -> list[ValidationIssue]:
    return validate_plan(plan, spec, spec_sha=SPEC_SHA, **kwargs)  # type: ignore[arg-type]


def codes(issues: list[ValidationIssue]) -> list[str]:
    return sorted(i.code for i in issues)


def test_good_plan_passes(good_plan: TaskPlan, spec: Spec) -> None:
    assert check(good_plan, spec, known_packages={"apps/web", "services/export"}) == []


def test_spec_pin(good_plan: TaskPlan, spec: Spec) -> None:
    issues = validate_plan(good_plan, spec, spec_sha="ffffffffffff")
    assert codes(issues) == ["plan.spec_pin"]


def test_coverage(spec: Spec) -> None:
    plan = make_plan(task("T1", implements=["AC-1", "AC-2"]))
    issues = check(plan, spec)
    assert codes(issues) == ["plan.coverage"]
    assert issues[0].ref == "AC-3"


def test_removed_ac_needs_no_coverage(spec_md: str) -> None:
    from sf.models.spec import parse_spec

    spec = parse_spec(spec_md.replace("### AC-3: Export button", "### ~~AC-3: Export button~~"))
    plan = make_plan(task("T1", implements=["AC-1", "AC-2"]))
    assert check(plan, spec) == []


def test_traceability(spec: Spec) -> None:
    plan = make_plan(
        task("T1", implements=["AC-1", "AC-2", "AC-3"]),
        task("T2", implements=[]),
        task("T3", kind="docs", implements=[]),
        task("T4", implements=["AC-9"]),
    )
    issues = check(plan, spec)
    assert codes(issues) == ["plan.traceability", "plan.traceability", "plan.unknown_ac"]
    assert {i.ref for i in issues} == {"T2", "T3", "T4"}


def test_graph_errors(spec: Spec) -> None:
    plan = make_plan(
        task("T1", implements=["AC-1", "AC-2", "AC-3"], depends_on=["T1"]),
        task("T2", depends_on=["T9"]),
        task("T3", depends_on=["T4"]),
        task("T4", status="cancelled"),
    )
    assert codes(check(plan, spec)) == ["plan.graph", "plan.graph", "plan.graph"]


def test_cycle(spec: Spec) -> None:
    plan = make_plan(
        task("T1", implements=["AC-1", "AC-2", "AC-3"], depends_on=["T3"]),
        task("T2", depends_on=["T1"]),
        task("T3", depends_on=["T2"]),
    )
    issues = check(plan, spec)
    assert codes(issues) == ["plan.cycle"]
    assert "T1 → T3 → T2 → T1" in issues[0].message


def test_size_and_count(spec: Spec) -> None:
    plan = make_plan(task("T1", implements=["AC-1", "AC-2", "AC-3"], size="L"), task("T2"))
    assert codes(check(plan, spec, max_tasks=1)) == ["plan.size", "plan.too_many_tasks"]
    assert check(plan, spec, max_tasks=2, allow_large=True) == []


def test_touches_and_packages(spec: Spec) -> None:
    plan = make_plan(task("T1", implements=["AC-1", "AC-2", "AC-3"], touches=[], package="x"))
    assert codes(check(plan, spec, known_packages={"services/export"})) == [
        "plan.touches",
        "plan.unknown_package",
    ]


def test_code_must_follow_contract(spec: Spec) -> None:
    plan = make_plan(
        task("T1", kind="contract", implements=["AC-1"]),
        task("T2", implements=["AC-1", "AC-2", "AC-3"]),
    )
    issues = check(plan, spec)
    assert codes(issues) == ["plan.ordering"]
    assert issues[0].ref == "T2"

    transitive = make_plan(
        task("T1", kind="migration", implements=["AC-1"]),
        task("T2", kind="docs", implements=[], reason="docs", depends_on=["T1"]),
        task("T3", implements=["AC-1", "AC-2", "AC-3"], depends_on=["T2"]),
    )
    assert check(transitive, spec) == []


def test_keys_stable_across_revisions(good_plan: TaskPlan, spec: Spec) -> None:
    dropped = make_plan(*good_plan.tasks[:3], revision=2)
    assert codes(check(dropped, spec, previous=good_plan)) == ["plan.key_removed"]

    cancelled = good_plan.model_copy(deep=True)
    cancelled.tasks[3].status = "cancelled"  # type: ignore[assignment]
    revived = good_plan.model_copy(update={"revision": 3})
    assert codes(check(revived, spec, previous=cancelled)) == ["plan.key_reused"]

    same_revision = good_plan.model_copy()
    assert codes(check(same_revision, spec, previous=good_plan)) == ["plan.revision"]


def test_duplicate_keys(spec: Spec) -> None:
    plan = make_plan(task("T1", implements=["AC-1", "AC-2", "AC-3"]), task("T1"))
    assert "plan.duplicate_key" in codes(check(plan, spec))


def test_shipped_tasks_stay_as_they_are(good_plan: TaskPlan, spec: Spec) -> None:
    """A merged task can't be cancelled or changed by a revision; untouched, it passes."""
    kept = good_plan.model_copy(update={"revision": 2})
    assert check(kept, spec, previous=good_plan, shipped={"T1"}) == []

    cancelled = kept.model_copy(deep=True)
    cancelled.tasks[0].status = "cancelled"  # type: ignore[assignment]
    issues = check(cancelled, spec, previous=good_plan, shipped={"T1"})
    assert ("plan.shipped", "T1") in [(i.code, i.ref) for i in issues]
    assert "can't be cancelled" in next(i.message for i in issues if i.code == "plan.shipped")

    changed = kept.model_copy(deep=True)
    changed.tasks[0].title = "Something else"
    changed.tasks[1].title = "Fine: T2 isn't shipped"
    issues = check(changed, spec, previous=good_plan, shipped={"T1"})
    assert [(i.code, i.ref) for i in issues] == [("plan.shipped", "T1")]
    assert "can't change (title)" in issues[0].message


def test_a_spec_change_is_built_by_undelivered_tasks(
    good_plan: TaskPlan, spec: Spec, spec_md: str
) -> None:
    """An AC the spec changed needs a task that isn't merged: merged ones built the old one."""
    from sf.models.spec import parse_spec

    rev2 = good_plan.model_copy(update={"revision": 2})
    issues = check(rev2, spec, previous=good_plan, shipped={"T1", "T2"}, changed_acs={"AC-1"})
    assert [(i.code, i.ref) for i in issues] == [("plan.spec_change", "AC-1")]
    # T3 hasn't started: the AC it implements may change under it.
    assert check(rev2, spec, previous=good_plan, shipped={"T1"}, changed_acs={"AC-3"}) == []
    follow_up = make_plan(*good_plan.tasks, task("T5", implements=["AC-1"], depends_on=["T2"]),
                          revision=2)  # fmt: skip
    assert check(follow_up, spec, previous=good_plan, shipped={"T1", "T2"},
                 changed_acs={"AC-1"}) == []  # fmt: skip

    # A removed AC: a merged task still lists it, as it was built.
    removed = parse_spec(spec_md.replace("### AC-3: Export button", "### ~~AC-3: Export button~~"))
    assert check(rev2, removed, previous=good_plan, shipped={"T3"}) == []
    assert codes(check(rev2, removed, previous=good_plan)) == ["plan.unknown_ac"]
