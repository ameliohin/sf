"""Several repos in one factory (roadmap 3.11): which repos are served, one poller each,
and one parallel limit shared fairly between them."""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest

from sf.db import Pool
from sf.gate.watch import Protected, StatusStore
from sf.jobs.queue import JobQueue
from sf.models.plan import PlannedTask, TaskKind, TaskPlan, TaskSize
from sf.orchestrator.delivery import DeliveryFlow, TaskRunStore
from sf.orchestrator.feature import FeatureState, FeatureStore
from sf.orchestrator.notes import NoteStore
from sf.orchestrator.planning import PlanningFlow
from sf.orchestrator.pulls import PullStore
from sf.orchestrator.tasks import TaskState, TaskStore
from sf.repos import DisabledRepos, Repos, parse_repos, supervise
from sf.web import create_app
from tests.db_fixtures import new_feature
from tests.test_feature_actions import act, as_user, put

A, B = "o/alpha", "o/beta"
T = TaskState
LIMIT = "parallel limit"


# ---- which repos ------------------------------------------------------------------------


def test_parse_repos() -> None:
    assert parse_repos(["o/a, o/b", "O/A", "", "o/c"]) == ["o/a", "o/b", "o/c"]
    for bad in ("o", "o/a/b", "/a", "o/"):
        with pytest.raises(ValueError, match="not a repo"):
            parse_repos([bad])


async def test_repos_follow_the_installation_unless_fixed() -> None:
    listed = [B, A]

    async def lister() -> list[str]:
        return list(listed)

    repos = Repos(lister=lister)
    assert repos() == [] and repos.follows_installation
    assert await repos.refresh() == ([A, B], [])
    assert repos() == [A, B] and A in repos
    listed[:] = [B, "o/gamma"]
    assert await repos.refresh() == (["o/gamma"], [A])
    assert repos() == [B, "o/gamma"]

    fixed = Repos(fixed=["o/x"], lister=lister)
    assert await fixed.refresh() == ([], []) and fixed() == ["o/x"]
    with pytest.raises(ValueError, match="no repos"):
        Repos()


async def test_one_poller_per_repo_started_and_stopped_as_repos_come_and_go() -> None:
    listed = [A]
    running: set[str] = set()
    started: list[str] = []

    async def lister() -> list[str]:
        return list(listed)

    async def run(repo: str) -> None:
        started.append(repo)
        running.add(repo)
        try:
            await asyncio.Event().wait()
        finally:
            running.discard(repo)

    stop = asyncio.Event()
    task = asyncio.create_task(
        supervise(Repos(lister=lister), run, stop, every_s=0.01, grace_s=0.01)
    )
    await asyncio.sleep(0.05)
    assert running == {A}
    listed[:] = [A, B]
    await asyncio.sleep(0.05)
    assert running == {A, B}
    listed[:] = [B]  # alpha left the installation
    await asyncio.sleep(0.05)
    assert running == {B} and started == [A, B]
    stop.set()
    await asyncio.wait_for(task, 1)


async def test_a_poller_that_crashed_is_restarted() -> None:
    calls: list[str] = []

    async def run(repo: str) -> None:
        calls.append(repo)
        if len(calls) == 1:
            raise RuntimeError("boom")
        await asyncio.Event().wait()

    stop = asyncio.Event()
    task = asyncio.create_task(supervise(Repos(fixed=[A]), run, stop, every_s=0.01, grace_s=0.01))
    await asyncio.sleep(0.05)
    stop.set()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert calls[:2] == [A, A]


# ---- one limit for every repo -----------------------------------------------------------


class NoPolicy:
    async def file(self, path: str, ref: str) -> None:
        return None  # the bundled default policy


def planned(key: str, touches: list[str]) -> PlannedTask:
    return PlannedTask(key=key, title=key, kind=TaskKind.CODE, package=".", touches=touches,
                       size=TaskSize.S)  # fmt: skip


async def delivering(pool: Pool, flow: DeliveryFlow, repo: str, number: int,
                     keys: list[str]) -> None:  # fmt: skip
    feature = await put(pool, await new_feature(pool, number, repo=repo), FeatureState.IN_DELIVERY)
    for key in keys:
        await TaskStore(pool).record(repo, number, key, title=key, state=T.READY,
                                     plan_revision=1)  # fmt: skip
    flow._plans[(repo, feature.number, "1")] = TaskPlan(  # pyright: ignore[reportPrivateUsage]
        feature=number, title="t", spec_version=1, spec_sha="abcdef0", revision=1,
        tasks=[planned(k, ["src/**"]) for k in keys],  # every task touches the same paths
    )  # fmt: skip


