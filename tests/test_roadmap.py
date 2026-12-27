from __future__ import annotations

import re
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from sf.agents.base import AgentError, AgentRequest, AgentResult, Usage
from sf.db import Pool
from sf.jobs.queue import Job, JobQueue
from sf.models.config import AgentRole, Backend
from sf.orchestrator.feature import FeatureState, FeatureStore
from sf.roadmap import (
    AgentReply,
    Proposal,
    ProposedFeature,
    ProposedMilestone,
    Roadmap,
    RoadmapFlow,
    RoadmapProblems,
    RoadmapStore,
    apply,
    preview,
)
from sf.web import create_app
from tests.test_feature_actions import as_user, jobs
from tests.test_planning import REPO, job
from tests.test_spec_writer import FakeMirror


def feat(id: str, title: str, *needs: str, description: str = "") -> ProposedFeature:
    return ProposedFeature(id=id, title=title, description=description or f"{title}.",
                           needs=list(needs))  # fmt: skip


def ms(title: str, *features: ProposedFeature) -> ProposedMilestone:
    return ProposedMilestone(title=title, description="", features=list(features))


def change(*milestones: ProposedMilestone, removed: tuple[str, ...] = ()) -> Proposal:
    return Proposal(summary="A change", milestones=list(milestones), removed=list(removed))


FIRST = change(
    ms("Accounts", feat("new-1", "Sign up"), feat("new-2", "Log in", "new-1")),
    ms("Notes", feat("new-3", "Write notes", "new-2"), feat("new-4", "Tag notes", "new-3")),
)


def problems_of(roadmap: Roadmap, proposal: Proposal) -> list[str]:
    with pytest.raises(RoadmapProblems) as caught:
        apply(roadmap, proposal)
    return caught.value.problems


# ---- the rules -------------------------------------------------------------------------


def test_a_proposal_numbers_features_and_keeps_their_needs() -> None:
    roadmap = apply(Roadmap(), FIRST)
    assert [(ref, f.title) for ref, _, f in roadmap.numbered()] == [
        ("1.1", "Sign up"), ("1.2", "Log in"), ("2.1", "Write notes"), ("2.2", "Tag notes"),
    ]  # fmt: skip
    refs = roadmap.refs()
    assert [[refs[n] for n in f.needs] for _, _, f in roadmap.numbered()] == [
        [], ["1.1"], ["1.2"], ["2.1"],
    ]  # fmt: skip
    assert roadmap.next_id == 5 and roadmap.next_to_convert() == 0

    # Moving 2.2 before 2.1 renumbers both; ids (and so needs) follow the features.
    swapped = apply(roadmap, change(
        ms("Accounts", feat("1.1", "Sign up"), feat("1.2", "Log in", "1.1")),
        ms("Notes", feat("2.2", "Tag notes", "2.1"), feat("2.1", "Write notes", "1.2")),
    ))  # fmt: skip
    assert swapped.refs() != roadmap.refs()
    p = preview(roadmap, change(
        ms("Accounts", feat("1.1", "Sign up"), feat("1.2", "Log in", "1.1")),
        ms("Notes", feat("2.1", "Write notes", "1.2", description="Markdown notes."),
           feat("new-1", "Share notes", "2.1")),
        ms("Later", feat("2.2", "Tag notes", "2.1")),
    ))  # fmt: skip
    assert [(ref, p.marks[f.id].kind, p.marks[f.id].was) for ref, _, f in p.roadmap.numbered()] == [
        ("1.1", "", ""), ("1.2", "", ""), ("2.1", "changed", ""), ("2.2", "new", ""),
        ("3.1", "moved", "2.2"),
    ]  # fmt: skip
    assert p.removed == [] and not p.problems and p.changes == 3
    # Left out without being in `removed`: refused, so nothing is dropped by mistake.
    forgot = preview(roadmap, change(
        ms("Accounts", feat("1.1", "Sign up"), feat("1.2", "Log in", "1.1")),
        ms("Notes", feat("2.1", "Write notes", "1.2")),
    ))  # fmt: skip
    assert forgot.problems == ["2.2 is missing: list it in a milestone to keep it, or in `removed`"]
    dropped = preview(roadmap, change(
        ms("Accounts", feat("1.1", "Sign up"), feat("1.2", "Log in", "1.1")),
        ms("Notes", feat("2.1", "Write notes", "1.2")), removed=("2.2",),
    ))  # fmt: skip
    assert dropped.removed == [("2.2", "Tag notes")]


