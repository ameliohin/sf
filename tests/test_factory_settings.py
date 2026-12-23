"""Factory settings in the database (roadmap 5.6): models and routing per role, edited by
admins in the UI, versioned, and applied by `sf serve` without a restart."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from pathlib import Path
from urllib.parse import quote

import httpx
import pytest
from pydantic import ValidationError

from sf.agents.base import (
    AgentError,
    AgentRequest,
    AgentResult,
    AgentUnavailable,
    ToolPolicy,
    Usage,
)
from sf.agents.ledger import Ledger, spending_report
from sf.agents.router import RoutingBackend
from sf.db import Pool
from sf.factory_settings import (
    FactorySettings,
    LiveSettings,
    RepoSettings,
    Route,
    SettingsStore,
    Snapshot,
    check,
    describe,
    from_environment,
    pins_from,
)
from sf.jobs.queue import JobQueue
from sf.jobs.worker import run_workers
from sf.live import Changes
from sf.models.config import AgentRole, Backend
from sf.sandbox import LocalSandbox
from sf.settings import Settings
from sf.web import create_app
from tests.test_feature_actions import as_user
from tests.test_repos import A, B

CLAUDE, CODEX = Backend.CLAUDE, Backend.CODEX


def r(backend: Backend, model: str | None = None, budget: float | None = None) -> Route:
    return Route(backend=backend, model=model, budget_usd=budget)


# ---- the settings -----------------------------------------------------------------------


def test_a_role_runs_on_the_repos_routes_then_the_factorys_then_the_fallback() -> None:
    factory = FactorySettings(
        roles={AgentRole.CODER: [r(CLAUDE, "opus", 3)], AgentRole.CODE_REVIEWER: []},
        fallback=[r(CLAUDE, "sonnet"), r(CODEX)],
    )
    snap = Snapshot(factory, {A: RepoSettings(roles={AgentRole.CODER: [r(CODEX, "gpt-x")]})})
    assert AgentRole.CODE_REVIEWER not in factory.roles  # an empty list is no override
    assert snap.routes(AgentRole.CODER) == [r(CLAUDE, "opus", 3), r(CLAUDE, "sonnet"), r(CODEX)]
    assert snap.routes(AgentRole.CODER, A) == [r(CODEX, "gpt-x"), r(CLAUDE, "sonnet"), r(CODEX)]
    assert snap.own(AgentRole.CODER, B) == ([r(CLAUDE, "opus", 3)], "factory")
    assert snap.own(AgentRole.VERIFIER, A) == ([], "fallback")
    assert snap.routes(AgentRole.VERIFIER) == [r(CLAUDE, "sonnet"), r(CODEX)]
    assert r(CLAUDE, "opus", 3).label() == "claude · opus · $3.00"
    assert r(CODEX).label() == "codex · default"


@pytest.mark.parametrize(
    ("data", "message"),
    [
        ({"fallback": []}, "at least 1"),
        ({"roles": {"coder": [{"backend": "claude", "budget_usd": 0}]}}, "greater than 0"),
        ({"roles": {"coder": [{"backend": "claude", "model": "opus --yolo"}]}}, "a model name"),
        ({"roles": {"coder": [{"backend": "gemini"}]}}, "'claude', 'codex' or 'agy'"),
        ({"roles": {"coder": [{"backend": "claude"}] * 4}}, "at most 3"),
        ({"workers": 0}, "greater than or equal to 1"),
        ({"digest_hour": 24}, "less than or equal to 23"),
        ({"typo": 1}, "Extra inputs"),
    ],
)
def test_settings_reject(data: dict[str, object], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        FactorySettings.model_validate(data)


def test_checks_warn_about_backends_that_cant_run_and_a_reviewer_on_the_coders_backend() -> None:
    factory = FactorySettings(roles={AgentRole.CODER: [r(CODEX)]}, fallback=[r(CLAUDE)])
    issues = check(factory, {A: RepoSettings(roles={AgentRole.VERIFIER: [r(Backend.AGY)]})},
                   {CLAUDE: None, CODEX: "no Codex credentials"})  # fmt: skip
    text = [(i.level, i.message) for i in issues]
    assert ("warning", "agy isn't offered by this factory (used by "
            f"{A}: verifier): those runs go to the next route") in text  # fmt: skip
    assert any(m.startswith("codex: no Codex credentials. Until then") for _, m in text)
    assert not any("reviews" in m for _, m in text)  # coder on codex, reviewer on claude

    same = FactorySettings(fallback=[r(CLAUDE)])
    assert [i.message for i in check(same)] == [
        "code_reviewer reviews coder's work on the same backend (claude): "
        "a second backend catches more"
    ]
    nothing = check(FactorySettings(fallback=[r(CODEX)]), status={CLAUDE: None})
    assert nothing[0].level == "error" and "the fallback has no backend" in nothing[0].message


def test_what_a_version_changed() -> None:
    before = FactorySettings()
    after = FactorySettings(roles={AgentRole.CODER: [r(CLAUDE, "opus", 4)]}, workers=3)
    assert describe(None, before) == ["the defaults"]
    assert describe(None, after) == describe(before, after)
    assert describe(before, after) == [
        "coder: fallback ⇒ claude · opus · $4.00",
        "workers: 2 ⇒ 3",
    ]
    assert describe(after, after) == ["no change"]


def test_the_first_version_comes_from_the_old_environment_variables() -> None:
    settings = Settings.model_validate({
        "github_app_id": 1, "agents": "code_reviewer=codex", "agent_fallback": "claude,codex",
        "claude_model": "opus", "codex_model": "gpt-x", "coder_budget_usd": 4,
        "max_parallel_tasks": 2,
    })  # fmt: skip
    first = from_environment(settings)
    assert first.roles == {
        AgentRole.CODE_REVIEWER: [r(CODEX, "gpt-x")],
        AgentRole.CODER: [r(CLAUDE, "opus", 4), r(CODEX, "gpt-x", 4)],
    }
    assert first.fallback == [r(CLAUDE, "opus"), r(CODEX, "gpt-x")]
    assert (first.max_parallel_tasks, first.workers) == (2, 2)
    assert from_environment(Settings(github_app_id=1)) == FactorySettings()
    assert pins_from(settings) == {"max_parallel_tasks": 2}
    assert pins_from(settings, workers=5) == {"max_parallel_tasks": 2, "workers": 5}


# ---- the router -------------------------------------------------------------------------


class Stub:
    def __init__(self, name: Backend, error: AgentError | None = None) -> None:
        self.name = name
        self.error = error
        self.seen: list[tuple[str | None, float]] = []

    def default_model(self, role: AgentRole) -> str | None:
        return "sonnet" if self.name is CLAUDE else None

    async def run(self, request: AgentRequest) -> AgentResult:
        self.seen.append((request.model, request.budget_usd))
        if self.error:
            raise self.error
        return AgentResult(backend=self.name, output="ok", changed_files=[],
                           usage=Usage(cost_usd=0.1))  # fmt: skip


async def test_runs_use_the_routes_in_force_with_their_model_and_budget(
    pool: Pool, tmp_path: Path
) -> None:
    live = LiveSettings.fixed(FactorySettings(
        roles={AgentRole.CODER: [r(CODEX, "gpt-x", 4), r(CLAUDE, "opus")]},
        fallback=[r(CLAUDE)],
    ))  # fmt: skip
    claude, codex = Stub(CLAUDE), Stub(CODEX, AgentUnavailable("over quota"))
    router = RoutingBackend({CLAUDE: claude, CODEX: codex}, sandbox=LocalSandbox(),  # type: ignore[dict-item]
                            plan=live.routes, ledger=Ledger(pool))  # fmt: skip
    request = AgentRequest(role=AgentRole.CODER, prompt="p", workdir=tmp_path, repo=A,
                           tools=ToolPolicy.EDIT_AND_SHELL, budget_usd=3)  # fmt: skip
    assert (await router.run(request)).backend == CLAUDE
    assert codex.seen == [("gpt-x", 4)]  # the route's budget
    assert claude.seen == [("opus", 3)]  # no budget of its own: the role's
    await router.run(request.model_copy(update={"role": AgentRole.VERIFIER}))
    assert claude.seen[-1] == (None, 3)  # the fallback: the backend's default model

    live._snapshot = Snapshot(FactorySettings(fallback=[r(CLAUDE, "haiku")]))  # a new version
    await router.run(request)
    assert claude.seen[-1] == ("haiku", 3)
    report = await spending_report(pool, repo=A)
    models = dict(report.by_role_model)
    assert sorted(b.name for b in models["coder"]) == ["claude · haiku", "claude · opus"]
    assert [b.name for b in models["verifier"]] == ["claude · sonnet"]  # recorded by default


# ---- the store and the live copy --------------------------------------------------------


async def test_versions_are_kept_and_the_server_applies_the_newest_at_once(pool: Pool) -> None:
    store = SettingsStore(pool)
    assert await store.snapshot() == Snapshot()
    live = LiveSettings(store, pins={"workers": 7})
    await live.start(Settings(github_app_id=1))
    assert live.current.version is not None and live.current.factory.workers == 7  # pinned
    assert await store.seed(FactorySettings(), note="again") is None  # seeds once

    changes, stop = Changes(), asyncio.Event()
    seen: list[tuple[int | None, int | None]] = []

    async def on_change(before: Snapshot, now: Snapshot) -> None:
        seen.append((before.version, now.version))

    follower = asyncio.create_task(live.follow(changes, stop, on_change=on_change))
    await asyncio.sleep(0)
    coder = FactorySettings(roles={AgentRole.CODER: [r(CLAUDE, "opus")]})
    version = await store.save("", coder, author="alexander", note="try opus")
    await store.save(A, RepoSettings(roles={AgentRole.CODER: [r(CODEX)]}), author="alexander")
    changes.publish("settings_versions")
    for _ in range(50):
        if seen:
            break
        await asyncio.sleep(0.02)
    stop.set()
    changes.close()
    await follower
    assert live.routes(AgentRole.CODER) == [r(CLAUDE, "opus"), r(CLAUDE, "sonnet")]
    assert live.routes(AgentRole.CODER, A)[0] == r(CODEX)
    assert live.current.factory.workers == 7 and seen and seen[0][1] == version + 1

    history = await store.history()
    assert [(v.scope, v.author) for v in history] == [(A, "alexander"), ("", "alexander"),
                                                       ("", "sf")]  # fmt: skip
    assert history[1].changes == ["coder: fallback ⇒ claude · opus"]
    assert history[1].note == "try opus" and history[2].changes == ["the defaults"]


async def test_the_number_of_workers_follows_the_settings(pool: Pool) -> None:
    size, stop = [2], asyncio.Event()
    pool_task = asyncio.create_task(
        run_workers(JobQueue(pool), {}, lambda: size[0], stop, check_s=0.02, idle_sleep_s=0.02)
    )

    def running() -> int:
        return sum(1 for t in asyncio.all_tasks() if t.get_name().startswith("w") and not t.done())

    async def settle(n: int) -> None:
        for _ in range(100):
            if running() == n:
                return
            await asyncio.sleep(0.02)
        raise AssertionError(f"{running()} workers, expected {n}")

    try:
        await settle(2)
        size[0] = 1  # the extra worker finishes and leaves
        await settle(1)
        size[0] = 3
        await settle(3)
    finally:
        stop.set()
        await pool_task
    assert running() == 0


# ---- the page ---------------------------------------------------------------------------


@contextlib.asynccontextmanager
async def settings_ui(pool: Pool, live: LiveSettings) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(pool, repos=[A, B], live=live)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://testserver") as client:  # fmt: skip
        yield client


def form(csrf: str, **fields: str) -> dict[str, str]:
    return {"csrf_token": csrf, "fallback.0.backend": "claude", "fallback.0.model": "sonnet",
            "max_parallel_tasks": "1", "workers": "2", "digest_hour": "8", **fields}  # fmt: skip


async def test_admins_choose_models_per_role_on_the_settings_page(pool: Pool) -> None:
    store = SettingsStore(pool)
    live = LiveSettings(store, pins={"digest_hour": 9},
                        status=lambda: {CLAUDE: None, CODEX: None})  # fmt: skip
    async with settings_ui(pool, live) as client:
        csrf = await as_user(pool, client, "viewer")
        assert (await client.get("/settings")).status_code == 403
        assert "Settings</a>" not in (await client.get("/")).text
    async with settings_ui(pool, live) as client:
        csrf = await as_user(pool, client, "alexander", admin=True)
        page = (await client.get("/settings")).text
        assert 'href="/settings" aria-current="page"' in page
        assert 'name="r.coder.0.backend"' in page and 'name="fallback.0.backend"' in page
        assert "set by the server (SF_DIGEST_HOUR)" in page and 'name="digest_hour"' not in page
        assert "the fallback: claude · sonnet" in page  # what a role with no routes runs
        assert '<option value="opus">' in page

        bad = await client.post("/settings", data=form(csrf, **{
            "r.coder.0.backend": "claude", "r.coder.0.budget": "-1"}))  # fmt: skip
        assert bad.status_code == 400 and "coder, route 1, budget" in bad.text
        assert 'value="-1"' in bad.text  # what was typed stays in the form

        saved = await client.post("/settings", data=form(csrf, note="try opus", **{
            "r.coder.0.backend": "claude", "r.coder.0.model": "opus", "r.coder.0.budget": "$4",
            "r.code_reviewer.0.backend": "codex", "workers": "3"}))  # fmt: skip
        assert saved.status_code == 303 and "saved=" in saved.headers["location"]
        now = await store.snapshot()
        assert now.factory.roles[AgentRole.CODER] == [r(CLAUDE, "opus", 4)]
        assert now.factory.workers == 3 and now.factory.digest_hour == 8  # the pin isn't saved
        page = (await client.get(saved.headers["location"])).text
        assert "It's in force now" in page and "coder: fallback ⇒ claude · opus · $4.00" in page
        assert "try opus" in page and "same backend" not in page

        again = await client.post("/settings", data=form(csrf, **{
            "r.coder.0.backend": "claude", "r.coder.0.model": "opus", "r.coder.0.budget": "4",
            "r.code_reviewer.0.backend": "codex", "workers": "3"}))  # fmt: skip
        assert again.headers["location"] == "/settings?unchanged=1"

        repo = await client.post("/settings", data={
            "csrf_token": csrf, "scope": A, "r.coder.0.backend": "codex"})  # fmt: skip
        assert repo.headers["location"] == f"/settings?scope={quote(A, safe='')}&saved=2"
        assert (await store.snapshot()).routes(AgentRole.CODER, A)[0] == r(CODEX)
        scoped = (await client.get(f"/settings?scope={A}")).text
        assert f"Overrides for {A}" in scoped and "now: codex · default → claude" in scoped
        assert "as the factory: codex · default → claude · sonnet" in scoped  # the reviewer
        assert (await client.get("/settings?scope=x/y")).status_code == 404
        no_csrf = await client.post("/settings", data={"r.coder.0.backend": "codex"})
        assert no_csrf.status_code == 403
