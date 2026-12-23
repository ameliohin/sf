"""The cost ledger and per-repo daily budgets (roadmap 3.11): every agent run is recorded,
failed ones included, and a repo over its daily budget starts no new agent work."""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

from sf.agents.base import (
    AgentError,
    AgentRequest,
    AgentResult,
    AgentUnavailable,
    ToolPolicy,
    Usage,
)
from sf.agents.ledger import Ledger, day_start
from sf.agents.router import RoutingBackend
from sf.db import Pool
from sf.jobs.queue import JobQueue
from sf.models.config import AgentRole, Backend
from sf.orchestrator.delivery import DeliveryFlow, TaskRunStore
from sf.orchestrator.feature import FeatureState, FeatureStore
from sf.orchestrator.notes import NoteStore
from sf.orchestrator.planning import PlanningFlow
from sf.orchestrator.tasks import TaskState, TaskStore
from sf.sandbox import LocalSandbox
from sf.templates import read_template
from tests.db_fixtures import new_feature
from tests.test_feature_actions import act, as_user, jobs, put
from tests.test_repos import A, B, delivering, ui

POLICY = read_template("factory/policy.yaml").replace(
    "  budget_usd_per_feature: 40\n", "  budget_usd_per_feature: 40\n  budget_usd_per_day: 1\n"
)


class CappedPolicy:
    """A repo whose policy caps agent runs at $1 a day."""

    async def file(self, path: str, ref: str) -> tuple[str, str]:
        return POLICY, "sha"


async def spend(pool: Pool, repo: str, usd: str, *, at: datetime | None = None,
                ok: bool = True, tokens: int = 0) -> None:  # fmt: skip
    async with pool.connection() as conn:
        await conn.execute(
            "INSERT INTO agent_runs (repo, role, backend, ok, cost_usd, input_tokens, at)"
            " VALUES (%s, 'coder', 'claude', %s, %s, %s, %s)",
            (repo, ok, Decimal(usd), tokens, at or datetime.now().astimezone()),
        )


# ---- the ledger -------------------------------------------------------------------------


class Ran:
    name = Backend.CLAUDE

    def __init__(self, outcome: AgentResult | AgentError) -> None:
        self.outcome = outcome

    async def run(self, request: AgentRequest) -> AgentResult:
        if isinstance(self.outcome, AgentError):
            raise self.outcome
        return self.outcome


