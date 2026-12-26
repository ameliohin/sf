"""Product metrics (ARCHITECTURE.md §11, roadmap 4.6): whether planning and delivery work.

Everything here is read from the history SF already keeps: the feature transitions, the
approvals, the critiques, the coding runs and the verifications. Nothing is recorded for
the metrics alone, so they cover the past too.

A period counts what *ended* in it: a feature finished, a gate passed, a task merged, a
verification run. Durations are wall-clock time, nights and weekends included, since that
is what a person waiting for a feature sees.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from statistics import median
from typing import Any

from psycopg.rows import dict_row

from sf.db import Pool

SF_ACTOR = "sf:"
"""Approvals by the factory's own agents (the code reviewer) are `sf:<role>`."""


@dataclass(frozen=True)
class Durations:
    """How long something took, over a set of items."""

    count: int = 0
    median: timedelta | None = None
    longest: timedelta | None = None

    @classmethod
    def of(cls, values: list[timedelta]) -> Durations:
        if not values:
            return cls()
        return cls(len(values), timedelta(seconds=median(v.total_seconds() for v in values)),
                   max(values))  # fmt: skip


@dataclass(frozen=True)
class LeadTime:
    """A finished feature: from started to verified, and the phases in between."""

    repo: str
    number: int
    title: str
    done_at: datetime
    total: timedelta
    planning: timedelta | None  # started → delivery began (spec and plan approved)
    delivery: timedelta | None  # delivery began → all tasks delivered
    verification: timedelta | None  # → verified


@dataclass(frozen=True)
class Gate:
    """How long people took at one gate, and what waits there now."""

    name: str
    waits: Durations
    waiting_now: int = 0
    oldest_now: timedelta | None = None


@dataclass(frozen=True)
class Stage:
    """How often a stage's first attempt was good enough."""

    name: str
    items: int  # specs approved, plans approved, tasks merged, features verified
    first_pass: int  # of them, passed without being sent back
    rounds: float | None = None  # agent rounds per item: critic passes, coding runs
    agent_requests: int = 0  # the critic's or code reviewer's requests for changes
    people_requests: int = 0  # change requests by people

    @property
    def first_pass_rate(self) -> float | None:
        return self.first_pass / self.items if self.items else None


@dataclass
class ProductReport:
    lead_times: list[LeadTime] = field(default_factory=list)
    gates: list[Gate] = field(default_factory=list)
    stages: list[Stage] = field(default_factory=list)
    spec_amendments: int = 0  # spec versions approved after a feature's first
    plan_revisions: int = 0  # plan revisions approved after a feature's first
    amended_features: int = 0
    tasks_cancelled: int = 0  # by re-planning or with their feature
    verifier_failures: int = 0
    verifications: int = 0

    @property
    def lead(self) -> Durations:
        return Durations.of([t.total for t in self.lead_times])

    def phase(self, name: str) -> Durations:
        return Durations.of([v for t in self.lead_times if (v := getattr(t, name)) is not None])


def _human(username: str) -> bool:
    return not username.startswith(SF_ACTOR)


def _intervals(
    rows: list[dict[str, Any]], state: str
) -> tuple[list[tuple[datetime, datetime]], list[datetime]]:
    """Each feature's stays in `state`: (entered, left) of the ended ones, and when the
    open ones were entered."""
    ended: list[tuple[datetime, datetime]] = []
    entered: dict[tuple[str, int], datetime] = {}
    for r in rows:  # ordered by time
        key = (r["repo"], r["number"])
        if r["from_state"] == state and key in entered:
            ended.append((entered.pop(key), r["at"]))
        if r["to_state"] == state:
            entered[key] = r["at"]
    return ended, list(entered.values())