def test_milestones_are_built_in_order() -> None:
    roadmap = apply(Roadmap(), FIRST)
    later = change(
        ms("Accounts", feat("1.1", "Sign up"), feat("1.2", "Log in", "2.1")),
        ms("Notes", feat("2.1", "Write notes"), feat("2.2", "Tag notes", "2.1")),
    )
    assert problems_of(roadmap, later) == [
        "1.2 needs 2.1, in a later milestone: milestones are built in order, so move one of them"
    ]
    circle = change(
        ms("Accounts", feat("1.1", "Sign up", "1.2"), feat("1.2", "Log in", "1.1")),
        ms("Notes", feat("2.1", "Write notes"), feat("2.2", "Tag notes")),
    )
    assert any("in a circle: 1.1 → 1.2 → 1.1" in p for p in problems_of(roadmap, circle))
    sloppy = change(ms("Accounts", feat("1.1", "Sign up"), feat("9.9", "Ghost")), ms("Empty"))
    assert problems_of(roadmap, sloppy) == [
        "9.9 isn't a feature on the roadmap (new ones are new-1, new-2…)",
        "milestone 2 (Empty) has no features: leave it out",
        "1.2 is missing: list it in a milestone to keep it, or in `removed`",
        "2.1 is missing: list it in a milestone to keep it, or in `removed`",
        "2.2 is missing: list it in a milestone to keep it, or in `removed`",
    ]


def test_a_converted_milestone_is_locked() -> None:
    roadmap = apply(Roadmap(), FIRST)
    roadmap.milestones[0].converted_by = "alexander"
    roadmap.milestones[0].converted_at = datetime(2026, 12, 26, tzinfo=UTC)
    assert roadmap.locked == 1 and roadmap.next_to_convert() == 1
    # The proposal lists the milestones after the converted one; needs on it are fine.
    fine = change(ms("Notes", feat("2.1", "Write notes", "1.2"), feat("2.2", "Tag notes"),
                     feat("new-1", "Reset password", "1.2")))  # fmt: skip
    after = apply(roadmap, fine)
    assert [ref for ref, _, _ in after.numbered()] == ["1.1", "1.2", "2.1", "2.2", "2.3"]
    assert after.milestones[0] == roadmap.milestones[0]

    touched = change(ms("Notes", feat("1.2", "Log in, better"), feat("2.1", "Write notes"),
                        feat("2.2", "Tag notes")), removed=("1.1",))  # fmt: skip
    assert problems_of(roadmap, touched) == [
        "1.2 is in milestone 1, which is converted and locked: put further work in a later "
        "milestone",
        "1.1 is in milestone 1, which is converted and locked: put further work in a later "
        "milestone",
    ]


# ---- the chat and conversion ----------------------------------------------------------


class Agent:
    name = Backend.CLAUDE

    def __init__(self, *replies: AgentReply | Exception) -> None:
        self.replies = list(replies)
        self.requests: list[AgentRequest] = []

    async def run(self, request: AgentRequest) -> AgentResult:
        self.requests.append(request)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return AgentResult(backend=self.name, output=reply, changed_files=[],
                           usage=Usage(cost_usd=0.1))  # fmt: skip


def reply_job(message: int, jid: int) -> Job:
    found = job("roadmap.reply", 0, jid=jid)
    found.payload = {"repo": REPO, "message": message}
    return found


def flow_with(pool: Pool, agent: Agent, tmp_path: Path) -> RoadmapFlow:
    return RoadmapFlow(RoadmapStore(pool), FeatureStore(pool), JobQueue(pool), agent=agent,
                       mirrors={REPO: FakeMirror(tmp_path)})  # type: ignore[dict-item]  # fmt: skip


async def test_the_agent_proposes_and_a_person_accepts(pool: Pool, tmp_path: Path) -> None:
    bad = change(ms("Accounts", feat("new-1", "Sign up", "new-2")),
                 ms("Notes", feat("new-2", "Write notes")))  # fmt: skip
    agent = Agent(
        AgentReply(reply="Two milestones.", change=bad),
        AgentReply(reply="Two milestones: accounts, then notes.", change=FIRST),
    )
    flow = flow_with(pool, agent, tmp_path)
    store = flow.store
    asked = await flow.say(REPO, "alexander", "Plan accounts and notes")
    assert ("roadmap.reply", {"repo": REPO, "message": asked.id}) in await jobs(pool)
    assert await flow.reply(reply_job(asked.id, 1)) == {"proposal": True}
    # The first proposal broke the order: the agent was told why and answered again.
    assert len(agent.requests) == 2
    first, second = agent.requests
    assert first.role == AgentRole.ROADMAP and "Plan accounts and notes" in first.prompt
    assert "(empty: no milestones yet)" in first.prompt and "abc123def456" in first.prompt
    assert "new-1 needs new-2, in a later milestone" in second.prompt
    [_, answer] = await store.messages(REPO)
    assert answer.status == "open" and answer.author is None and answer.cost_usd > 0

    assert await flow.accept(REPO, answer.id, "alexander") == 1
    version, roadmap = await store.current(REPO)
    assert version == 1 and [m.title for m in roadmap.milestones] == ["Accounts", "Notes"]
    assert (await store.get(answer.id)).status == "accepted"  # type: ignore[union-attr]
    with pytest.raises(ValueError, match="isn't open any more"):
        await flow.accept(REPO, answer.id, "alexander")

    # A proposal made on version 1 is stale once version 2 exists.
    agent.replies += [AgentReply(reply="Drop tags?", change=change(
        ms("Accounts", feat("1.1", "Sign up"), feat("1.2", "Log in", "1.1")),
        ms("Notes", feat("2.1", "Write notes", "1.2")), removed=("2.2",)))]  # fmt: skip
    again = await flow.say(REPO, "alexander", "Drop tags")
    await flow.reply(reply_job(again.id, 2))
    proposal = (await store.messages(REPO))[-1]
    await store.save(REPO, 1, roadmap, author="dana", summary="meanwhile")
    with pytest.raises(ValueError, match="changed since"):
        await flow.accept(REPO, proposal.id, "alexander")
    assert (await store.get(proposal.id)).status == "stale"  # type: ignore[union-attr]


