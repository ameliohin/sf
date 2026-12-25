"""Spec and plan critics (roadmap 1.6, 1.8)."""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast

import httpx

from sf.agents.base import AgentError, AgentRequest, AgentResult, ToolPolicy, Usage
from sf.agents.ledger import Ledger
from sf.agents.router import RoutingBackend
from sf.db import Pool
from sf.jobs.queue import JobQueue
from sf.models.config import AgentRole, Backend
from sf.orchestrator.feature import FeatureState, FeatureStore
from sf.orchestrator.notes import NoteStore
from sf.pipelines.planning.critic import Critic, CriticFinding, CriticOutput, CritiqueStore
from sf.pipelines.planning.spec_writer import (
    SpecDraftOutput,
    SpecDraftStore,
    SpecWriter,
)
from sf.sandbox import LocalSandbox
from sf.workspace import RepoMirror
from tests.test_feature_actions import as_user, client
from tests.test_planning import job
from tests.test_spec_writer import REPO, FakeMirror, drafting, repo, spec

__all__ = ["client", "repo"]
S = FeatureState


class Agents:
    """The spec writer and the critic, scripted: the writer on Claude, the critic on what
    the router would pick for it (Codex, avoiding the writer's backend)."""

    def __init__(self, *verdicts: CriticOutput | Exception) -> None:
        self.verdicts = list(verdicts)
        self.requests: list[AgentRequest] = []
        self.name = Backend.CLAUDE

    async def run(self, request: AgentRequest) -> AgentResult:
        self.requests.append(request)
        if request.role == AgentRole.SPEC_WRITER:
            output: Any = SpecDraftOutput(markdown=spec(), summary="Adds AND tag filters.")
            backend = Backend.CLAUDE
        else:
            verdict = self.verdicts.pop(0)
            if isinstance(verdict, Exception):
                raise verdict
            output, backend = verdict, Backend.CODEX
        return AgentResult(backend=backend, output=output, changed_files=[],
                           usage=Usage(cost_usd=0.1, duration_s=5))  # fmt: skip


class Mirror(FakeMirror):
    async def show(self, ref: str, path: str) -> None:
        return None  # nothing committed yet


class NoApprovals:
    async def for_item(self, item: object) -> list[object]:
        return []


class Gate:
    """Only what the flow reads before the gate runs: approvals, for a revision's notes."""

    approvals = NoApprovals()


class NoPolicy:
    async def file(self, path: str, ref: str) -> None:
        return None  # the bundled default: max_critic_rounds 2


def make_flow(pool: Pool, repo: Path, agents: Agents) -> Any:
    from sf.orchestrator.planning import PlanningFlow

    drafts = SpecDraftStore(pool)
    mirrors = cast(dict[str, RepoMirror], {REPO: Mirror(repo)})
    return PlanningFlow(
        FeatureStore(pool), JobQueue(pool), NoteStore(pool),
        writer=SpecWriter(agents, mirrors, drafts), drafts=drafts,  # type: ignore[arg-type]
        repos=lambda r: NoPolicy(),  # type: ignore[arg-type,return-value]
        gatekeeper=Gate(),  # type: ignore[arg-type]
        critic=Critic(agents, mirrors), critiques=CritiqueStore(pool),  # type: ignore[arg-type]
        ledger=Ledger(pool),
    )  # fmt: skip


BLOCKING = CriticOutput(summary="AC-1 can't be tested.", findings=[
    CriticFinding(severity="blocking", ref="AC-1", problem="Which order?",
                  fix="Say: newest first."),
    CriticFinding(severity="suggestion", ref="Scope", problem="Mention JSON output.",
                  fix="Add it."),
])  # fmt: skip
CLEAN = CriticOutput(summary="A clear spec.", findings=[])


async def critique_jobs(pool: Pool) -> list[Any]:
    return sorted((j for j in await JobQueue(pool).list() if j.kind == "doc.critique"),
                  key=lambda j: j.id)  # fmt: skip


async def run_critic(flow: Any, pool: Pool, n: int) -> dict[str, Any]:
    queued = await critique_jobs(pool)
    assert len(queued) == n, [j.key for j in queued]
    return await flow.critique(queued[-1])


