from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, cast
from urllib.parse import unquote

import pytest

from sf.db import Pool
from sf.events.models import Event, EventKind
from sf.github.client import GitHubClient, Page
from sf.github.errors import GitHubError
from sf.github.issues import Issues, replace_status_block
from sf.jobs.queue import Job, JobQueue, JobStatus
from sf.orchestrator.feature import (
    FeatureState,
    FeatureStore,
    InvalidTransition,
    TransitionConflict,
    allowed,
)
from sf.orchestrator.planning import PlanningFlow
from sf.orchestrator.router import route

S = FeatureState
REPO = "o/r"
BASE = f"/repos/{REPO}"


class FakeGitHub:
    """The issue endpoints the planning flow uses, kept in memory."""

    def __init__(self) -> None:
        self.issues: dict[int, dict[str, Any]] = {}
        self.repo_labels: set[str] = {"bug", "sf:feature"}
        self.events: dict[int, list[dict[str, Any]]] = {}
        self.comments: dict[int, list[dict[str, Any]]] = {}
        self.permissions = {"ameliohin": "admin", "reader": "read"}
        self.writes: list[tuple[str, str]] = []

    def issue(self, number: int, *, labels: list[str] = (), **extra: Any) -> dict[str, Any]:  # type: ignore[assignment]
        self.issues[number] = {
            "number": number,
            "title": f"Feature {number}",
            "body": "Users want tags.",
            "state": "open",
            "labels": [{"name": n} for n in labels],
            **extra,
        }
        return self.issues[number]

    def labeled(self, number: int, label: str, actor: str) -> None:
        self.events.setdefault(number, []).append(
            {"event": "labeled", "label": {"name": label}, "actor": {"login": actor}}
        )

    def labels_of(self, number: int) -> list[str]:
        return sorted(lbl["name"] for lbl in self.issues[number]["labels"])

    # GitHubClient surface
    async def get(self, url: str, *, params: Any = None, etag: Any = None) -> Page:
        parts = url.removeprefix(BASE + "/").split("/")
        if parts[0] == "issues" and len(parts) == 2:
            return Page(200, self.issues[int(parts[1])])
        if parts[0] == "collaborators":
            if parts[1] not in self.permissions:
                raise GitHubError("not a collaborator", status=404)
            return Page(200, {"permission": self.permissions[parts[1]]})
        raise AssertionError(f"GET {url}")

    async def get_all(self, url: str, *, params: Any = None) -> list[Any]:
        parts = url.removeprefix(BASE + "/").split("/")
        if parts == ["labels"]:
            return [{"name": n} for n in sorted(self.repo_labels)]
        if parts[0] == "issues" and parts[2] == "events":
            return self.events.get(int(parts[1]), [])
        if parts[0] == "issues" and parts[2] == "comments":
            return self.comments.get(int(parts[1]), [])
        raise AssertionError(f"GET* {url}")

    async def post(self, url: str, json: Any) -> Any:
        parts = url.removeprefix(BASE + "/").split("/")
        self.writes.append(("POST", url))
        if parts == ["labels"]:
            self.repo_labels.add(json["name"])
            return json
        number = int(parts[1])
        if parts[2] == "labels":
            for name in json["labels"]:
                assert name in self.repo_labels, f"label {name} was never created"
                self.issues[number]["labels"].append({"name": name})
            return self.issues[number]["labels"]
        if parts[2] == "comments":
            comment = {"id": len(self.comments.get(number, [])) + 1, **json}
            self.comments.setdefault(number, []).append(comment)
            return comment
        raise AssertionError(f"POST {url}")

    async def request(self, method: str, url: str, *, json: Any = None, **_: Any) -> Page:
        parts = url.removeprefix(BASE + "/").split("/", 3)
        self.writes.append((method, url))
        number = int(parts[1])
        if method == "DELETE" and parts[2] == "labels":
            name = unquote(parts[3])
            self.issues[number]["labels"] = [
                lbl for lbl in self.issues[number]["labels"] if lbl["name"] != name
            ]
            return Page(200, [])
        if method == "PATCH":
            self.issues[number].update(json)
            return Page(200, self.issues[number])
        raise AssertionError(f"{method} {url}")


