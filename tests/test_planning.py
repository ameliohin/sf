from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from sf.db import Pool
from sf.events.models import Event, EventKind
from sf.jobs.queue import Job, JobQueue, JobStatus
from sf.orchestrator.feature import (
    FeatureState,
    FeatureStore,
    InvalidTransition,
    TransitionConflict,
    allowed,
)
from sf.orchestrator.notes import NoteStore
from sf.orchestrator.planning import PlanningFlow
from sf.orchestrator.router import route

S = FeatureState
REPO = "o/r"


@pytest.fixture
def flow(pool: Pool) -> PlanningFlow:
    return PlanningFlow(FeatureStore(pool), JobQueue(pool), NoteStore(pool))


def job(kind: str, number: int, *, actor: str | None = "alexander", jid: int = 1) -> Job:
    now = datetime.now(UTC)
    return Job(
        id=jid, kind=kind, key=None, status=JobStatus.RUNNING, priority=0, attempts=1,
        max_attempts=5, run_after=now, locked_by="w", locked_until=None, last_error=None,
        result=None, created_at=now, finished_at=None,
        payload={"repo": REPO, "number": number, "actor": actor},
    )  # fmt: skip


async def draft_jobs(pool: Pool) -> list[Job]:
    return [j for j in await JobQueue(pool).list() if j.kind == "spec.draft"]


# ---- state machine and store -----------------------------------------------------------


def test_allowed_transitions() -> None:
    assert allowed(S.DRAFT, S.TRIAGE) and not allowed(S.DRAFT, S.SPEC_DRAFTING)
    assert allowed(S.DRAFT, S.CANCELLED)
    assert allowed(S.TRIAGE, S.SPEC_DRAFTING)
    assert allowed(S.SPEC_APPROVAL, S.DECOMPOSING)
    assert not allowed(S.TRIAGE, S.DECOMPOSING)
    assert allowed(S.PLAN_REVIEW, S.BLOCKED_HUMAN) and allowed(S.NEEDS_INFO, S.CANCELLED)
    assert not allowed(S.DONE, S.CANCELLED) and not allowed(S.CANCELLED, S.TRIAGE)
    assert not allowed(S.BLOCKED_HUMAN, S.BLOCKED_HUMAN)


async def test_new_features_are_numbered_drafts(pool: Pool) -> None:
    store = FeatureStore(pool)
    first = await store.new(REPO, "  Tags ", "Users want tags.", created_by="alexander")
    second = await store.new("o/other", "Export", created_by="bob")
    assert second.number == first.number + 1  # one sequence across repos
    assert (first.state, first.title, first.owner, first.created_by) == (
        S.DRAFT, "Tags", "alexander", "alexander",
    )  # fmt: skip
    assert await store.by_number(second.number) == second
    assert await store.by_number(999) is None
    with pytest.raises(ValueError, match="title"):
        await store.new(REPO, "  ", created_by="alexander")
    assert [
        (t.from_state, t.to_state, t.reason) for t in await store.history(REPO, first.number)
    ] == [(None, S.DRAFT, "created by alexander")]


async def test_start_transition_conflict_history(pool: Pool) -> None:
    store = FeatureStore(pool)
    draft = await store.new(REPO, "Tags", created_by="alexander")
    feature = await store.start(draft, actor="alexander")
    assert feature.state == S.TRIAGE and feature.started_by == "alexander"
    with pytest.raises(TransitionConflict):
        await store.start(draft, actor="bob")  # stale copy: no longer a draft

    moved = await store.transition(feature, S.SPEC_DRAFTING, reason="go", data={"k": 1})
    assert moved.state == S.SPEC_DRAFTING and moved.data == {"k": 1}
    with pytest.raises(TransitionConflict):
        await store.transition(feature, S.NEEDS_INFO, reason="stale copy")  # still says triage
    with pytest.raises(InvalidTransition):
        await store.transition(moved, S.DONE, reason="skip ahead")
    assert [(t.from_state, t.to_state) for t in await store.history(REPO, draft.number)] == [
        (None, S.DRAFT),
        (S.DRAFT, S.TRIAGE),
        (S.TRIAGE, S.SPEC_DRAFTING),
    ]
    assert [f.number for f in await store.active(REPO)] == [draft.number]


