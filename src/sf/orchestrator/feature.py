"""The feature state machine (ARCHITECTURE.md §4.1) and its Postgres store.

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
    def label(self) -> str:
        return f"sf:state/{self.value}"

    @property
    def display(self) -> str:
        return self.value.replace("_", " ")


S = FeatureState
_DIAGRAM: dict[FeatureState, set[FeatureState]] = {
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
    S.BLOCKED_HUMAN: set(),  # resumed by /sf retry into the state it was blocked in
    S.CANCELLED: set(),
}
TERMINAL = frozenset({S.DONE, S.CANCELLED})
ACTIVE_STATES = [s for s in FeatureState if s not in TERMINAL]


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
    started_by: str | None = None
    spec_version: int | None = None
    plan_revision: int | None = None
    cost_usd: Decimal = Decimal(0)
    data: dict[str, Any] = {}
    created_at: datetime
    updated_at: datetime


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

    async def create(
        self, repo: str, number: int, title: str, *, actor: str | None, reason: str
    ) -> Feature | None:
        """Start tracking a feature in `triage`. None if it is already tracked."""
        async with self.pool.connection() as conn, conn.transaction():
            cur = await conn.execute(
                "INSERT INTO features (repo, number, title, state, started_by)"
                " VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING RETURNING *",
                (repo, number, title, S.TRIAGE.value, actor),
            )
            row = await cur.fetchone()
            if row is None:
                return None
            await self._record(conn, repo, number, None, S.TRIAGE, reason, actor)
        return Feature.model_validate(row)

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

    async def recent(self, *, limit: int = 200) -> list[Feature]:
        """Every tracked feature in every repo, most recently changed first."""
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT * FROM features ORDER BY updated_at DESC LIMIT %s", (limit,)
            )
            rows = await cur.fetchall()
        return [Feature.model_validate(row) for row in rows]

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
