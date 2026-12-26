"""Product metrics (roadmap 4.6, ARCHITECTURE.md §11): read from the history SF keeps."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import LiteralString

import httpx

from sf.db import Pool
from sf.metrics import Durations, duration, product_report
from sf.web import create_app
from tests.test_feature_actions import as_user

A, B = "o/a", "o/b"
NOW = datetime(2026, 12, 20, 12, 0).astimezone()


def ago(**kw: float) -> datetime:
    return NOW - timedelta(**kw)


async def sql(pool: Pool, query: LiteralString, *rows: tuple) -> None:
    async with pool.connection() as conn:
        for row in rows:
            await conn.execute(query, row)


async def history(pool: Pool) -> None:
    """F-1 in A: done in 10 days, the plan sent back once; F-2 in A: waiting at the plan
    gate; F-3 in B: done 40 days ago."""
    await sql(pool, "INSERT INTO features (repo, number, title, state) VALUES (%s, %s, %s, %s)",
              (A, 1, "Export", "done"), (A, 2, "Search", "plan_approval"),
              (B, 3, "Old", "done"))  # fmt: skip
    steps = [
        (A, 1, "draft", "triage", ago(days=10)),
        (A, 1, "spec_review", "spec_approval", ago(days=9, hours=23)),
        (A, 1, "spec_approval", "decomposing", ago(days=9, hours=20)),  # waited 3h
        (A, 1, "plan_review", "plan_approval", ago(days=9)),
        (A, 1, "plan_approval", "in_delivery", ago(days=8)),  # waited 1d
        (A, 1, "in_delivery", "spec_drafting", ago(days=6)),  # an amendment
        (A, 1, "spec_review", "spec_approval", ago(days=5, hours=2)),
        (A, 1, "spec_approval", "decomposing", ago(days=5)),  # waited 2h
        (A, 1, "plan_review", "plan_approval", ago(days=4, hours=12)),
        (A, 1, "plan_approval", "in_delivery", ago(days=4)),  # waited 12h
        (A, 1, "in_delivery", "verifying", ago(days=1)),
        (A, 1, "verifying", "in_delivery", ago(hours=20)),  # verification failed
        (A, 1, "in_delivery", "verifying", ago(hours=4)),
        (A, 1, "verifying", "done", ago(hours=1)),
        (A, 2, "draft", "triage", ago(days=3)),
        (A, 2, "spec_review", "spec_approval", ago(days=2, hours=12)),
        (A, 2, "spec_approval", "decomposing", ago(days=2)),  # waited 12h
        (A, 2, "plan_review", "plan_approval", ago(hours=30)),  # waiting since
        (B, 3, "draft", "triage", ago(days=45)),
        (B, 3, "spec_approval", "decomposing", ago(days=44)),
        (B, 3, "plan_approval", "in_delivery", ago(days=43)),
        (B, 3, "verifying", "done", ago(days=40)),
    ]
    await sql(pool, "INSERT INTO feature_transitions (repo, number, from_state, to_state, at)"
              " VALUES (%s, %s, %s, %s, %s)", *steps)  # fmt: skip
    await sql(pool, "INSERT INTO critiques (repo, feature, kind, draft_id, job_id, round,"
              " created_at) VALUES (%s, %s, %s, 1, %s, %s, %s)",
              (A, 1, "spec", 1, 1, ago(days=9)), (A, 1, "spec", 2, 2, ago(days=9)),
              (A, 1, "plan", 3, 1, ago(days=9)), (A, 2, "spec", 4, 1, ago(days=2)))  # fmt: skip
    await sql(pool, "INSERT INTO approvals (repo, feature, task_key, gate, subject, username,"
              " verdict, created_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
              (A, 1, None, "plan", "p1", "alexander", "request_changes", ago(days=8, hours=12)),
              (A, 1, None, "spec", "s1", "alexander", "approve", ago(days=9, hours=20)),
              (A, 1, "T1", "code", "c1", "sf:code_reviewer", "request_changes", ago(days=3)),
              (A, 1, "T1", "code", "c2", "sf:code_reviewer", "approve", ago(days=2)),
              (A, 1, "T1", "code", "c2", "dana", "approve", ago(days=1, hours=22)),
              (A, 1, "T1", "code", "c2", "erin", "approve", ago(days=1)))  # fmt: skip
    merged = json.dumps({"merged_at": ago(days=1).isoformat()})
    await sql(pool, "INSERT INTO tasks (repo, feature, key, state, plan_revision, data,"
              " updated_at) VALUES (%s, %s, %s, %s, 1, %s, %s)",
              (A, 1, "T1", "merged", merged, ago(days=1)),
              (A, 1, "T2", "merged", merged, ago(days=1)),
              (A, 1, "T3", "cancelled", "{}", ago(days=5)))  # fmt: skip
    await sql(pool, "INSERT INTO task_runs (repo, feature, key, job_id, status, base_sha,"
              " attempts, commit_sha, created_at) VALUES (%s, 1, %s, %s, 'done', 'b', 1, %s, %s)",
              (A, "T1", 1, "c1", ago(days=3, hours=1)), (A, "T1", 2, "c2", ago(days=2)),
              (A, "T2", 3, "c3", ago(days=2)))  # fmt: skip
    await sql(pool, "INSERT INTO verifications (repo, feature, job_id, sha, passed, report,"
              " created_at) VALUES (%s, %s, %s, 'v', %s, '{}', %s)",
              (A, 1, 1, False, ago(hours=20)), (A, 1, 2, True, ago(hours=1)),
              (B, 3, 3, True, ago(days=40)))  # fmt: skip


async def test_the_metrics_of_a_period(pool: Pool) -> None:
    await history(pool)
    r = await product_report(pool, days=30, now=NOW)
    (lead,) = r.lead_times
    assert (lead.number, lead.total) == (1, timedelta(days=10, hours=-1))
    assert lead.planning == timedelta(days=2)  # started → delivery first began
    assert lead.delivery == timedelta(days=8, hours=-4)  # → verifying the last time
    assert lead.verification == timedelta(hours=3)

    spec, plan, code = r.gates
    assert (spec.waits.count, spec.waits.median, spec.waits.longest) == (
        3, timedelta(hours=3), timedelta(hours=12))  # fmt: skip
    assert plan.waits == Durations.of([timedelta(days=1), timedelta(hours=12)])
    assert (plan.waiting_now, plan.oldest_now) == (1, timedelta(hours=30))
    # Dana's verdict on c2 came 2h after the commit; Erin's later one doesn't count again.
    assert code.waits == Durations.of([timedelta(hours=2)])

    stages = {s.name: s for s in r.stages}
    # Specs approved: F-1's (twice, one feature) and F-2's. F-1's plan was sent back once.
    assert (stages["Spec"].items, stages["Spec"].first_pass) == (2, 2)
    assert stages["Spec"].rounds == 1.5  # three critic passes over two features
    assert (stages["Plan"].items, stages["Plan"].first_pass, stages["Plan"].people_requests) == (
        1, 0, 1)  # fmt: skip
    assert (stages["Code"].items, stages["Code"].first_pass, stages["Code"].rounds) == (2, 1, 1.5)
    assert (stages["Code"].agent_requests, stages["Code"].people_requests) == (1, 0)
    assert (stages["Verification"].items, stages["Verification"].first_pass) == (1, 0)
    assert (r.spec_amendments, r.plan_revisions, r.amended_features) == (1, 1, 1)
    assert (r.tasks_cancelled, r.verifier_failures, r.verifications) == (1, 1, 2)

    every = await product_report(pool, now=NOW)
    assert [t.number for t in every.lead_times] == [1, 3]
    only_b = await product_report(pool, repo=B, now=NOW)
    assert [t.number for t in only_b.lead_times] == [3] and only_b.gates[1].waiting_now == 0
    empty = await product_report(pool, repo=B, days=7, now=NOW)
    assert empty.lead.count == 0 and empty.stages[0].first_pass_rate is None


def test_durations_read_like_people_say_them() -> None:
    assert [duration(timedelta(seconds=s)) for s in (20, 300, 3600, 5400, 86400, 93600)] == [
        "<1m", "5m", "1h", "1h 30m", "1d", "1d 2h"]  # fmt: skip
    assert duration(None) == "—"


async def test_the_metrics_page(pool: Pool) -> None:
    await history(pool)
    app = create_app(pool, repos=[A, B])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://t") as client:  # fmt: skip
        await as_user(pool, client, "dana")
        page = (await client.get("/metrics?days=0")).text
        assert "Lead time" in page and "F-1</span> Export" in page and "F-3</span> Old" in page
        assert "Waiting for people" in page and "oldest" in page
        assert 'href="/metrics"' in page  # the nav
        week = (await client.get(f"/metrics?days=7&repo={B}")).text
        assert "No feature verified in this period." in week
