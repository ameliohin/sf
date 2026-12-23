"""The cost ledger (ARCHITECTURE.md §8.6): one row per agent run.

Every run the router makes is recorded, failed ones included: a run that timed out or ran
out of budget was still paid for. The cost is what the backend reports. Claude reports
an estimate at API prices (on a subscription nothing is billed per run); Codex reports
tokens only, so its runs cost $0 here and only their tokens show.

Feature and task totals are kept by the flows from successful runs, as before. The cost of
a failed run never reaches a flow, so the ledger adds it to its feature and task itself.

Days are the server's local days, like the digest's. The daily budget (`limits.
budget_usd_per_day` in a repo's policy) is checked before new work starts: work already
running finishes, so a day's spending can go past it by the runs in flight.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal

from sf.agents.base import AgentRequest, Usage
from sf.db import Pool

log = logging.getLogger(__name__)


def day_start(now: datetime | None = None) -> datetime:
    """The start of the server's local day."""
    local = (now or datetime.now()).astimezone()
    return local.replace(hour=0, minute=0, second=0, microsecond=0)


@dataclass(frozen=True)
class DaySpend:
    day: date
    repo: str
    runs: int
    failed: int
    input_tokens: int
    output_tokens: int
    cost_usd: Decimal


@dataclass(frozen=True)
class Hold:
    """A repo that may start no new agent work until tomorrow."""

    repo: str
    spent_usd: Decimal
    limit_usd: Decimal
    since: datetime


class Ledger:
    def __init__(self, pool: Pool) -> None:
        self.pool = pool

    async def record(
        self,
        request: AgentRequest,
        backend: str,
        usage: Usage | None,
        *,
        error: str | None = None,
        transcript: str | None = None,
    ) -> None:
        u = usage or Usage()
        cost = Decimal(str(u.cost_usd))
        async with self.pool.connection() as conn, conn.transaction():
            await conn.execute(
                "INSERT INTO agent_runs (repo, feature, task, role, backend, ok, error,"
                " input_tokens, output_tokens, cost_usd, duration_s, transcript)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    request.repo, request.feature, request.task, request.role.value,
                    backend, error is None, error, u.input_tokens, u.output_tokens, cost,
                    u.duration_s, transcript,
                ),
            )  # fmt: skip
            if error is None or not cost or request.feature is None:
                return
            # A failed run's cost never reaches the flows: charge it here.
            await conn.execute(
                "UPDATE features SET cost_usd = cost_usd + %s WHERE repo = %s AND number = %s",
                (cost, request.repo, request.feature),
            )
            if request.task:
                await conn.execute(
                    "UPDATE tasks SET cost_usd = cost_usd + %s"
                    " WHERE repo = %s AND feature = %s AND key = %s",
                    (cost, request.repo, request.feature, request.task),
                )

    async def spent_today(self, repo: str, *, now: datetime | None = None) -> Decimal:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT coalesce(sum(cost_usd), 0) AS cost FROM agent_runs"
                " WHERE repo = %s AND at >= %s",
                (repo, day_start(now)),
            )
            row = await cur.fetchone()
        return Decimal(row["cost"]) if row else Decimal(0)

    async def over_daily_budget(
        self, repo: str, limit: float | None, *, now: datetime | None = None
    ) -> str | None:
        """Why the repo may start no new agent work today, or None."""
        if limit is None:
            return None
        spent = await self.spent_today(repo, now=now)
        if spent < Decimal(str(limit)):
            return None
        async with self.pool.connection() as conn:  # so the UI can say why nothing starts
            await conn.execute(
                "INSERT INTO budget_holds (repo, day, spent_usd, limit_usd) VALUES (%s, %s, %s, %s)"
                " ON CONFLICT (repo) DO UPDATE SET day = excluded.day,"
                " spent_usd = excluded.spent_usd, limit_usd = excluded.limit_usd, at = now()",
                (repo, day_start(now).date(), spent, Decimal(str(limit))),
            )
        return f"daily budget used up (${spent:.2f} of ${limit:.2f})"

    async def holds(self, *, now: datetime | None = None) -> list[Hold]:
        """Repos whose daily budget ran out today. Spending is re-read: a hold from before
        a run was recorded shows today's total."""
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT h.repo, h.limit_usd, h.at,"
                " (SELECT coalesce(sum(cost_usd), 0) FROM agent_runs r"
                "  WHERE r.repo = h.repo AND r.at >= %s) AS spent"
                " FROM budget_holds h WHERE h.day = %s ORDER BY h.repo",
                (day_start(now), day_start(now).date()),
            )
            rows = await cur.fetchall()
        return [Hold(r["repo"], Decimal(r["spent"]), Decimal(r["limit_usd"]), r["at"])
                for r in rows]  # fmt: skip

    async def days(
        self, *, repo: str | None = None, days: int = 14, now: datetime | None = None
    ) -> list[DaySpend]:
        """Spending per local day and repo, newest first."""
        start = day_start(now) - timedelta(days=days - 1)
        tz = start.tzinfo
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT at, repo, ok, input_tokens, output_tokens, cost_usd FROM agent_runs"
                " WHERE at >= %s AND (%s::text IS NULL OR repo = %s)",
                (start, repo, repo),
            )
            rows = await cur.fetchall()
        sums: dict[tuple[date, str], list[int | Decimal]] = {}
        for r in rows:
            key = (r["at"].astimezone(tz).date(), r["repo"])
            s = sums.setdefault(key, [0, 0, 0, 0, Decimal(0)])
            s[0] += 1
            s[1] += not r["ok"]
            s[2] += r["input_tokens"]
            s[3] += r["output_tokens"]
            s[4] += r["cost_usd"]
        return [
            DaySpend(day, name, int(s[0]), int(s[1]), int(s[2]), int(s[3]), Decimal(s[4]))
            for (day, name), s in sorted(sums.items(), key=lambda kv: (-kv[0][0].toordinal(),
                                                                        kv[0][1]))
        ]  # fmt: skip