def delivery_flow(pool: Pool, max_parallel: int) -> DeliveryFlow:
    planning = PlanningFlow(FeatureStore(pool), JobQueue(pool), NoteStore(pool),
                            repos=lambda r: NoPolicy())  # type: ignore[arg-type,return-value]  # fmt: skip
    return DeliveryFlow(
        FeatureStore(pool), TaskStore(pool), TaskRunStore(pool), JobQueue(pool),
        NoteStore(pool), lambda r: NoPolicy(), planning=planning,  # type: ignore[arg-type,return-value]
        max_parallel=max_parallel,
    )  # fmt: skip


async def test_repos_take_turns_and_path_locks_stay_within_a_repo(pool: Pool) -> None:
    flow = delivery_flow(pool, max_parallel=2)
    await delivering(pool, flow, A, 1, ["T1", "T2", "T3"])
    await delivering(pool, flow, B, 2, ["T1"])
    # Same paths in both repos: no lock between them. Alpha's first task takes one slot,
    # then beta's turn (fewer busy tasks), and alpha's T2 waits behind T1's lock anyway.
    result = await flow.schedule(act("task.schedule", 0, repo=A))
    assert result == {"started": ["F-1/T1", "F-2/T1"],
                      "waiting": {"F-1/T2": LIMIT, "F-1/T3": LIMIT}}  # fmt: skip


async def test_a_busy_repo_doesnt_starve_another(pool: Pool) -> None:
    flow = delivery_flow(pool, max_parallel=1)
    await delivering(pool, flow, A, 1, ["T1"])
    await delivering(pool, flow, A, 2, ["T1"])
    await delivering(pool, flow, B, 3, ["T1"])
    first = await flow.schedule(act("task.schedule", 0, repo=A))
    assert first["started"] == ["F-1/T1"]  # alpha's is older; one slot in all
    # Alpha's task is done: the next slot goes to beta, not to alpha's next feature.
    t = await TaskStore(pool).get(A, 1, "T1")
    assert t is not None
    async with pool.connection() as conn:
        await conn.execute(
            "UPDATE tasks SET state = 'merged' WHERE repo = %s AND feature = 1", (A,)
        )
    second = await flow.schedule(act("task.schedule", 0, repo=A))
    assert second == {"started": ["F-3/T1"], "waiting": {"F-2/T1": LIMIT}}


# ---- turned off -------------------------------------------------------------------------


async def test_a_repo_turned_off_isnt_served_and_its_poller_stops_at_once() -> None:
    off: set[str] = set()

    async def lister() -> list[str]:
        return [A, B]

    async def disabled() -> set[str]:
        return set(off)

    repos = Repos(lister=lister, disabled=disabled)
    assert await repos.refresh() == ([A, B], [])
    off.add(A)
    assert await repos.refresh() == ([], [A])
    assert repos() == [B] and repos.installed() == [A, B]
    fixed = Repos(fixed=[A, B], disabled=disabled)
    await fixed.refresh()
    assert fixed() == [B] and fixed.installed() == [A, B]

    running: set[str] = set()

    async def run(repo: str) -> None:
        running.add(repo)
        try:
            await asyncio.Event().wait()
        finally:
            running.discard(repo)

    off.clear()
    stop, wake = asyncio.Event(), asyncio.Event()
    task = asyncio.create_task(supervise(repos, run, stop, every_s=60, grace_s=0.01, wake=wake))
    await asyncio.sleep(0.05)
    assert running == {A, B}
    off.add(B)
    wake.set()  # no waiting for the next refresh
    await asyncio.sleep(0.05)
    assert running == {A} and not wake.is_set()
    stop.set()
    await asyncio.wait_for(task, 1)


async def test_jobs_of_a_repo_turned_off_wait_until_it_is_on(pool: Pool) -> None:
    queue, switches = JobQueue(pool), DisabledRepos(pool)
    await queue.enqueue("task.schedule", {"repo": A}, key="a")
    await queue.enqueue("digest.daily", {"day": "x"}, key="d")  # no repo: never held
    await StatusStore(pool).save(A, Protected(mode="ruleset", problems=["no sf/gate"]))
    assert await switches.disable(A, by="alexander")
    assert await StatusStore(pool).all() == {}  # nothing left to fix in a repo SF is off for
    assert not await switches.disable(A, by="alexander")  # off already
    assert await switches.names() == {A}
    first = await queue.claim("w")
    assert first is not None and first.kind == "digest.daily"
    assert await queue.claim("w") is None
    assert await switches.enable(A) and not await switches.enable(A)
    held = await queue.claim("w")
    assert held is not None and held.payload == {"repo": A}