async def product_report(
    pool: Pool, *, repo: str | None = None, days: int | None = None, now: datetime | None = None
) -> ProductReport:
    now = now or datetime.now().astimezone()
    since = now - timedelta(days=days) if days else None
    in_period = (lambda at: at is not None and at >= since) if since else (lambda at: True)
    where, args = ("WHERE repo = %(repo)s", {"repo": repo}) if repo else ("", {})
    async with pool.connection() as conn:
        cur = conn.cursor(row_factory=dict_row)
        await cur.execute(f"SELECT * FROM feature_transitions {where} ORDER BY at, id", args)
        transitions = await cur.fetchall()
        await cur.execute(f"SELECT repo, number, title, state, created_at FROM features {where}",
                          args)  # fmt: skip
        features = {(f["repo"], f["number"]): f for f in await cur.fetchall()}
        await cur.execute(f"SELECT * FROM approvals {where} ORDER BY created_at, id", args)
        approvals = await cur.fetchall()
        await cur.execute(f"SELECT repo, feature, kind, created_at FROM critiques {where}", args)
        critiques = await cur.fetchall()
        await cur.execute(
            f"SELECT repo, feature, key, state, data->>'merged_at' AS merged_at, updated_at "
            f"FROM tasks {where}", args)  # fmt: skip
        tasks = await cur.fetchall()
        await cur.execute(
            f"SELECT repo, feature, key, commit_sha, created_at FROM task_runs {where} "
            "ORDER BY created_at, id", args)  # fmt: skip
        runs = await cur.fetchall()
        await cur.execute(
            f"SELECT repo, feature, passed, created_at FROM verifications {where} "
            "ORDER BY created_at, id", args)  # fmt: skip
        verifications = await cur.fetchall()

    report = ProductReport()
    by_feature: dict[tuple[str, int], list[dict[str, Any]]] = {}
    for t in transitions:
        by_feature.setdefault((t["repo"], t["number"]), []).append(t)

    # Lead time: started (left draft) → verified, for features verified in the period.
    for key, rows in by_feature.items():
        done = next((r["at"] for r in reversed(rows) if r["to_state"] == "done"), None)
        if not in_period(done) or done is None:
            continue
        start = next((r["at"] for r in rows if r["from_state"] == "draft"), None)
        start = start or features.get(key, {}).get("created_at") or rows[0]["at"]
        delivering = next((r["at"] for r in rows if r["to_state"] == "in_delivery"), None)
        verifying = next((r["at"] for r in reversed(rows) if r["to_state"] == "verifying"), None)
        report.lead_times.append(LeadTime(
            repo=key[0], number=key[1], title=features.get(key, {}).get("title", ""),
            done_at=done, total=done - start,
            planning=delivering - start if delivering else None,
            delivery=verifying - delivering if verifying and delivering else None,
            verification=done - verifying if verifying else None,
        ))  # fmt: skip
    report.lead_times.sort(key=lambda t: t.done_at, reverse=True)

    # Waiting for people: the time a feature spent in each approval state.
    for name, state in (("Spec", "spec_approval"), ("Plan", "plan_approval")):
        ended, open_ = _intervals(transitions, state)
        report.gates.append(Gate(
            name=name, waits=Durations.of([b - a for a, b in ended if in_period(b)]),
            waiting_now=len(open_), oldest_now=now - min(open_) if open_ else None,
        ))  # fmt: skip
    # Code: from the commit to a person's first verdict on it.
    committed = {(r["repo"], r["feature"], r["key"], r["commit_sha"]): r["created_at"]
                 for r in runs if r["commit_sha"]}  # fmt: skip
    seen: set[tuple] = set()
    code_waits = []
    for a in approvals:
        if a["gate"] != "code" or not a["task_key"] or not _human(a["username"]):
            continue
        key = (a["repo"], a["feature"], a["task_key"], a["subject"])
        if key in seen or key not in committed or not in_period(a["created_at"]):
            continue
        seen.add(key)
        code_waits.append(a["created_at"] - committed[key])
    report.gates.append(Gate(name="Code", waits=Durations.of(code_waits)))

    # Stages: spec and plan approvals in the period, and how they got there.
    def requests(gate: str, key: tuple[str, int], human: bool) -> int:
        return sum(1 for a in approvals if a["gate"] == gate
                   and a["verdict"] == "request_changes" and (a["repo"], a["feature"]) == key
                   and _human(a["username"]) == human)  # fmt: skip

    for name, gate, state, after in (("Spec", "spec", "spec_approval", "decomposing"),
                                     ("Plan", "plan", "plan_approval", "in_delivery")):  # fmt: skip
        approved = {(t["repo"], t["number"]) for t in transitions
                    if t["from_state"] == state and t["to_state"] == after
                    and in_period(t["at"])}  # fmt: skip
        people = {k: requests(gate, k, True) for k in approved}
        passes = sum(1 for c in critiques if c["kind"] == gate
                     and (c["repo"], c["feature"]) in approved)  # fmt: skip
        report.stages.append(Stage(
            name=name, items=len(approved), first_pass=sum(1 for n in people.values() if not n),
            rounds=passes / len(approved) if approved else None,
            people_requests=sum(people.values()),
        ))  # fmt: skip

    # Code: tasks merged in the period, by the coding runs they took.
    merged = [t for t in tasks if t["merged_at"]
              and in_period(datetime.fromisoformat(t["merged_at"]))]  # fmt: skip
    coding: dict[tuple, int] = {}
    for r in runs:
        k = (r["repo"], r["feature"], r["key"])
        coding[k] = coding.get(k, 0) + 1
    keys = [(t["repo"], t["feature"], t["key"]) for t in merged]
    agent = people_code = 0
    for a in approvals:
        if a["gate"] == "code" and a["verdict"] == "request_changes" and a["task_key"] and (
            a["repo"], a["feature"], a["task_key"]) in keys:  # fmt: skip
            if _human(a["username"]):
                people_code += 1
            else:
                agent += 1
    report.stages.append(Stage(
        name="Code", items=len(keys), first_pass=sum(1 for k in keys if coding.get(k, 1) <= 1),
        rounds=sum(coding.get(k, 1) for k in keys) / len(keys) if keys else None,
        agent_requests=agent, people_requests=people_code,
    ))  # fmt: skip

    # Verification: a feature verified on its first run, among those verified in the period.
    first: dict[tuple[str, int], bool] = {}
    for v in verifications:
        first.setdefault((v["repo"], v["feature"]), v["passed"])
    verified = {(v["repo"], v["feature"]) for v in verifications
                if v["passed"] and in_period(v["created_at"])}  # fmt: skip
    report.stages.append(Stage(name="Verification", items=len(verified),
                               first_pass=sum(1 for k in verified if first.get(k))))  # fmt: skip
    period_runs = [v for v in verifications if in_period(v["created_at"])]
    report.verifications = len(period_runs)
    report.verifier_failures = sum(1 for v in period_runs if not v["passed"])

    # Changes of plan: approvals of a spec or plan after a feature's first one.
    amended: set[tuple[str, int]] = set()
    for state, after, attr in (("spec_approval", "decomposing", "spec_amendments"),
                               ("plan_approval", "in_delivery", "plan_revisions")):  # fmt: skip
        for key, rows in by_feature.items():
            ok = [r for r in rows if r["from_state"] == state and r["to_state"] == after]
            extra = [r for r in ok[1:] if in_period(r["at"])]
            setattr(report, attr, getattr(report, attr) + len(extra))
            if extra:
                amended.add(key)
    report.amended_features = len(amended)
    report.tasks_cancelled = sum(1 for t in tasks if t["state"] == "cancelled"
                                 and in_period(t["updated_at"]))  # fmt: skip
    return report


def duration(value: timedelta | None) -> str:
    """`45m`, `3h 20m`, `2d 4h`: for the page."""
    if value is None:
        return "—"
    minutes = int(value.total_seconds() // 60)
    if minutes < 1:
        return "<1m"
    days, rest = divmod(minutes, 24 * 60)
    hours, mins = divmod(rest, 60)
    if days:
        return f"{days}d {hours}h" if hours else f"{days}d"
    return f"{hours}h {mins}m" if hours and mins else f"{hours}h" if hours else f"{mins}m"
