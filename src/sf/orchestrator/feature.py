"""The feature state machine (ARCHITECTURE.md §4.1) and its Postgres store.

Features are the factory's own (§2): created in the UI as drafts, numbered from the
`feature_numbers` sequence, and started from there.

Transitions use optimistic concurrency: `UPDATE … WHERE state = <from>`. If two
workers race, one wins and the other gets `TransitionConflict` and re-reads.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any

from psycopg.types.json import Jsonb
from pydantic import BaseModel

from sf.db import Pool


class FeatureState(StrEnum):
    DRAFT = "draft"
    TRIAGE = "triage"
    NEEDS_INFO = "needs_info"
    SPEC_DRAFTING = "spec_drafting"
    SPEC_REVIEW = "spec_review"
    SPEC_APPROVAL = "spec_approval"
    DECOMPOSING = "decomposing"
    PLAN_REVIEW = "plan_review"
    PLAN_APPROVAL = "plan_approval"
    IN_DELIVERY = "in_delivery"
    VERIFYING = "verifying"
    DONE = "done"
    BLOCKED_HUMAN = "blocked_human"
    CANCELLED = "cancelled"

    @property
    def display(self) -> str:
        # The review states are the critic's: people review in the approval states.
        named = {"spec_review": "spec critic", "plan_review": "plan critic"}
        return named.get(self.value, self.value.replace("_", " "))


S = FeatureState
_DIAGRAM: dict[FeatureState, set[FeatureState]] = {
    S.DRAFT: {S.TRIAGE},
    S.TRIAGE: {S.NEEDS_INFO, S.SPEC_DRAFTING},
    S.NEEDS_INFO: {S.TRIAGE},
    S.SPEC_DRAFTING: {S.SPEC_REVIEW},
    S.SPEC_REVIEW: {S.SPEC_DRAFTING, S.SPEC_APPROVAL},
    S.SPEC_APPROVAL: {S.SPEC_DRAFTING, S.DECOMPOSING},
    S.DECOMPOSING: {S.PLAN_REVIEW},
    S.PLAN_REVIEW: {S.DECOMPOSING, S.PLAN_APPROVAL},
    S.PLAN_APPROVAL: {S.DECOMPOSING, S.IN_DELIVERY},
    S.IN_DELIVERY: {S.SPEC_DRAFTING, S.DECOMPOSING, S.VERIFYING},
    S.VERIFYING: {S.DECOMPOSING, S.DONE},
    S.DONE: set(),
    S.BLOCKED_HUMAN: set(),  # resumed by a retry into the state it was blocked in
    S.CANCELLED: set(),
}
TERMINAL = frozenset({S.DONE, S.CANCELLED})
PLANNING = frozenset({S.SPEC_DRAFTING, S.SPEC_REVIEW, S.SPEC_APPROVAL, S.DECOMPOSING,
                      S.PLAN_REVIEW, S.PLAN_APPROVAL})  # fmt: skip
"""While a feature with tasks is here, a re-plan or spec change is open: its tasks wait."""
ACTIVE_STATES = [s for s in FeatureState if s not in TERMINAL and s != S.DRAFT]
"""States SF works on: a draft waits for someone to start it."""


def allowed(src: FeatureState, dst: FeatureState) -> bool:
    """Diagram edges, plus: any non-terminal state may block or be cancelled."""
    if dst in _DIAGRAM[src]:
        return True
    return src not in TERMINAL and dst in (S.BLOCKED_HUMAN, S.CANCELLED) and src != dst


class InvalidTransition(ValueError):
    pass


class TransitionConflict(RuntimeError):
    """The feature was not in the expected state any more (another worker moved it)."""


class Feature(BaseModel):
    repo: str
    number: int
    title: str
    state: FeatureState
    description: str = ""
    created_by: str | None = None  # factory usernames
    owner: str | None = None  # the feature_owner role (§6.2)
    started_by: str | None = None
    spec_version: int | None = None
    plan_revision: int | None = None
    cost_usd: Decimal = Decimal(0)
    data: dict[str, Any] = {}
    created_at: datetime
    updated_at: datetime
    paused_at: datetime | None = None
    paused_by: str | None = None
    needs: list[int] = []  # features whose code must be on `main` before this is planned
    starts_when_ready_by: str | None = None  # a draft that starts by itself, as this person

    @property
    def ref(self) -> str:
        return f"F-{self.number}"

    @property
    def blocked_from(self) -> FeatureState | None:
        """The state a `blocked_human` feature resumes in."""
        if self.state != S.BLOCKED_HUMAN:
            return None
        return FeatureState(self.data.get("blocked_from", S.TRIAGE.value))


class Transition(BaseModel):
    from_state: FeatureState | None
    to_state: FeatureState
    reason: str
    actor: str | None
    at: datetime


class FeatureStore:
    def __init__(self, pool: Pool) -> None:
        self.pool = pool

    async def get(self, repo: str, number: int) -> Feature | None:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT * FROM features WHERE repo = %s AND number = %s", (repo, number)
            )
            row = await cur.fetchone()
        return Feature.model_validate(row) if row else None

    async def by_number(self, number: int) -> Feature | None:
        """Feature numbers come from one sequence, so a number alone finds the feature."""
        async with self.pool.connection() as conn:
            cur = await conn.execute("SELECT * FROM features WHERE number = %s", (number,))
            row = await cur.fetchone()
        return Feature.model_validate(row) if row else None

    async def new(
        self, repo: str, title: str, description: str = "", *, created_by: str | None
    ) -> Feature:
        """A new feature in `draft`, owned by whoever created it. SF doesn't act on it
        until it is started."""
        title, description = title.strip(), description.strip()
        if not title:
            raise ValueError("a feature needs a title")
        async with self.pool.connection() as conn, conn.transaction():
            cur = await conn.execute(
                "INSERT INTO features (repo, number, title, description, state, created_by,"
                " owner) VALUES (%s, nextval('feature_numbers'), %s, %s, %s, %s, %s) RETURNING *",
                (repo, title, description, S.DRAFT.value, created_by, created_by),
            )
            row = await cur.fetchone()
            assert row is not None
            await self._record(
                conn, repo, row["number"], None, S.DRAFT, f"created by {created_by}", created_by
            )
        return Feature.model_validate(row)

    async def start(self, feature: Feature, *, actor: str | None) -> Feature:
        """`draft` → `triage`, or a cancelled or finished feature started again."""
        if feature.state in TERMINAL:
            return await self.restart(feature, actor=actor, reason=f"restarted by {actor}")
        async with self.pool.connection() as conn, conn.transaction():
            cur = await conn.execute(
                "UPDATE features SET state = %s, started_by = %s, starts_when_ready_by = NULL,"
                " updated_at = now() WHERE repo = %s AND number = %s AND state = %s RETURNING *",
                (S.TRIAGE.value, actor, feature.repo, feature.number, S.DRAFT.value),
            )
            row = await cur.fetchone()
            if row is None:
                raise TransitionConflict(f"F-{feature.number} is no longer a draft")
            await self._record(
                conn, feature.repo, feature.number, S.DRAFT, S.TRIAGE, f"started by {actor}", actor
            )
        return Feature.model_validate(row)

    async def set_needs(self, feature: Feature, needs: list[int]) -> Feature:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "UPDATE features SET needs = %s WHERE repo = %s AND number = %s RETURNING *",
                (sorted(set(needs)), feature.repo, feature.number),
            )
            row = await cur.fetchone()
        assert row is not None
        return Feature.model_validate(row)

    async def wait_to_start(self, feature: Feature, by: str | None) -> Feature:
        """Mark a draft to start by itself once its needs are delivered (`by`: as whom), or
        stop waiting (None). Leaves `updated_at` alone: it marks when the state was entered."""
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "UPDATE features SET starts_when_ready_by = %s WHERE repo = %s AND number = %s"
                " AND state = %s RETURNING *",
                (by, feature.repo, feature.number, S.DRAFT.value),
            )
            row = await cur.fetchone()
        if row is None:
            raise TransitionConflict(f"F-{feature.number} is no longer a draft")
        return Feature.model_validate(row)

    async def waiting_to_start(self, repo: str) -> list[Feature]:
        """The drafts that start by themselves once their needs are delivered."""
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT * FROM features WHERE repo = %s AND state = %s"
                " AND starts_when_ready_by IS NOT NULL ORDER BY number",
                (repo, S.DRAFT.value),
            )
            rows = await cur.fetchall()
        return [Feature.model_validate(row) for row in rows]

    async def by_numbers(self, numbers: list[int]) -> dict[int, Feature]:
        if not numbers:
            return {}
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT * FROM features WHERE number = ANY(%s)", (sorted(set(numbers)),)
            )
            rows = await cur.fetchall()
        return {row["number"]: Feature.model_validate(row) for row in rows}

    async def edit(self, feature: Feature, *, title: str, description: str) -> Feature:
        """Change the title and description. Agents read them the next time they run, so
        this is how people refine a feature before and during planning."""
        title, description = title.strip(), description.strip()
        if not title:
            raise ValueError("a feature needs a title")
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "UPDATE features SET title = %s, description = %s"
                " WHERE repo = %s AND number = %s RETURNING *",
                (title, description, feature.repo, feature.number),
            )
            row = await cur.fetchone()
        return Feature.model_validate(row) if row else feature

    async def set_paused(self, feature: Feature, *, paused: bool, actor: str | None) -> Feature:
        """Pause or resume (not a state change: `updated_at` keeps the state's entry time)."""
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "UPDATE features SET paused_at = CASE WHEN %s THEN now() END,"
                " paused_by = CASE WHEN %s THEN %s::text END"
                " WHERE repo = %s AND number = %s RETURNING *",
                (paused, paused, actor, feature.repo, feature.number),
            )
            row = await cur.fetchone()
        return Feature.model_validate(row) if row else feature

    async def set_owner(self, feature: Feature, owner: str) -> Feature:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "UPDATE features SET owner = %s WHERE repo = %s AND number = %s RETURNING *",
                (owner, feature.repo, feature.number),
            )
            row = await cur.fetchone()
        return Feature.model_validate(row) if row else feature

    async def restart(self, feature: Feature, *, actor: str | None, reason: str) -> Feature:
        """A cancelled or finished feature started again goes back to `triage`."""
        if feature.state not in TERMINAL:
            raise InvalidTransition(f"#{feature.number} is active ({feature.state})")
        return await self._move(feature, S.TRIAGE, actor=actor, reason=reason)

    async def resume(self, feature: Feature, *, actor: str | None, reason: str) -> Feature:
        """Leave `blocked_human` for the state the feature was blocked in."""
        if feature.state != S.BLOCKED_HUMAN:
            raise InvalidTransition(f"#{feature.number} is not blocked ({feature.state})")
        back = FeatureState(feature.data.get("blocked_from", S.TRIAGE.value))
        return await self._move(feature, back, actor=actor, reason=reason)

    async def transition(
        self,
        feature: Feature,
        to: FeatureState,
        *,
        reason: str,
        actor: str | None = None,
        data: dict[str, Any] | None = None,
    ) -> Feature:
        if not allowed(feature.state, to):
            raise InvalidTransition(f"#{feature.number}: {feature.state} → {to} is not allowed")
        return await self._move(feature, to, actor=actor, reason=reason, data=data)

    async def add_cost(self, feature: Feature, usd: Decimal) -> Feature:
        """Add agent spend. Leaves `updated_at` alone: it marks when the state was entered."""
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "UPDATE features SET cost_usd = cost_usd + %s WHERE repo = %s AND number = %s"
                " RETURNING *",
                (usd, feature.repo, feature.number),
            )
            row = await cur.fetchone()
        return Feature.model_validate(row) if row else feature

    async def by_spec_pr(self, repo: str, pr: int) -> Feature | None:
        """The feature whose spec PR this is, if any."""
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT * FROM features WHERE repo = %s AND (data->'spec_pr'->>'number')::int = %s",
                (repo, pr),
            )
            row = await cur.fetchone()
        return Feature.model_validate(row) if row else None

    async def by_doc_pr(self, repo: str, pr: int) -> tuple[Feature, str] | None:
        """The feature whose spec or plan PR this is, and which of the two."""
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT * FROM features WHERE repo = %s AND ("
                " (data->'spec_pr'->>'number')::int = %s"
                " OR (data->'plan_pr'->>'number')::int = %s)",
                (repo, pr, pr),
            )
            row = await cur.fetchone()
        if row is None:
            return None
        feature = Feature.model_validate(row)
        plan_pr = (feature.data.get("plan_pr") or {}).get("number")
        return feature, "plan" if plan_pr == pr else "spec"

    async def set_plan_revision(self, feature: Feature, revision: int) -> Feature:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "UPDATE features SET plan_revision = %s WHERE repo = %s AND number = %s"
                " RETURNING *",
                (revision, feature.repo, feature.number),
            )
            row = await cur.fetchone()
        return Feature.model_validate(row) if row else feature

    async def merge_data(self, feature: Feature, data: dict[str, Any]) -> Feature:
        """Merge top-level keys into `data` without a transition (or touching updated_at)."""
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "UPDATE features SET data = data || %s WHERE repo = %s AND number = %s RETURNING *",
                (Jsonb(data), feature.repo, feature.number),
            )
            row = await cur.fetchone()
        return Feature.model_validate(row) if row else feature

    async def set_spec_version(self, feature: Feature, version: int) -> Feature:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "UPDATE features SET spec_version = %s WHERE repo = %s AND number = %s RETURNING *",
                (version, feature.repo, feature.number),
            )
            row = await cur.fetchone()
        return Feature.model_validate(row) if row else feature

    async def history(self, repo: str, number: int) -> list[Transition]:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT from_state, to_state, reason, actor, at FROM feature_transitions"
                " WHERE repo = %s AND number = %s ORDER BY id",
                (repo, number),
            )
            rows = await cur.fetchall()
        return [Transition.model_validate(row) for row in rows]

    async def active(self, repo: str) -> list[Feature]:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT * FROM features WHERE repo = %s AND state = ANY(%s) ORDER BY number",
                (repo, [s.value for s in ACTIVE_STATES]),
            )
            rows = await cur.fetchall()
        return [Feature.model_validate(row) for row in rows]

    async def recent(self, *, repo: str | None = None, limit: int = 200) -> list[Feature]:
        """The tracked features of one repo, or of every repo (None), most recently changed
        first."""
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT * FROM features WHERE %s::text IS NULL OR repo = %s"
                " ORDER BY updated_at DESC LIMIT %s",
                (repo, repo, limit),
            )
            rows = await cur.fetchall()
        return [Feature.model_validate(row) for row in rows]

    async def finished_since(self, since: datetime) -> list[tuple[Feature, datetime]]:
        """Features that are done, with when they got there, if that was after `since`."""
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT f.*, t.done_at FROM features f JOIN LATERAL (SELECT max(at) AS done_at"
                " FROM feature_transitions WHERE repo = f.repo AND number = f.number"
                " AND to_state = 'done') t ON true"
                " WHERE f.state = 'done' AND t.done_at >= %s ORDER BY t.done_at",
                (since,),
            )
            rows = await cur.fetchall()
        return [(Feature.model_validate(r), r["done_at"]) for r in rows]

    async def repo_names(self) -> set[str]:
        """Every repo with a feature, served now or not."""
        async with self.pool.connection() as conn:
            cur = await conn.execute("SELECT DISTINCT repo FROM features")
            rows = await cur.fetchall()
        return {r["repo"] for r in rows}

    async def _move(
        self,
        feature: Feature,
        to: FeatureState,
        *,
        actor: str | None,
        reason: str,
        data: dict[str, Any] | None = None,
    ) -> Feature:
        async with self.pool.connection() as conn, conn.transaction():
            cur = await conn.execute(
                "UPDATE features SET state = %s, data = data || %s, updated_at = now()"
                " WHERE repo = %s AND number = %s AND state = %s RETURNING *",
                (to.value, Jsonb(data or {}), feature.repo, feature.number, feature.state.value),
            )
            row = await cur.fetchone()
            if row is None:
                raise TransitionConflict(f"#{feature.number} is no longer in {feature.state}")
            await self._record(conn, feature.repo, feature.number, feature.state, to, reason, actor)
        return Feature.model_validate(row)

    @staticmethod
    async def _record(
        conn: Any,
        repo: str,
        number: int,
        src: FeatureState | None,
        dst: FeatureState,
        reason: str,
        actor: str | None,
    ) -> None:
        await conn.execute(
            "INSERT INTO feature_transitions (repo, number, from_state, to_state, reason, actor)"
            " VALUES (%s, %s, %s, %s, %s, %s)",
            (repo, number, src.value if src else None, dst.value, reason, actor),
        )
