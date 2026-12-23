from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from decimal import Decimal
from pathlib import Path
from typing import cast

import pytest

from sf.agents.base import AgentRequest, AgentResult, ToolPolicy, Usage
from sf.db import Pool
from sf.jobs.queue import JobQueue
from sf.models.config import AgentRole, Backend
from sf.orchestrator.feature import FeatureState, FeatureStore
from sf.orchestrator.notes import NoteStore
from sf.orchestrator.planning import PlanningFlow
from sf.pipelines.planning.spec_writer import (
    Reply,
    SpecDraftOutput,
    SpecDraftStore,
    SpecWriter,
    check_draft,
    slugify,
)
from sf.workspace import RepoMirror, Workspace
from tests.db_fixtures import new_feature
from tests.test_planning import REPO, job

S = FeatureState
PACKAGES = {"packages/notes-core", "apps/notes-cli"}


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


def make_flow(pool: Pool, repo: Path, agent: ScriptedAgent) -> PlanningFlow:
    drafts = SpecDraftStore(pool)
    mirrors = cast(dict[str, RepoMirror], {REPO: FakeMirror(repo)})
    return PlanningFlow(
        FeatureStore(pool),
        JobQueue(pool),
        NoteStore(pool),
        writer=SpecWriter(agent, mirrors, drafts),
        drafts=drafts,
    )


async def drafting(flow: PlanningFlow, pool: Pool) -> None:
    await new_feature(
        pool,
        3,
        "Filter notes by several tags in the CLI",
        "Let `notes list` take several tags. AND, not OR.",
        started=False,
    )
    await flow.start(job("feature.start", 3))


async def test_writer_retries_with_the_problems_then_moves_to_review(
    pool: Pool, repo: Path
) -> None:
    agent = ScriptedAgent(spec(acs="### AC-1: Vague\nIt works.\n"), spec())
    flow = make_flow(pool, repo, agent)
    await drafting(flow, pool)

    result = await flow.draft_spec(job("spec.draft", 3))
    assert result["state"] == "spec_review" and result["valid"] and result["cost_usd"] == 0.5

    first, second = agent.requests
    assert first.role == AgentRole.SPEC_WRITER and first.tools == ToolPolicy.READ_ONLY
    assert '<feature title="Filter notes by several tags in the CLI">' in first.prompt
    assert "Let `notes list` take several tags. AND, not OR." in first.prompt
    assert "feature F-3" in first.prompt and "issue" not in first.prompt.lower().split("## ")[0]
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
    assert feature.state == S.SPEC_REVIEW
    history = await FeatureStore(pool).history(REPO, 3)
    assert history[-1].reason == "spec v1 drafted (2 attempts, $0.50)"

    # The job retried (say, the worker died after the transition): nothing runs again.
    assert await flow.draft_spec(job("spec.draft", 3)) == {"ignored": "not drafting (spec_review)"}
    assert len(agent.requests) == 2


async def test_a_retried_job_reuses_its_stored_draft(pool: Pool, repo: Path) -> None:
    agent = ScriptedAgent(spec())
    flow = make_flow(pool, repo, agent)
    await drafting(flow, pool)
    request = {"number": 3, "title": "Filter notes by several tags in the CLI", "body": "x"}
    # The first try stored its draft and then died before the transition.
    await SpecWriter(agent, flow.writer.mirrors, SpecDraftStore(pool)).write(  # type: ignore[union-attr]
        1, REPO, request, []
    )
    result = await flow.draft_spec(job("spec.draft", 3))
    assert result["state"] == "spec_review" and len(agent.requests) == 1


async def test_open_questions_ask_a_human_and_retry_resumes(pool: Pool, repo: Path) -> None:
    unsure = spec(questions="- Should tags match case-insensitively?\n")
    agent = ScriptedAgent(unsure, unsure, unsure, spec())
    flow = make_flow(pool, repo, agent)
    await drafting(flow, pool)

    result = await flow.draft_spec(job("spec.draft", 3))
    assert result["state"] == "blocked_human" and not result["valid"]
    [asked] = await NoteStore(pool).for_feature(REPO, 3)
    assert asked.kind == "question" and "needs answers" in asked.body
    assert "Should tags match case-insensitively?" in asked.body and "**Retry**" in asked.body

    # The same job again doesn't ask twice.
    await flow.draft_spec(job("spec.draft", 3))
    assert len(await NoteStore(pool).for_feature(REPO, 3)) == 1

    assert await flow.retry(job("feature.retry", 3)) == {"state": "spec_drafting"}
    drafts = [j for j in await JobQueue(pool).list() if j.kind == "spec.draft"]
    assert len(drafts) == 2  # a fresh draft job for the resumed state


async def test_an_existing_spec_is_amended(pool: Pool, repo: Path) -> None:
    write(repo, "specs/3-tags/spec.md", spec().replace("status: draft", "status: approved"))
    agent = ScriptedAgent(spec(version=2))
    flow = make_flow(pool, repo, agent)
    await drafting(flow, pool)
    result = await flow.draft_spec(job("spec.draft", 3))
    assert result["valid"]
    [request] = agent.requests
    assert "already has a spec at `specs/3-tags/spec.md` (version 1)" in request.prompt
    draft = await SpecDraftStore(pool).latest(REPO, 3)
    assert draft and draft.path == "specs/3-tags/spec.md" and draft.version == 2
