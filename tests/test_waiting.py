from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from sf.accounts import UserStore
from sf.db import Pool
from sf.jobs.queue import JobQueue
from sf.orchestrator.feature import FeatureState, FeatureStore
from sf.orchestrator.inbox import Inbox
from sf.orchestrator.notes import NoteStore
from sf.orchestrator.reconciler import reconcile_once
from sf.orchestrator.tasks import TaskStore
from sf.orchestrator.waiting import delivered, start_ready, unmet
from sf.roadmap import Roadmap, RoadmapFlow, RoadmapStore, apply
from sf.web import create_app
from tests.db_fixtures import new_feature
from tests.test_feature_actions import PASSWORD, as_user, jobs, put
from tests.test_planning import REPO
from tests.test_roadmap import change, feat, ms
from tests.test_spec_writer import FakeMirror

S = FeatureState

# 1.1 is a foundation; 1.2 and 1.3 both build on it, not on each other; 2.1 needs 1.2.
PLAN = change(
    ms("Gather", feat("new-1", "Create an exchange"), feat("new-2", "Join by link", "new-1"),
       feat("new-3", "Participant list", "new-1")),
    ms("Draw", feat("new-4", "Draw names", "new-2")),
)  # fmt: skip


async def converted(pool: Pool, tmp_path: Path, *, start: bool) -> RoadmapFlow:
    flow = RoadmapFlow(RoadmapStore(pool), FeatureStore(pool), JobQueue(pool),
                       mirrors={REPO: FakeMirror(tmp_path)})  # type: ignore[dict-item]  # fmt: skip
    await flow.store.save(REPO, 0, apply(Roadmap(), PLAN), author="alexander", summary="plan")
    await flow.convert(REPO, 1, "alexander", start=start)
    return flow


async def starts(pool: Pool) -> list[tuple[int, str | None]]:
    return sorted((p["number"], p["actor"]) for k, p in await jobs(pool) if k == "feature.start")


async def test_converting_keeps_needs_and_starts_only_what_is_ready(
    pool: Pool, tmp_path: Path
) -> None:
    flow = await converted(pool, tmp_path, start=True)
    store = flow.features
    one, two, three = [await store.by_number(n) for n in (1, 2, 3)]
    assert one and two and three
    assert (one.needs, two.needs, three.needs) == ([], [1], [1])
    # F-1 needs nothing: it starts. F-2 and F-3 wait for it, as drafts.
    assert await starts(pool) == [(1, "alexander")]
    assert two.state == S.DRAFT and two.starts_when_ready_by == "alexander"
    assert [f.number for f in await store.waiting_to_start(REPO)] == [2, 3]

    # The next milestone's request needs one converted earlier.
    await flow.convert(REPO, 2, "dana", start=False)
    four = await store.by_number(4)
    assert four and four.needs == [2] and four.starts_when_ready_by is None

    # Nothing starts while F-1 is being built; once all its tasks merged, both do.
    one = await put(pool, one, S.IN_DELIVERY)
    assert await start_ready(store, flow.queue, REPO) == []
    assert [f.number for f in await unmet(store, two)] == [1]
    one = await put(pool, one, S.VERIFYING)
    assert delivered(one) and await unmet(store, two) == []
    assert await start_ready(store, flow.queue, REPO) == [2, 3]
    assert await starts(pool) == [(1, "alexander"), (2, "alexander"), (3, "alexander")]

    # Starting clears the mark; the reconciler checks every pass.
    started = await store.start(two, actor="alexander")
    assert started.starts_when_ready_by is None
    await reconcile_once(store, flow.queue, [REPO], window="9")
    assert ("feature.start_ready", {"repo": REPO}) in await jobs(pool)


async def test_drafts_waiting_in_the_inbox(pool: Pool, tmp_path: Path) -> None:
    await UserStore(pool).create("alexander", PASSWORD)
    flow = await converted(pool, tmp_path, start=True)
    inbox = Inbox(flow.features, TaskStore(pool), NoteStore(pool), UserStore(pool))
    user = await UserStore(pool).get("alexander")
    assert user
    items = {i.feature: i for i in await inbox.for_user(user)}
    assert (items[2].kind, items[2].what) == ("draft", "Starts by itself once F-1 is delivered")

    one = await flow.features.by_number(1)
    assert one
    await put(pool, one, S.CANCELLED)
    items = {i.feature: i for i in await inbox.for_user(user)}
    assert items[2].kind == "blocked"
    assert items[2].what == "Waits for F-1, which was cancelled: start it anyway or cancel it"


@pytest.fixture
async def client(pool: Pool) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(pool, repos=[REPO])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://testserver") as c:  # fmt: skip
        yield c


async def test_the_screens_show_the_waiting(pool: Pool, client: httpx.AsyncClient) -> None:
    csrf = await as_user(pool, client, "alexander")
    store = FeatureStore(pool)
    base = await new_feature(pool, 1, "Create an exchange")
    draft = await new_feature(pool, 2, "Join by link", started=False)
    await store.set_needs(draft, [base.number])

    page = (await client.get("/features/2")).text
    assert 'Needs <a href="/features/1">F-1</a> (triage), not delivered yet' in page
    assert ">Start when ready</button>" in page and ">Start anyway</button>" in page

    await client.post("/features/2/start_when_ready", data={"csrf_token": csrf})
    waiting = await store.by_number(2)
    assert waiting and waiting.starts_when_ready_by == "alexander"
    assert ("feature.start_ready", {"repo": REPO}) in await jobs(pool)
    page = (await client.get("/features/2")).text
    assert 'Starts by itself, as alexander, once <a href="/features/1">F-1</a> is' in page
    assert ">Start now</button>" in page and ">Don&#39;t wait</button>" in page
    board = (await client.get("/board")).text
    assert "waits for F-1</span>" in board

    await client.post("/features/2/stop_waiting", data={"csrf_token": csrf})
    stopped = await store.by_number(2)
    assert stopped and stopped.starts_when_ready_by is None

    # Start anyway: the usual start.
    await client.post("/features/2/start", data={"csrf_token": csrf})
    assert (2, "alexander") in await starts(pool)
    # Once F-1 is delivered, F-2 starts as usual: no choice to make.
    await put(pool, base, S.DONE)
    page = (await client.get("/features/2")).text
    assert ">Start planning</button>" in page and "Start when ready" not in page
    assert 'F-1</a> <span class="muted">delivered</span>' in page