async def test_edit_keeps_state_and_entry_time(pool: Pool) -> None:
    store = FeatureStore(pool)
    feature = await store.new(REPO, "Tags", "old", created_by="alexander")
    edited = await store.edit(feature, title="Tags v2", description="  new text  ")
    assert (edited.title, edited.description) == ("Tags v2", "new text")
    assert edited.updated_at == feature.updated_at  # it marks when the state was entered
    with pytest.raises(ValueError, match="title"):
        await store.edit(feature, title="", description="x")


async def test_notes_are_posted_once_per_marker(pool: Pool) -> None:
    store, notes = FeatureStore(pool), NoteStore(pool)
    feature = await store.new(REPO, "Tags", created_by="alexander")
    assert await notes.post(REPO, feature.number, "Spec ready", kind="question", marker="m1")
    assert not await notes.post(REPO, feature.number, "Spec ready again", marker="m1")
    assert await notes.post(REPO, feature.number, "T1 done", kind="success", task_key="T1")
    found = await notes.for_feature(REPO, feature.number)
    assert [(n.body, n.kind, n.task_key) for n in found] == [
        ("Spec ready", "question", None),
        ("T1 done", "success", "T1"),
    ]


# ---- routing ---------------------------------------------------------------------------


def event(kind: EventKind, **payload: Any) -> Event:
    return Event(
        id="e1", kind=kind, source="poll", repo=REPO, number=7, actor="ameliohin",
        occurred_at=datetime.now(UTC), payload={"author_association": "OWNER", **payload},
    )  # fmt: skip


def test_github_no_longer_starts_or_controls_features() -> None:
    assert route(event(EventKind.LABEL_ADDED, label="sf:feature", is_pr=False)) == []
    for command in ("/sf start", "/sf cancel", "/sf retry", "/sf ping"):
        assert route(event(EventKind.COMMENT_CREATED, body=command)) == []


# ---- the flow --------------------------------------------------------------------------


async def test_start_drafts_and_repeats_change_nothing(flow: PlanningFlow, pool: Pool) -> None:
    feature = await flow.store.new(REPO, "Tags", "Users want tags.", created_by="alexander")
    n = feature.number
    assert await flow.start(job("feature.start", n)) == {"state": "spec_drafting"}
    [draft] = await draft_jobs(pool)
    assert draft.payload == {"repo": REPO, "number": n}
    history = await flow.store.history(REPO, n)
    assert [t.reason for t in history][-2:] == [
        "started by alexander",
        "triage skipped (not built yet)",
    ]

    # A repeat (a double click, or a retried job) changes nothing and enqueues nothing.
    assert await flow.start(job("feature.start", n)) == {"ignored": "already spec_drafting"}
    assert len(await draft_jobs(pool)) == 1
    assert await flow.start(job("feature.start", 999)) == {"ignored": "no such feature"}


async def test_cancel_then_restart(flow: PlanningFlow, pool: Pool) -> None:
    feature = await flow.store.new(REPO, "Tags", created_by="alexander")
    n = feature.number
    assert await flow.cancel(job("feature.cancel", n)) == {"state": "cancelled"}  # a draft
    assert await flow.cancel(job("feature.cancel", n)) == {"ignored": "not an active feature"}

    await flow.start(job("feature.start", n, actor="bob"))
    assert len(await draft_jobs(pool)) == 1
    await flow.cancel(job("feature.cancel", n))
    await flow.start(job("feature.start", n))
    assert len(await draft_jobs(pool)) == 2  # the restart drafts again
    history = await flow.store.history(REPO, n)
    assert [t.to_state for t in history] == [
        S.DRAFT, S.CANCELLED, S.TRIAGE, S.SPEC_DRAFTING, S.CANCELLED, S.TRIAGE, S.SPEC_DRAFTING,
    ]  # fmt: skip
    assert "restarted by bob" in [t.reason for t in history]


async def test_retry_resumes_a_blocked_feature(flow: PlanningFlow, pool: Pool) -> None:
    feature = await flow.store.new(REPO, "Tags", created_by="alexander")
    await flow.start(job("feature.start", feature.number))
    assert await flow.retry(job("feature.retry", feature.number)) == {"ignored": "not blocked"}
    current = await flow.store.by_number(feature.number)
    assert current is not None
    await flow.store.transition(
        current, S.BLOCKED_HUMAN, reason="needs answers",
        data={"blocked_from": S.SPEC_DRAFTING.value},
    )  # fmt: skip
    assert await flow.retry(job("feature.retry", feature.number)) == {"state": "spec_drafting"}
    assert len(await draft_jobs(pool)) == 2  # drafting again
    assert (await flow.store.history(REPO, feature.number))[-1].reason == "retried by alexander"