async def test_a_failed_run_is_said_in_the_chat(pool: Pool, tmp_path: Path) -> None:
    flow = flow_with(pool, Agent(AgentError("timed out")), tmp_path)
    first = await flow.say(REPO, "alexander", "Hello")
    second = await flow.say(REPO, "alexander", "Are you there?")
    later = {"ignored": "a later message is answered instead"}
    assert await flow.reply(reply_job(first.id, 1)) == later
    assert await flow.reply(reply_job(second.id, 2)) == {"failed": "timed out"}
    last = (await flow.store.messages(REPO))[-1]
    assert last.failed and last.body == "I couldn't answer: timed out" and last.proposal is None


async def test_milestones_convert_in_order_then_lock(pool: Pool, tmp_path: Path) -> None:
    flow = flow_with(pool, Agent(), tmp_path)
    await flow.store.save(REPO, 0, apply(Roadmap(), FIRST), author="alexander", summary="first")
    with pytest.raises(ValueError, match="milestone 2 can't be converted now"):
        await flow.convert(REPO, 2, "alexander", start=False)

    made = await flow.convert(REPO, 1, "alexander", start=False)
    assert [(f.title, f.state, f.owner) for f in made] == [
        ("Sign up", FeatureState.DRAFT, "alexander"), ("Log in", FeatureState.DRAFT, "alexander"),
    ]  # fmt: skip
    assert made[1].description == (
        "Log in.\n\nFrom the roadmap: 1.2, milestone 1 (Accounts).\n\n"
        f"Builds on: 1.1 Sign up (F-{made[0].number})."
    )
    version, roadmap = await flow.store.current(REPO)
    assert version == 2 and roadmap.milestones[0].locked
    assert [f.feature for f in roadmap.milestones[0].features] == [f.number for f in made]
    assert not [j for j in await jobs(pool) if j[0] == "feature.start"]
    with pytest.raises(ValueError, match="milestone 1 can't be converted now"):
        await flow.convert(REPO, 1, "alexander", start=False)

    # Milestone 2 builds on F-2, not delivered yet: its requests wait instead of starting.
    started = await flow.convert(REPO, 2, "dana", start=True)
    assert not [p for k, p in await jobs(pool) if k == "feature.start"]
    assert [(f.needs, f.starts_when_ready_by) for f in started] == [
        ([made[1].number], "dana"), ([started[0].number], "dana"),
    ]  # fmt: skip
    assert "Builds on: 1.2 Log in (F-" in started[0].description


# ---- the screen ------------------------------------------------------------------------


@pytest.fixture
async def client(pool: Pool) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(pool, repos=[REPO])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://testserver") as c:  # fmt: skip
        yield c


