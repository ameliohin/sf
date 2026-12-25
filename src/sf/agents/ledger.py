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
from pathlib import Path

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


def run_name(transcript: str | Path | None) -> str | None:
    """A run's name in the UI: its transcript file's name without `.jsonl`."""
    return Path(transcript).stem if transcript else None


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
        model: str | None = None,
    ) -> None:
        u = usage or Usage()
        cost = Decimal(str(u.cost_usd))
        async with self.pool.connection() as conn, conn.transaction():
            await conn.execute(
                "INSERT INTO agent_runs (repo, feature, task, role, backend, model, ok, error,"
                " input_tokens, output_tokens, cost_usd, duration_s, transcript, run)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    request.repo, request.feature, request.task, request.role.value,
                    backend, model, error is None, error, u.input_tokens, u.output_tokens,
                    cost, u.duration_s, transcript, run_name(transcript),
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

    async def last_backend(self, repo: str, feature: int, role: str) -> str | None:
        """The backend of the feature's latest successful run of `role`."""
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT backend FROM agent_runs WHERE repo = %s AND feature = %s AND role = %s"
                " AND ok ORDER BY id DESC LIMIT 1",
                (repo, feature, role),
            )
            row = await cur.fetchone()
        return row["backend"] if row else None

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


# ---- reports (roadmap 4.6) -------------------------------------------------------------

PHASES = {
    "triage": "planning", "spec_writer": "planning", "spec_critic": "planning",
    "decomposer": "planning", "plan_critic": "planning",
    "coder": "delivery", "code_reviewer": "delivery", "verifier": "verification",
}  # fmt: skip
"""Which part of a feature's life each agent role works in."""


@dataclass
class Bucket:
    """Runs summed one way: by role, backend, day, feature or in total.

    A *repeat* is a run of a role on the same feature and task after its first one: a
    validation retry, a revision after review, a rework round, a re-review of a new
    commit, a verification run again. Failed runs are counted apart; they can be repeats
    too."""

    name: str
    runs: int = 0
    failed: int = 0
    repeats: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: Decimal = Decimal(0)
    failed_usd: Decimal = Decimal(0)
    repeat_usd: Decimal = Decimal(0)

    def add(self, row: dict[str, object], *, repeat: bool) -> None:
        cost = Decimal(str(row["cost_usd"]))
        self.runs += 1
        self.input_tokens += int(row["input_tokens"])  # type: ignore[call-overload]
        self.output_tokens += int(row["output_tokens"])  # type: ignore[call-overload]
        self.cost_usd += cost
        if not row["ok"]:
            self.failed += 1
            self.failed_usd += cost
        if repeat:
            self.repeats += 1
            self.repeat_usd += cost

    @property
    def first_usd(self) -> Decimal:
        return self.cost_usd - self.repeat_usd

    @property
    def per_run_usd(self) -> Decimal:
        return self.cost_usd / self.runs if self.runs else Decimal(0)

    @property
    def per_first_run_usd(self) -> Decimal:
        """What a first run costs on average: the price of the role's work done once."""
        first = self.runs - self.repeats
        return self.first_usd / first if first else Decimal(0)


@dataclass
class FeatureSpend:
    repo: str
    number: int
    title: str
    state: str
    total: Bucket
    phases: dict[str, Decimal]
    """Cost by phase: planning, delivery, verification, other."""


@dataclass
class Finished:
    count: int
    total_usd: Decimal

    @property
    def average_usd(self) -> Decimal:
        return self.total_usd / self.count if self.count else Decimal(0)


@dataclass
class Report:
    since: datetime | None
    total: Bucket
    by_role: list[Bucket]
    by_backend: list[Bucket]
    by_role_model: list[tuple[str, list[Bucket]]]
    """Per role, a bucket per `backend · model`: how models compare doing the same work."""
    by_day: list[Bucket]
    by_feature: list[FeatureSpend]
    finished: Finished
    first_run: datetime | None
    """The ledger's oldest run: spending before it isn't in the report."""