@pytest.fixture
def gh() -> FakeGitHub:
    return FakeGitHub()


@pytest.fixture
def flow(pool: Pool, gh: FakeGitHub) -> PlanningFlow:
    return PlanningFlow(
        FeatureStore(pool), JobQueue(pool), lambda repo: Issues(cast(GitHubClient, gh), repo)
    )


def job(kind: str, number: int, *, via: str = "label", actor: str | None = None) -> Job:
    now = datetime.now(UTC)
    return Job(
        id=1, kind=kind, key=None, status=JobStatus.RUNNING, priority=0, attempts=1,
        max_attempts=5, run_after=now, locked_by="w", locked_until=None, last_error=None,
        result=None, created_at=now, finished_at=None,
        payload={"repo": REPO, "number": number, "via": via, "actor": actor},
    )  # fmt: skip


async def draft_jobs(pool: Pool) -> list[Job]:
    return [j for j in await JobQueue(pool).list() if j.kind == "spec.draft"]


# ---- state machine ---------------------------------------------------------------------


def test_allowed_transitions() -> None:
    assert allowed(S.TRIAGE, S.SPEC_DRAFTING)
    assert allowed(S.SPEC_APPROVAL, S.DECOMPOSING)
    assert not allowed(S.TRIAGE, S.DECOMPOSING)
    assert allowed(S.PLAN_REVIEW, S.BLOCKED_HUMAN) and allowed(S.NEEDS_INFO, S.CANCELLED)
    assert not allowed(S.DONE, S.CANCELLED) and not allowed(S.CANCELLED, S.TRIAGE)
    assert not allowed(S.BLOCKED_HUMAN, S.BLOCKED_HUMAN)


async def test_store_create_transition_conflict_history(pool: Pool) -> None:
    store = FeatureStore(pool)
    feature = await store.create(REPO, 5, "Tags", actor="ameliohin", reason="started")
    assert feature and feature.state == S.TRIAGE
    assert await store.create(REPO, 5, "Tags", actor="x", reason="again") is None

    moved = await store.transition(feature, S.SPEC_DRAFTING, reason="go", data={"k": 1})
    assert moved.state == S.SPEC_DRAFTING and moved.data == {"k": 1}
    with pytest.raises(TransitionConflict):
        await store.transition(feature, S.NEEDS_INFO, reason="stale copy")  # still says triage
    with pytest.raises(InvalidTransition):
        await store.transition(moved, S.DONE, reason="skip ahead")
    assert [(t.from_state, t.to_state) for t in await store.history(REPO, 5)] == [
        (None, S.TRIAGE),
        (S.TRIAGE, S.SPEC_DRAFTING),
    ]
    assert [f.number for f in await store.active(REPO)] == [5]


def test_status_block_is_appended_then_replaced_in_place() -> None:
    block1 = "<!-- sf:status -->\nA\n<!-- /sf:status -->"
    block2 = "<!-- sf:status -->\nB\n<!-- /sf:status -->"
    body = replace_status_block("Users want tags.", block1)
    assert body == f"Users want tags.\n\n{block1}\n"
    edited = body + "\nMore context added later by a human."
    assert replace_status_block(edited, block2) == edited.replace(block1, block2)
    assert replace_status_block(None, block1) == block1 + "\n"


# ---- routing ---------------------------------------------------------------------------


def event(kind: EventKind, **payload: Any) -> Event:
    return Event(
        id="e1", kind=kind, source="poll", repo=REPO, number=7, actor="ameliohin",
        occurred_at=datetime.now(UTC), payload={"author_association": "OWNER", **payload},
    )  # fmt: skip