async def test_blocking_findings_go_back_to_the_writer_then_to_people(
    pool: Pool, repo: Path
) -> None:
    agents = Agents(BLOCKING, CLEAN)
    flow = make_flow(pool, repo, agents)
    await drafting(flow, pool)
    assert (await flow.draft_spec(job("spec.draft", 3)))["state"] == "spec_review"

    # The writer ran on Claude (the ledger has none here: the fakes skip the router).
    result = await run_critic(flow, pool, 1)
    assert result["state"] == "spec_drafting" and result["blocking"] == 1
    critic_request = agents.requests[-1]
    assert critic_request.role == AgentRole.SPEC_CRITIC
    assert critic_request.tools == ToolPolicy.READ_ONLY
    assert "Let `notes list` take several tags" in critic_request.prompt
    assert "### AC-1" in critic_request.prompt
    feature = await FeatureStore(pool).get(REPO, 3)
    assert feature and feature.data["critic_rounds"] == 1
    assert (await FeatureStore(pool).history(REPO, 3))[-1].reason == (
        "the spec critic found 1 blocking problem (round 1)"
    )

    # The writer revises with the critic's points as review notes.
    await flow.draft_spec(job("spec.draft", 3).model_copy(update={"id": 2}))
    revision = agents.requests[-1]
    assert revision.role == AgentRole.SPEC_WRITER
    assert 'author="spec critic (agent)"' in revision.prompt
    assert "AC-1: Which order? Fix: Say: newest first." in revision.prompt
    assert "Mention JSON" not in revision.prompt  # suggestions aren't sent back

    result = await run_critic(flow, pool, 2)
    assert result["state"] == "spec_approval" and result["blocking"] == 0
    feature = await FeatureStore(pool).get(REPO, 3)
    assert feature and feature.data["critic_rounds"] == 0
    assert (await FeatureStore(pool).history(REPO, 3))[-1].reason == (
        "spec v1 ready for review (critic: no blocking problems after 1 revision)"
    )
    note = (await NoteStore(pool).for_feature(REPO, 3))[-1]
    assert "The spec critic found no blocking problems after 1 revision." in note.body
    assert feature.cost_usd > 0  # the critic's runs are the feature's cost too


async def test_the_critic_stops_after_the_policys_rounds(pool: Pool, repo: Path) -> None:
    agents = Agents(BLOCKING, BLOCKING, BLOCKING)
    flow = make_flow(pool, repo, agents)
    await drafting(flow, pool)
    await flow.draft_spec(job("spec.draft", 3))
    for round_ in (1, 2):
        assert (await run_critic(flow, pool, round_))["state"] == "spec_drafting"
        await flow.draft_spec(job("spec.draft", 3).model_copy(update={"id": round_ + 1}))
    result = await run_critic(flow, pool, 3)
    assert result["state"] == "spec_approval" and result["blocking"] == 1
    note = (await NoteStore(pool).for_feature(REPO, 3))[-1]
    assert "still sees **1 blocking problem** after 2 revisions" in note.body


async def test_a_failing_critic_never_stops_the_feature(pool: Pool, repo: Path) -> None:
    flow = make_flow(pool, repo, Agents(AgentError("timed out")))
    await drafting(flow, pool)
    await flow.draft_spec(job("spec.draft", 3))
    queued = (await critique_jobs(pool))[0]
    assert (await flow.critique(queued))["state"] == "spec_approval"
    [found] = await CritiqueStore(pool).for_feature(REPO, 3, "spec")
    assert found.error == "timed out" and found.findings == []
    # A retried job doesn't run the critic again.
    assert "ignored" in await flow.critique(queued)


class Plain:
    def __init__(self, name: Backend) -> None:
        self.name = name
        self.ran: list[AgentRequest] = []

    async def run(self, request: AgentRequest) -> AgentResult:
        self.ran.append(request)
        return AgentResult(backend=self.name, output="ok", changed_files=[], usage=Usage())


async def test_the_router_runs_a_critic_on_another_backend(tmp_path: Path) -> None:
    claude, codex = Plain(Backend.CLAUDE), Plain(Backend.CODEX)
    router = RoutingBackend({Backend.CLAUDE: claude, Backend.CODEX: codex},  # type: ignore[dict-item]
                            sandbox=LocalSandbox(), fallback=[Backend.CLAUDE])  # fmt: skip
    ask = AgentRequest(role=AgentRole.SPEC_CRITIC, prompt="p", workdir=tmp_path,
                       tools=ToolPolicy.READ_ONLY)  # fmt: skip
    assert (
        await router.run(ask.model_copy(update={"avoid_backend": Backend.CLAUDE}))
    ).backend == Backend.CODEX  # no route of its own on Codex: Codex with its default model
    assert (await router.run(ask)).backend == Backend.CLAUDE  # nothing to avoid
    alone = RoutingBackend({Backend.CLAUDE: claude}, sandbox=LocalSandbox())  # type: ignore[dict-item]
    assert (
        await alone.run(ask.model_copy(update={"avoid_backend": Backend.CLAUDE}))
    ).backend == Backend.CLAUDE  # no other backend: the writer's, rather than none


async def test_the_spec_screen_shows_the_critique(
    pool: Pool, repo: Path, client: httpx.AsyncClient
) -> None:
    await as_user(pool, client, "alexander")
    flow = make_flow(pool, repo, Agents(BLOCKING, CLEAN))
    await drafting(flow, pool)
    await flow.draft_spec(job("spec.draft", 3))
    page = (await client.get("/features/3/spec")).text
    assert "The spec critic is reviewing this revision" in page
    await run_critic(flow, pool, 1)
    feature = await FeatureStore(pool).get(REPO, 3)
    assert feature and feature.state.display == "spec drafting"
    first = feature.data["revision"]["from"]
    page = (await client.get(f"/features/3/spec?rev={first}")).text
    assert "1 blocking problem, 1 suggestion</strong>" in page
    assert "is revising this spec for the critic" in page and "max_critic_rounds" not in page
    assert "Which order?" in page and "Say: newest first." in page
    assert 'href="#ac-1"' in page or ">AC-1<" in page
    assert "on codex" in page
