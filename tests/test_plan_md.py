from __future__ import annotations

import pytest

from sf.models.plan import TaskPlan, TaskStatus
from sf.pipelines.planning.plan_md import (
    GENERATED_END,
    GENERATED_START,
    PlanParseError,
    parse_plan,
    render_plan,
)

from .conftest import make_plan, task


def test_round_trip(good_plan: TaskPlan) -> None:
    text = render_plan(good_plan, spec_ac_ids=["AC-1", "AC-2", "AC-3"])
    assert parse_plan(text) == good_plan


def test_rendered_summary(good_plan: TaskPlan) -> None:
    text = render_plan(good_plan, spec_ac_ids=["AC-1", "AC-2", "AC-3", "AC-4"])
    assert GENERATED_START in text and GENERATED_END in text
    assert "| T2 | code | services/export | AC-1, AC-2 | T1 | M |" in text
    assert "  T1 --> T2" in text and "  T1 --> T3" in text
    assert "\n  T4\n" in text  # isolated node
    assert "AC-1 ✅ T1, T2" in text
    assert "AC-4 ❌ not covered" in text


def test_numeric_sha_survives_yaml() -> None:
    plan = make_plan(task("T1"), spec_sha="0123456789")
    assert parse_plan(render_plan(plan)).spec_sha == "0123456789"


def test_cancelled_task_round_trip() -> None:
    plan = make_plan(task("T1"), task("T2", status="cancelled"))
    text = render_plan(plan)
    assert "### ~~T2: Task T2~~" in text
    assert "Cancelled: T2" in text
    assert parse_plan(text).tasks[1].status is TaskStatus.CANCELLED


def test_human_edit_is_parsed(good_plan: TaskPlan) -> None:
    text = render_plan(good_plan).replace("- size: M", "- size: S")
    text = text.replace(
        "- depends_on: T1\n- size: S\n\n**Acceptance**\n- Writes CSV in chunks",
        "- depends_on: T1\n- size: S\n\n**Acceptance**\n- Writes CSV in chunks\n- Escapes commas",
    )
    parsed = parse_plan(text)
    t2 = parsed.task("T2")
    assert t2 is not None
    assert t2.size == "S"
    assert t2.acceptance == ["Writes CSV in chunks", "Escapes commas"]


def test_generated_block_is_ignored(good_plan: TaskPlan) -> None:
    text = render_plan(good_plan).replace("| T2 | code |", "| T2 | garbage |")
    assert parse_plan(text) == good_plan


def test_unknown_field() -> None:
    text = render_plan(make_plan(task("T1"))).replace("- size: S", "- size: S\n- owner: me")
    with pytest.raises(PlanParseError, match="unknown field 'owner'"):
        parse_plan(text)


def test_bad_values_name_the_task() -> None:
    text = render_plan(make_plan(task("T1"), task("T2"))).replace(
        "### T2: Task T2\n- kind: code", "### T2: Task T2\n- kind: refactor"
    )
    with pytest.raises(PlanParseError, match=r"tasks\.T2\.kind"):
        parse_plan(text)


def test_missing_tasks_section() -> None:
    text = "---\nfeature: 1\nspec_version: 1\nspec_sha: abcdef1\nrevision: 1\n---\n# Plan: X\n"
    with pytest.raises(PlanParseError, match="Tasks"):
        parse_plan(text)
