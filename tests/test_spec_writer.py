from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import pytest

from sf.agents.base import AgentRequest, AgentResult, ToolPolicy, Usage
from sf.db import Pool
from sf.github.client import GitHubClient
from sf.github.issues import Issues
from sf.jobs.queue import JobQueue
from sf.models.config import AgentRole, Backend
from sf.orchestrator.feature import FeatureState, FeatureStore
from sf.orchestrator.planning import PlanningFlow
from sf.orchestrator.router import route
from sf.pipelines.planning.spec_writer import (
    Reply,
    SpecDraftOutput,
    SpecDraftStore,
    SpecWriter,
    check_draft,
    slugify,
)
from sf.workspace import RepoMirror, Workspace
from tests.test_planning import REPO, FakeGitHub, event, job

S = FeatureState
PACKAGES = {"packages/notes-core", "apps/notes-cli"}


@pytest.fixture
def gh() -> FakeGitHub:
    return FakeGitHub()


def spec(*, feature: int = 3, version: int = 1, acs: str | None = None, questions: str = "") -> str:
    acs = acs or (
        "### AC-1: Filter by two tags\nGiven notes tagged a and b\n"
        "When I run `notes list --tag a --tag b`\nThen only notes with both tags are listed\n"
    )
    return (
        f"---\nfeature: {feature}\nversion: {version}\nstatus: draft\nrisk: low\n"
        "packages: [apps/notes-cli, packages/notes-core]\n---\n\n"
        "# Filter notes by several tags\n\n## Problem\nOne tag is not enough.\n\n"
        "## Scope\nThe CLI list command.\n\n## Non-goals\nThe API.\n\n"
        "## Behavior\nRepeated --tag flags combine with AND.\n\n"
        f"## Acceptance criteria\n{acs}\n## Contracts\n`--tag TAG` (repeatable)\n\n"
        "## Affected packages\n- apps/notes-cli: flag\n\n## Risks and rollout\nNone.\n\n"
        f"## Open questions\n{questions}"
    )


# ---- pure parts ------------------------------------------------------------------------


def test_slugify() -> None:
    assert (
        slugify("Filter notes by several tags in the CLI")
        == "filter-notes-by-several-tags-in-the-cli"
    )
    assert slugify("Ünïcode & “quotes”: OK!") == "unicode-quotes-ok"
    assert slugify("a" * 30 + " " + "b" * 30) == "a" * 30
    assert slugify("!!!") == "feature"


def test_check_draft() -> None:
    parsed, issues = check_draft(
        spec(), number=3, version=1, known_packages=PACKAGES, previous=None
    )
    assert parsed is not None and issues == []

    bad = spec(feature=4, acs="### AC-1: Vague\nIt works.\n").replace("## Scope", "## Scop")
    _, issues = check_draft(
        bad, number=3, version=1, known_packages={"apps/notes-cli"}, previous=None
    )
    assert sorted(i.code for i in issues) == [
        "spec.ac_format", "spec.feature", "spec.missing_section", "spec.unknown_package",
    ]  # fmt: skip

    _, issues = check_draft(
        "no front matter", number=3, version=1, known_packages=PACKAGES, previous=None
    )
    assert [i.code for i in issues] == ["spec.parse"]


# ---- the writer ------------------------------------------------------------------------


class ScriptedAgent:
    name = Backend.CLAUDE

    def __init__(self, *drafts: str) -> None:
        self.drafts = list(drafts)
        self.requests: list[AgentRequest] = []
        self.replies: list[tuple[int, str]] = []

    async def run(self, request: AgentRequest) -> AgentResult:
        self.requests.append(request)
        markdown = self.drafts.pop(0)
        return AgentResult(
            backend=self.name,
            output=SpecDraftOutput(
                markdown=markdown,
                summary="Adds AND tag filters. CLI only.",
                replies=[Reply(comment_id=c, reply=r) for c, r in self.replies],
            ),
            changed_files=[],
            usage=Usage(cost_usd=0.25, duration_s=30),
            transcript_path=Path(f"/runs/spec-{len(self.requests)}.jsonl"),
        )


class FakeMirror:
    def __init__(self, root: Path) -> None:
        self.root = root

    @contextlib.asynccontextmanager
    async def checkout(self, ref: str = "main", *, fetch: bool = True) -> AsyncIterator[Workspace]:
        yield Workspace(path=self.root, sha="abc123def4567890", mirror=self.root)


def write(root: Path, rel: str, text: str) -> None:
    (root / rel).parent.mkdir(parents=True, exist_ok=True)
    (root / rel).write_text(text)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    write(tmp_path, "pyproject.toml", '[tool.uv.workspace]\nmembers = ["packages/*", "apps/*"]\n')
    write(tmp_path, ".github/CODEOWNERS", "* @ameliohin\n")
    for path, name, deps in (
        ("packages/notes-core", "notes-core", "[]"),
        ("apps/notes-cli", "notes-cli", '["notes-core"]'),
    ):
        write(
            tmp_path,
            f"{path}/pyproject.toml",
            f'[project]\nname = "{name}"\ndependencies = {deps}\n',
        )
    return tmp_path


def make_flow(pool: Pool, gh: FakeGitHub, repo: Path, agent: ScriptedAgent) -> PlanningFlow:
    drafts = SpecDraftStore(pool)
    mirrors = cast(dict[str, RepoMirror], {REPO: FakeMirror(repo)})
    return PlanningFlow(
        FeatureStore(pool),
        JobQueue(pool),
        lambda r: Issues(cast(GitHubClient, gh), r),
        writer=SpecWriter(agent, mirrors, drafts),
        drafts=drafts,
    )