async def test_the_roadmap_screen(pool: Pool, client: httpx.AsyncClient, tmp_path: Path) -> None:
    csrf = await as_user(pool, client, "alexander")
    page = (await client.get("/roadmap")).text
    assert '<a href="/roadmap" aria-current="page">Roadmap</a>' in page
    assert page.index('href="/roadmap"') < page.index('href="/board"')
    assert "No milestones yet" in page

    sent = await client.post("/roadmap/say", data={"csrf_token": csrf, "repo": REPO,
                                                   "body": "Plan accounts"})  # fmt: skip
    assert sent.status_code == 303
    [(_, payload)] = [j for j in await jobs(pool) if j[0] == "roadmap.reply"]
    assert "Waiting for the roadmap agent to start" in (await client.get("/roadmap")).text

    flow = flow_with(pool, Agent(AgentReply(reply="Here is a plan.", change=FIRST)), tmp_path)
    await flow.reply(reply_job(payload["message"], 7))
    page = (await client.get("/roadmap")).text
    assert "Proposed: A change" in page and page.count('class="tag change-add">new') == 4
    message = re.search(r'name="message" value="(\d+)"', page)
    assert message
    accepted = await client.post("/roadmap/accept", data={"csrf_token": csrf, "repo": REPO,
                                                          "message": message.group(1)})  # fmt: skip
    assert accepted.status_code == 303
    page = (await client.get("/roadmap")).text
    assert "Milestone 1: Accounts" in page and '<span class="id">1.2</span>' in page
    assert page.count("Convert to feature requests") == 1  # only the first milestone
    assert "accepted</span> A change" in page

    converted = await client.post("/roadmap/convert", data={
        "csrf_token": csrf, "repo": REPO, "milestone": "1", "then": "start"})  # fmt: skip
    assert converted.status_code == 303
    page = (await client.get("/roadmap")).text
    assert "converted</span> by alexander" in page and 'href="/features/1">F-1</a>' in page
    assert '<time class="when" datetime="' in page and "/static/time.js?v=" in page
    assert "/static/release.js?v=" in page and '<div id="page" data-assets="' in page
    # Sign up starts; Log in needs it, so it waits until Sign up is delivered.
    assert [p["number"] for k, p in await jobs(pool) if k == "feature.start"] == [1]
    # Progress (7.9): the milestone's share delivered, and what each feature does now.
    assert "0 of 2 delivered" in page and 'class="step-inline step-queued"' in page
    async with pool.connection() as conn:
        await conn.execute("UPDATE features SET state = 'done' WHERE number = 1")
    page = (await client.get("/roadmap")).text
    assert "1 of 2 delivered · 1 verified done" in page and 'style="width: 50%"' in page

    refused = await client.post("/roadmap/convert", data={
        "csrf_token": csrf, "repo": REPO, "milestone": "1", "then": "draft"})  # fmt: skip
    assert "error=" in refused.headers["location"]
    other = await client.post("/roadmap/say", data={"csrf_token": csrf, "repo": "x/y",
                                                    "body": "hi"})  # fmt: skip
    assert other.status_code == 409


async def test_repo_copies_made_on_first_use_are_used(pool: Pool, tmp_path: Path) -> None:
    class Copies(dict[str, FakeMirror]):  # like `Mirrors`: empty until a repo is asked for
        def __missing__(self, repo: str) -> FakeMirror:
            mirror = self[repo] = FakeMirror(tmp_path)
            return mirror

    agent = Agent(AgentReply(reply="Hello.", change=None))
    flow = RoadmapFlow(RoadmapStore(pool), FeatureStore(pool), JobQueue(pool), agent=agent,
                       mirrors=Copies())  # type: ignore[arg-type]  # fmt: skip
    asked = await flow.say(REPO, "alexander", "Hi")
    assert await flow.reply(reply_job(asked.id, 1)) == {"proposal": False}


async def test_a_job_that_fails_for_good_says_so(pool: Pool, tmp_path: Path) -> None:
    flow = flow_with(pool, Agent(RuntimeError("boom")), tmp_path)
    asked = await flow.say(REPO, "alexander", "Hi")
    first = reply_job(asked.id, 1)
    first.attempts, first.max_attempts = 1, 2
    with pytest.raises(RuntimeError):
        await flow.reply(first)
    assert [m.author for m in await flow.store.messages(REPO)] == ["alexander"]  # retried
    flow.agent = Agent(RuntimeError("boom"))
    last = reply_job(asked.id, 1)
    last.attempts, last.max_attempts = 2, 2
    with pytest.raises(RuntimeError):
        await flow.reply(last)
    answer = (await flow.store.messages(REPO))[-1]
    assert answer.failed and "RuntimeError('boom')" in answer.body


async def test_the_screen_links_the_running_agent(pool: Pool, client: httpx.AsyncClient) -> None:
    csrf = await as_user(pool, client, "alexander")
    await client.post("/roadmap/say", data={"csrf_token": csrf, "repo": REPO, "body": "Plan"})
    assert "Waiting for the roadmap agent to start" in (await client.get("/roadmap")).text
    async with pool.connection() as conn:
        await conn.execute(
            "INSERT INTO running_agents (repo, feature, task, role, backend, model, run,"
            " transcript) VALUES (%s, NULL, NULL, 'roadmap', 'claude', 'sonnet',"
            " 'roadmap-1a2b3c', '/runs/roadmap-1a2b3c.jsonl')",
            (REPO,),
        )
    page = (await client.get("/roadmap")).text
    assert '<a href="/runs/roadmap-1a2b3c">watch it work</a>' in page
    assert "Roadmap agent runs (1)" in page and "run-live" in page
    run = (await client.get("/runs/roadmap-1a2b3c")).text
    assert f'<a href="/roadmap?repo={REPO}">Roadmap</a>' in run