async def test_an_admin_turns_a_repo_off_and_on(pool: Pool) -> None:
    app = create_app(pool, repos=[A, B], installed=lambda: [A, B])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://testserver") as client:  # fmt: skip
        csrf = await as_user(pool, client, "alexander", admin=True)
        await new_feature(pool, 1, "In alpha", repo=A)
        page = (await client.get("/admin")).text
        assert 'id="repos-h"' in page and page.count("Turn off") == 2
        switched = await client.post("/admin/repos/switch",
                                     data={"csrf_token": csrf, "repo": A})  # fmt: skip
        assert switched.status_code == 303
        off = await DisabledRepos(pool).all()
        assert off[A].disabled_by == "alexander"
        page = (await client.get("/admin")).text
        assert "Turn on" in page and "by alexander" in page
        assert "SF is off for" in (await client.get("/features/1")).text
        form = (await client.get("/features/new")).text
        assert "<select" not in form and f'value="{B}"' in form and f'value="{A}"' not in form
        refused = await client.post("/features", data={"csrf_token": csrf, "title": "X",
                                                        "repo": A})  # fmt: skip
        assert refused.status_code == 400
        unknown = await client.post("/admin/repos/switch",
                                    data={"csrf_token": csrf, "repo": "o/elsewhere"})  # fmt: skip
        assert unknown.status_code == 404
        await client.post("/admin/repos/switch", data={"csrf_token": csrf, "repo": A, "on": "1"})
        assert await DisabledRepos(pool).names() == set()
        assert "SF is off for" not in (await client.get("/features/1")).text


async def test_only_an_admin_turns_a_repo_off(pool: Pool) -> None:
    async with ui(pool, [A]) as client:
        csrf = await as_user(pool, client, "dana")
        denied = await client.post("/admin/repos/switch", data={"csrf_token": csrf, "repo": A})
        assert denied.status_code == 403 and await DisabledRepos(pool).names() == set()


# ---- the UI -----------------------------------------------------------------------------


def ui(pool: Pool, repos: list[str]) -> httpx.AsyncClient:
    app = create_app(pool, repos=repos)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                             base_url="http://testserver")  # fmt: skip


async def test_new_features_pick_a_repo_and_lists_filter_by_repo(pool: Pool) -> None:
    async with ui(pool, [A, B]) as client:
        csrf = await as_user(pool, client, "alexander", admin=True)
        form = (await client.get("/features/new")).text
        assert '<select name="repo"' in form and f'value="{B}"' in form
        chosen = (await client.get(f"/features/new?repo={B}")).text
        assert f'<option value="{B}" selected>' in chosen
        missing = await client.post("/features", data={"csrf_token": csrf, "title": "X"})
        assert missing.status_code == 400 and "Choose the repo" in missing.text
        stranger = await client.post("/features", data={"csrf_token": csrf, "title": "X",
                                                         "repo": "o/elsewhere"})  # fmt: skip
        assert stranger.status_code == 400
        made = await client.post("/features", data={"csrf_token": csrf, "title": "In beta",
                                                     "repo": B})  # fmt: skip
        assert made.status_code == 303
        await client.post("/features", data={"csrf_token": csrf, "title": "In alpha", "repo": A})
        both = (await client.get("/features")).text
        assert "In beta" in both and "In alpha" in both and "All repos" in both
        only = (await client.get(f"/features?repo={B}")).text
        assert "In beta" in only and "In alpha" not in only
        board = (await client.get(f"/board?repo={A}")).text
        assert "In alpha" in board and "In beta" not in board
        ignored = (await client.get("/features?repo=o/elsewhere")).text
        assert "In beta" in ignored and "In alpha" in ignored  # an unknown repo shows all


async def test_one_repo_needs_no_choice_and_pr_numbers_are_per_repo(pool: Pool) -> None:
    async with ui(pool, [A]) as client:
        csrf = await as_user(pool, client, "alexander", admin=True)
        form = (await client.get("/features/new")).text
        assert "<select" not in form and f'value="{A}"' in form and "All repos" not in form
        made = await client.post("/features", data={"csrf_token": csrf, "title": "Solo"})
        assert made.status_code == 303
        store = PullStore(pool)
        pr: dict[str, Any] = {"number": 7, "title": "Same number", "user": {"login": "x"},
                              "html_url": "", "head": {"sha": "h1", "ref": "x"}}  # fmt: skip
        await store.upsert(A, pr)
        await store.upsert(B, pr | {"title": "In beta"})
        assert "Same number" in (await client.get(f"/pulls/{A}/7")).text
        assert "In beta" in (await client.get(f"/pulls/{B}/7")).text
        assert (await client.get("/pulls/7")).status_code == 404  # two repos have #7