async def drafting(flow: PlanningFlow, gh: FakeGitHub) -> None:
    gh.issue(
        3,
        title="Filter notes by several tags in the CLI",
        body="Let `notes list` take several tags.\n\n<!-- sf:status -->\nold\n<!-- /sf:status -->",
    )
    gh.comments[3] = [
        {"id": 1, "user": {"login": "ameliohin", "type": "User"}, "body": "AND, not OR."},
        {"id": 2, "user": {"login": "ameliohin", "type": "User"}, "body": "/sf start"},
        {"id": 3, "user": {"login": "sf[bot]", "type": "Bot"}, "body": "pong"},
    ]
    await flow.start(job("feature.start", 3, via="command", actor="ameliohin"))


async def test_writer_retries_with_the_problems_then_moves_to_review(
    pool: Pool, gh: FakeGitHub, repo: Path
) -> None:
    agent = ScriptedAgent(spec(acs="### AC-1: Vague\nIt works.\n"), spec())
    flow = make_flow(pool, gh, repo, agent)
    await drafting(flow, gh)

    result = await flow.draft_spec(job("spec.draft", 3))
    assert result["state"] == "spec_review" and result["valid"] and result["cost_usd"] == 0.5

    first, second = agent.requests
    assert first.role == AgentRole.SPEC_WRITER and first.tools == ToolPolicy.READ_ONLY
    assert "Let `notes list` take several tags." in first.prompt
    assert "sf:status" not in first.prompt  # our status block is not part of the request
    assert '<comment author="ameliohin">\nAND, not OR.' in first.prompt
    assert "/sf start" not in first.prompt and "pong" not in first.prompt
    assert "| `apps/notes-cli` | notes-cli | `packages/notes-core` |" in first.prompt
    assert "specs/3-filter-notes-by-several-tags-in-the-cli/spec.md" in first.prompt
    assert "previous draft failed" not in first.prompt
    assert "spec.ac_format: [AC-1] missing Given/When/Then" in second.prompt
    assert "### AC-1: Vague" in second.prompt

    feature = await FeatureStore(pool).get(REPO, 3)
    assert feature and feature.cost_usd == Decimal("0.5")
    draft = await SpecDraftStore(pool).latest(REPO, 3)
    assert draft and draft.valid and draft.attempts == 2 and draft.base_sha.startswith("abc123")
    assert feature.data["spec_draft"] == {"id": draft.id, "version": 1, "path": draft.path}
    body = gh.issues[3]["body"]
    assert "**State:** spec review" in body and "draft v1" in body
    assert "spec v1 drafted (2 attempts, $0.50)" in body
    assert gh.labels_of(3) == ["sf:feature", "sf:state/spec_review"]

    # The job retried (say, the worker died after the transition): nothing runs again.
    assert await flow.draft_spec(job("spec.draft", 3)) == {"ignored": "not drafting (spec_review)"}
    assert len(agent.requests) == 2


async def test_a_retried_job_reuses_its_stored_draft(
    pool: Pool, gh: FakeGitHub, repo: Path
) -> None:
    agent = ScriptedAgent(spec())
    flow = make_flow(pool, gh, repo, agent)
    await drafting(flow, gh)
    feature = await FeatureStore(pool).get(REPO, 3)
    assert feature
    # The first try stored its draft and then died before the transition.
    await SpecWriter(agent, flow.writer.mirrors, SpecDraftStore(pool)).write(  # type: ignore[union-attr]
        1, REPO, gh.issues[3], []
    )
    result = await flow.draft_spec(job("spec.draft", 3))
    assert result["state"] == "spec_review" and len(agent.requests) == 1


async def test_open_questions_ask_a_human_and_retry_resumes(
    pool: Pool, gh: FakeGitHub, repo: Path
) -> None:
    unsure = spec(questions="- Should tags match case-insensitively?\n")
    agent = ScriptedAgent(unsure, unsure, unsure, spec())
    flow = make_flow(pool, gh, repo, agent)
    await drafting(flow, gh)

    result = await flow.draft_spec(job("spec.draft", 3))
    assert result["state"] == "blocked_human" and not result["valid"]
    assert gh.labels_of(3) == ["sf:feature", "sf:human", "sf:state/blocked_human"]
    asked = gh.comments[3][-1]["body"]
    assert "needs answers" in asked and "Should tags match case-insensitively?" in asked
    assert "`/sf retry`" in asked

    # The same job again doesn't comment twice.
    await flow.draft_spec(job("spec.draft", 3))
    assert sum("needs answers" in c["body"] for c in gh.comments[3]) == 1

    [spec_job] = route(event_for_retry())
    assert spec_job.kind == "feature.retry"
    assert await flow.retry(job("feature.retry", 3, actor="ameliohin")) == {
        "state": "spec_drafting"
    }
    drafts = [j for j in await JobQueue(pool).list() if j.kind == "spec.draft"]
    assert len(drafts) == 2  # a fresh draft job for the resumed state
    assert gh.labels_of(3) == ["sf:feature", "sf:state/spec_drafting"]


def event_for_retry() -> Any:
    from sf.events.models import EventKind

    return event(EventKind.COMMENT_CREATED, body="/sf retry")


async def test_an_existing_spec_is_amended(pool: Pool, gh: FakeGitHub, repo: Path) -> None:
    write(repo, "specs/3-tags/spec.md", spec().replace("status: draft", "status: approved"))
    agent = ScriptedAgent(spec(version=2))
    flow = make_flow(pool, gh, repo, agent)
    await drafting(flow, gh)
    result = await flow.draft_spec(job("spec.draft", 3))
    assert result["valid"]
    [request] = agent.requests
    assert "already has a spec at `specs/3-tags/spec.md` (version 1)" in request.prompt
    draft = await SpecDraftStore(pool).latest(REPO, 3)
    assert draft and draft.path == "specs/3-tags/spec.md" and draft.version == 2