async def spending_report(
    pool: Pool, *, repo: str | None = None, days: int | None = 30, now: datetime | None = None
) -> Report:
    """Where the money went over the last `days` local days (None: since the ledger began).

    Repeats are judged against every earlier run, also those before the period."""
    since = day_start(now) - timedelta(days=days - 1) if days else None
    async with pool.connection() as conn:
        cur = await conn.execute(
            "SELECT at, repo, feature, task, role, backend, model, ok, input_tokens,"
            " output_tokens, cost_usd FROM agent_runs WHERE (%s::text IS NULL OR repo = %s)"
            " ORDER BY at, id",
            (repo, repo),
        )
        rows = await cur.fetchall()
        cur = await conn.execute(
            "SELECT repo, number, title, state FROM features WHERE (%s::text IS NULL OR repo = %s)",
            (repo, repo),
        )
        features = {(f["repo"], f["number"]): f for f in await cur.fetchall()}
        cur = await conn.execute(
            "SELECT count(*) AS n, coalesce(sum(f.cost_usd), 0) AS cost FROM features f"
            " WHERE f.state = 'done' AND (%s::text IS NULL OR f.repo = %s)"
            " AND (%s::timestamptz IS NULL OR (SELECT max(t.at) FROM feature_transitions t"
            "  WHERE t.repo = f.repo AND t.number = f.number AND t.to_state = 'done') >= %s)",
            (repo, repo, since, since),
        )
        done = await cur.fetchone()

    tz = (since or day_start(now)).tzinfo
    total = Bucket("total")
    roles: dict[str, Bucket] = {}
    backends: dict[str, Bucket] = {}
    role_models: dict[str, dict[str, Bucket]] = {}
    by_day: dict[date, Bucket] = {}
    by_feature: dict[tuple[str, int], FeatureSpend] = {}
    seen: set[tuple[object, ...]] = set()
    for r in rows:
        key = (r["repo"], r["feature"], r["task"], r["role"])
        repeat = key in seen
        seen.add(key)
        if since is not None and r["at"] < since:
            continue
        total.add(r, repeat=repeat)
        roles.setdefault(r["role"], Bucket(r["role"])).add(r, repeat=repeat)
        backends.setdefault(r["backend"], Bucket(r["backend"])).add(r, repeat=repeat)
        model = f"{r['backend']} · {r['model'] or 'default'}"
        role_models.setdefault(r["role"], {}).setdefault(model, Bucket(model)).add(r, repeat=repeat)
        day = r["at"].astimezone(tz).date()
        by_day.setdefault(day, Bucket(day.isoformat())).add(r, repeat=repeat)
        if r["feature"] is None:
            continue
        fkey = (r["repo"], r["feature"])
        if fkey not in by_feature:
            f = features.get(fkey)
            by_feature[fkey] = FeatureSpend(
                r["repo"], r["feature"], f["title"] if f else "(deleted)",
                f["state"] if f else "", Bucket(f"F-{r['feature']}"),
                {"planning": Decimal(0), "delivery": Decimal(0), "verification": Decimal(0),
                 "other": Decimal(0)},
            )  # fmt: skip
        spend = by_feature[fkey]
        spend.total.add(r, repeat=repeat)
        spend.phases[PHASES.get(r["role"], "other")] += Decimal(str(r["cost_usd"]))

    def costliest(buckets: dict[str, Bucket]) -> list[Bucket]:
        return sorted(buckets.values(), key=lambda b: (-b.cost_usd, -b.runs, b.name))

    return Report(
        since=since,
        total=total,
        by_role=costliest(roles),
        by_backend=costliest(backends),
        by_role_model=[(b.name, costliest(role_models[b.name])) for b in costliest(roles)],
        by_day=[by_day[d] for d in sorted(by_day, reverse=True)],
        by_feature=sorted(by_feature.values(), key=lambda f: (-f.total.cost_usd, -f.number)),
        finished=Finished(int(done["n"]), Decimal(done["cost"]))
        if done
        else Finished(0, Decimal(0)),
        first_run=rows[0]["at"] if rows else None,
    )