def test_routing_feature_label_and_commands() -> None:
    [spec] = route(event(EventKind.LABEL_ADDED, label="sf:feature", is_pr=False))
    assert spec.kind == "feature.start" and spec.payload["via"] == "label"
    assert spec.payload["actor"] is None  # the handler looks it up
    assert route(event(EventKind.LABEL_ADDED, label="sf:feature", is_pr=True)) == []
    assert route(event(EventKind.LABEL_ADDED, label="bug", is_pr=False)) == []
    [start] = route(event(EventKind.COMMENT_CREATED, body="/sf start"))
    assert start.payload == {
        "repo": REPO, "number": 7, "actor": "ameliohin", "via": "command", "event_id": "e1",
    }  # fmt: skip
    [cancel] = route(event(EventKind.COMMENT_CREATED, body="/sf cancel"))
    assert cancel.kind == "feature.cancel"


# ---- the flow --------------------------------------------------------------------------


async def test_label_from_a_writer_starts_planning(
    flow: PlanningFlow, gh: FakeGitHub, pool: Pool
) -> None:
    gh.issue(7, labels=["sf:feature", "bug"])
    gh.labeled(7, "sf:feature", "ameliohin")
    assert await flow.start(job("feature.start", 7)) == {"state": "spec_drafting"}

    assert gh.labels_of(7) == ["bug", "sf:feature", "sf:state/spec_drafting"]
    body = gh.issues[7]["body"]
    assert body.startswith("Users want tags.\n\n<!-- sf:status -->")
    assert "**State:** spec drafting" in body and "started by @ameliohin" in body
    assert "last step: triage skipped" in body
    [draft] = await draft_jobs(pool)
    assert draft.payload == {"repo": REPO, "number": 7}

    # A repeat (another event, or a retry) changes nothing and enqueues nothing.
    gh.writes.clear()
    assert await flow.start(job("feature.start", 7)) == {"state": "spec_drafting"}
    assert len(await draft_jobs(pool)) == 1
    assert gh.writes == []  # labels and status block already right


async def test_only_writers_can_start(flow: PlanningFlow, gh: FakeGitHub, pool: Pool) -> None:
    gh.issue(8, labels=["sf:feature"])
    gh.labeled(8, "sf:feature", "reader")
    result = await flow.start(job("feature.start", 8))
    assert result == {"ignored": "reader can't start features"}
    await flow.start(job("feature.start", 8))
    assert len(gh.comments[8]) == 1  # told once
    assert "@reader can't start planning" in gh.comments[8][0]["body"]
    assert await FeatureStore(pool).get(REPO, 8) is None

    gh.issue(9, labels=["sf:feature"])
    gh.labeled(9, "sf:feature", "orgmeliohin-software-factory[bot]")
    assert "ignored" in await flow.start(job("feature.start", 9))
    assert 9 not in gh.comments  # our own label: silent


async def test_command_start_adds_the_label_and_cancel_then_restart(
    flow: PlanningFlow, gh: FakeGitHub, pool: Pool
) -> None:
    gh.issue(10)
    await flow.start(job("feature.start", 10, via="command", actor="ameliohin"))
    assert gh.labels_of(10) == ["sf:feature", "sf:state/spec_drafting"]

    assert await flow.cancel(job("feature.cancel", 10, actor="ameliohin")) == {"state": "cancelled"}
    assert gh.labels_of(10) == ["sf:feature", "sf:state/cancelled"]
    assert "cancelled by @ameliohin" in gh.issues[10]["body"]

    await flow.start(job("feature.start", 10, via="command", actor="ameliohin"))
    assert gh.labels_of(10) == ["sf:feature", "sf:state/spec_drafting"]
    assert len(await draft_jobs(pool)) == 2  # the restart drafts again
    history = await FeatureStore(pool).history(REPO, 10)
    assert [t.to_state for t in history] == [
        S.TRIAGE, S.SPEC_DRAFTING, S.CANCELLED, S.TRIAGE, S.SPEC_DRAFTING,
    ]  # fmt: skip


async def test_closed_issues_and_pull_requests_are_ignored(
    flow: PlanningFlow, gh: FakeGitHub
) -> None:
    gh.issue(11, state="closed")
    assert await flow.start(job("feature.start", 11)) == {"ignored": "issue is closed"}
    gh.issue(12, pull_request={"url": "x"})
    assert await flow.start(job("feature.start", 12)) == {"ignored": "pull request"}