def used(usd: float, tokens: int = 100) -> Usage:
    return Usage(input_tokens=tokens, output_tokens=tokens // 10, cost_usd=usd, duration_s=2)


async def test_every_run_is_recorded_and_failed_ones_are_charged(
    pool: Pool, tmp_path: Path
) -> None:
    await new_feature(pool, 1, repo=A)
    await TaskStore(pool).record(A, 1, "T1", title="T1", state=TaskState.READY, plan_revision=1)
    request = AgentRequest(role=AgentRole.CODER, prompt="p", workdir=tmp_path, repo=A,
                           tools=ToolPolicy.EDIT_AND_SHELL, feature=1, task="T1")  # fmt: skip
    ok = AgentResult(backend=Backend.CLAUDE, output="done", changed_files=[], usage=used(0.5),
                     transcript_path=tmp_path / "ok.jsonl")  # fmt: skip
    ledger = Ledger(pool)

    def router(claude: AgentResult | AgentError) -> RoutingBackend:
        codex = Ran(AgentUnavailable("no login"))
        codex.name = Backend.CODEX
        return RoutingBackend({Backend.CODEX: codex, Backend.CLAUDE: Ran(claude)},  # type: ignore[dict-item]
                              sandbox=LocalSandbox(), ledger=ledger,
                              fallback=[Backend.CODEX, Backend.CLAUDE])  # fmt: skip

    assert (await router(ok).run(request)).output == "done"  # Codex refused, Claude ran
    failed = AgentError("ran out of budget", usage=used(0.25, 1000))
    try:
        await router(failed).run(request)
    except AgentError:
        pass
    else:
        raise AssertionError("the failure should be raised")

    async with pool.connection() as conn:
        cur = await conn.execute(
            "SELECT backend, ok, error, input_tokens, cost_usd, transcript, feature, task"
            " FROM agent_runs ORDER BY id"
        )
        rows = await cur.fetchall()
    assert [
        (r["backend"], r["ok"], r["error"], r["input_tokens"], r["cost_usd"]) for r in rows
    ] == [
        ("claude", True, None, 100, Decimal("0.5")),
        ("claude", False, "ran out of budget", 1000, Decimal("0.25")),
    ]  # the refusal cost nothing and isn't a run
    assert rows[0]["transcript"] == str(tmp_path / "ok.jsonl")
    assert (rows[0]["feature"], rows[0]["task"]) == (1, "T1")
    # The successful run's cost is the flow's to add; the failed one never reaches it.
    feature = await FeatureStore(pool).get(A, 1)
    task = await TaskStore(pool).get(A, 1, "T1")
    assert feature and task and feature.cost_usd == task.cost_usd == Decimal("0.25")
    assert await ledger.spent_today(A) == Decimal("0.75")
    assert await ledger.spent_today(B) == 0


async def test_spending_by_local_day_and_repo(pool: Pool) -> None:
    now = datetime.now().astimezone()
    today = day_start(now)
    await spend(pool, A, "1.00", at=today + timedelta(minutes=1), tokens=10)
    await spend(pool, A, "0.50", at=today + timedelta(minutes=2), ok=False, tokens=5)
    await spend(pool, B, "2.00", at=today + timedelta(minutes=3))
    await spend(pool, A, "3.00", at=today - timedelta(minutes=1))  # yesterday, late
    await spend(pool, A, "9.00", at=today - timedelta(days=20))  # outside the window
    ledger = Ledger(pool)
    days = await ledger.days(now=now)
    assert [(d.day, d.repo, d.runs, d.failed, d.input_tokens, d.cost_usd) for d in days] == [
        (today.date(), A, 2, 1, 15, Decimal("1.5")),
        (today.date(), B, 1, 0, 0, Decimal("2")),
        ((today - timedelta(days=1)).date(), A, 1, 0, 0, Decimal("3")),
    ]
    assert [d.repo for d in await ledger.days(repo=B, now=now)] == [B]
    assert await ledger.spent_today(A, now=now) == Decimal("1.5")
    assert await ledger.over_daily_budget(A, None, now=now) is None
    assert await ledger.over_daily_budget(A, 2, now=now) is None
    assert await ledger.over_daily_budget(A, 1.5, now=now) == (
        "daily budget used up ($1.50 of $1.50)"
    )
    assert [h.repo for h in await ledger.holds(now=now)] == [A]
    assert await ledger.holds(now=now + timedelta(days=1)) == []  # a new day


# ---- the daily budget holds new work ----------------------------------------------------


def capped_flows(pool: Pool) -> tuple[PlanningFlow, DeliveryFlow]:
    planning = PlanningFlow(FeatureStore(pool), JobQueue(pool), NoteStore(pool),
                            repos=lambda r: CappedPolicy(),  # type: ignore[arg-type,return-value]
                            ledger=Ledger(pool))  # fmt: skip
    delivery = DeliveryFlow(
        FeatureStore(pool), TaskStore(pool), TaskRunStore(pool), JobQueue(pool),
        NoteStore(pool), lambda r: CappedPolicy(), planning=planning,  # type: ignore[arg-type,return-value]
        max_parallel=5,
    )  # fmt: skip
    return planning, delivery


async def test_a_repo_over_its_daily_budget_starts_no_task(pool: Pool) -> None:
    _, flow = capped_flows(pool)
    await delivering(pool, flow, A, 1, ["T1"])
    await delivering(pool, flow, B, 2, ["T1"])
    await spend(pool, A, "1.20")
    result = await flow.schedule(act("task.schedule", 0, repo=A))
    assert result == {"started": ["F-2/T1"],
                      "waiting": {"F-1/T1": "daily budget used up ($1.20 of $1.00)"}}  # fmt: skip


async def test_drafting_waits_for_the_next_day(pool: Pool) -> None:
    planning, _ = capped_flows(pool)
    feature = await put(pool, await new_feature(pool, 1, repo=A), FeatureState.SPEC_DRAFTING)
    await spend(pool, A, "1.00")
    await planning.advance(feature)
    assert await jobs(pool) == []
    async with pool.connection() as conn:  # a day later
        await conn.execute("UPDATE agent_runs SET at = at - interval '1 day'")
    await planning.advance(feature)
    assert [k for k, _ in await jobs(pool)] == ["spec.draft"]


async def test_the_ui_shows_spending_and_a_used_up_budget(pool: Pool) -> None:
    await spend(pool, A, "1.25", tokens=1234)
    await spend(pool, A, "0.25", ok=False)
    await Ledger(pool).over_daily_budget(A, 1.0)
    async with ui(pool, [A, B]) as client:
        await as_user(pool, client, "alexander", admin=True)
        board = (await client.get("/board")).text
        assert "Daily budget used up" in board and f"<strong>{A}</strong>" in board
        assert "$1.50 of $1.00" in board
        admin = (await client.get("/admin")).text
        assert "Agent spending" in admin and "1,234" in admin and "$1.50" in admin


# ---- reports (roadmap 4.6) --------------------------------------------------------------


async def run(pool: Pool, repo: str, role: str, usd: str, *, feature: int | None = None,
              task: str | None = None, ok: bool = True, backend: str = "claude",
              at: datetime | None = None) -> None:  # fmt: skip
    async with pool.connection() as conn:
        await conn.execute(
            "INSERT INTO agent_runs (repo, feature, task, role, backend, ok, cost_usd,"
            " input_tokens, output_tokens, at) VALUES (%s, %s, %s, %s, %s, %s, %s, 100, 10, %s)",
            (repo, feature, task, role, backend, ok, Decimal(usd),
             at or datetime.now().astimezone()),
        )  # fmt: skip


async def test_the_report_says_where_the_money_went(pool: Pool) -> None:
    """By role, feature (and its phases), backend and day; a run of a role on the same
    feature and task after its first is a repeat, also when the first was before the period."""
    from sf.agents.ledger import spending_report

    await new_feature(pool, 1, repo=A)
    await put(pool, await new_feature(pool, 2, repo=A), FeatureState.DONE)
    async with pool.connection() as conn:
        await conn.execute(
            "INSERT INTO feature_transitions (repo, number, from_state, to_state, reason)"
            " VALUES (%s, 2, 'verifying', 'done', 'verified')",
            (A,),
        )
    long_ago = day_start() - timedelta(days=40)
    await run(pool, A, "spec_writer", "0.30", feature=1, at=long_ago)
    await run(pool, A, "spec_writer", "0.20", feature=1)  # a revision: a repeat
    await run(pool, A, "decomposer", "0.10", feature=1)
    await run(pool, A, "coder", "0.50", feature=1, task="T1")
    await run(pool, A, "coder", "0.40", feature=1, task="T1", ok=False)  # rework, failed
    await run(pool, A, "coder", "0.25", feature=1, task="T2")  # another task: a first run
    await run(pool, A, "code_reviewer", "0", feature=1, task="T1", backend="codex")
    await run(pool, A, "verifier", "0.05", feature=2)
    await run(pool, B, "coder", "9", feature=7)

    report = await spending_report(pool, repo=A, days=30)
    t = report.total
    assert (t.runs, t.repeats, t.failed) == (7, 2, 1)
    assert (t.cost_usd, t.repeat_usd, t.failed_usd) == (Decimal("1.5"), Decimal("0.6"),
                                                        Decimal("0.4"))  # fmt: skip
    assert [(b.name, b.cost_usd, b.repeat_usd) for b in report.by_role] == [
        ("coder", Decimal("1.15"), Decimal("0.4")),
        ("spec_writer", Decimal("0.2"), Decimal("0.2")),
        ("decomposer", Decimal("0.1"), Decimal(0)),
        ("verifier", Decimal("0.05"), Decimal(0)),
        ("code_reviewer", Decimal(0), Decimal(0)),
    ]
    assert [(b.name, b.runs) for b in report.by_backend] == [("claude", 6), ("codex", 1)]
    f1, f2 = report.by_feature
    assert (f1.number, f1.total.cost_usd, f1.phases["planning"], f1.phases["delivery"]) == (
        1, Decimal("1.45"), Decimal("0.3"), Decimal("1.15"),
    )  # fmt: skip
    assert (f2.number, f2.state, f2.phases["verification"]) == (2, "done", Decimal("0.05"))
    assert len(report.by_day) == 1 and report.first_run == long_ago
    assert (report.finished.count, report.finished.average_usd) == (1, Decimal(0))

    everything = await spending_report(pool, repo=A, days=None)
    assert everything.total.cost_usd == Decimal("1.8") and everything.total.repeats == 2
    assert (await spending_report(pool, days=None)).total.cost_usd == Decimal("10.8")


async def test_the_spending_page(pool: Pool) -> None:
    await new_feature(pool, 1, repo=A)
    await run(pool, A, "coder", "0.50", feature=1, task="T1")
    await run(pool, A, "coder", "0.25", feature=1, task="T1")
    async with ui(pool, [A, B]) as client:
        await as_user(pool, client, "viewer")
        page = (await client.get("/spending")).text
        assert 'href="/spending" aria-current="page"' in page
        assert "$0.75" in page and "On repeats" in page and "33%" in page
        assert '<a href="/features/1"><span class="id">F-1</span>' in page
        assert 'href="/spending?days=7&amp;repo=' not in page
        filtered = (await client.get(f"/spending?days=7&repo={B}")).text
        assert "No agent run in this period." in filtered
        assert f'href="/spending?days=90&amp;repo={B}"' in filtered
        assert "30 days" in (await client.get("/spending?days=nonsense")).text
