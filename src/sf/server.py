"""`sf serve`: poller → event log → router → job queue → workers, in one process."""

from __future__ import annotations

import asyncio
import logging
import socket
import time
from datetime import timedelta

import psycopg
from psycopg_pool import PoolTimeout

from sf.accounts import SessionStore
from sf.agents.base import AgentBackend, AgentUnavailable
from sf.agents.claude import ClaudeBackend, claude_auth_env
from sf.agents.codex import CodexBackend, codex_auth
from sf.agents.router import RoutingBackend, parse_routes
from sf.checks.approvals import ApprovalsCheck
from sf.checks.validate import Validator
from sf.db import Pool, migrate
from sf.db.stores import PgEventLog, PgPollStateStore
from sf.events.models import Event
from sf.events.poller import RepoPoller, run_poller
from sf.github.client import GitHubClient
from sf.github.issues import Issues
from sf.github.repo import Repo
from sf.jobs.queue import JobQueue
from sf.jobs.worker import Worker, worker_name
from sf.models.config import AgentRole, Backend
from sf.orchestrator.delivery import DeliveryFlow, TaskRunStore
from sf.orchestrator.feature import FeatureStore
from sf.orchestrator.handlers import make_handlers
from sf.orchestrator.planning import PlanningFlow
from sf.orchestrator.reconciler import run_reconciler
from sf.orchestrator.router import route
from sf.orchestrator.tasks import TaskStore
from sf.pipelines.delivery.coder import Coder
from sf.pipelines.delivery.deploys import DeployTracker
from sf.pipelines.delivery.reviewer import Reviewer
from sf.pipelines.planning.decomposer import Decomposer, PlanDraftStore
from sf.pipelines.planning.spec_writer import SpecDraftStore, SpecWriter
from sf.sandbox import DockerSandbox, LocalSandbox, Sandbox
from sf.settings import Settings
from sf.web import bind, create_app, run_web
from sf.workspace import RepoMirror

log = logging.getLogger(__name__)

STATUS_EVERY_S = 300


def build_agent(settings: Settings) -> RoutingBackend:
    """The agent backends in the configured sandbox, routed per role. Fails early without
    Claude credentials; Codex without credentials is left out (its roles fall back)."""
    sandbox: Sandbox
    if settings.sandbox == "docker":
        sandbox = DockerSandbox(image=settings.agent_image)
        claude_auth_env(settings.claude_token_path)  # raises AgentError with instructions
    else:
        log.warning("sandbox=local: agents run on this machine without isolation (dev only)")
        sandbox = LocalSandbox()
    routes = parse_routes(settings.agents)
    fallback = [Backend(b.strip()) for b in settings.agent_fallback.split(",") if b.strip()]
    backends: dict[Backend, AgentBackend] = {
        Backend.CLAUDE: ClaudeBackend(
            sandbox,
            runs_dir=settings.state_dir / "runs",
            model=settings.claude_model,
            models={AgentRole.CODE_REVIEWER: settings.reviewer_model}
            if settings.reviewer_model
            else None,
            auth_env=lambda: claude_auth_env(settings.claude_token_path),
        )
    }
    wanted = {b for bs in routes.values() for b in bs} | set(fallback)
    if Backend.CODEX in wanted and not sandbox.isolated:
        log.warning("Codex is off: it needs the Docker sandbox; its roles fall back")
    elif Backend.CODEX in wanted:
        try:
            codex_auth(settings.codex_home)
        except AgentUnavailable as exc:  # checked again on every run: a later login works
            log.warning("%s; until then Codex's roles fall back", exc)
        backends[Backend.CODEX] = CodexBackend(
            sandbox,
            runs_dir=settings.state_dir / "runs",
            model=settings.codex_model,
            auth=lambda: codex_auth(settings.codex_home),
        )
    agent = RoutingBackend(backends, sandbox=sandbox, routes=routes, fallback=fallback)
    for role in AgentRole:
        if (order := agent.order(role)) and order[0] != Backend.CLAUDE:
            log.info("%s runs on %s", role, " → ".join(order))
    return agent


async def dispatch(events: list[Event], queue: JobQueue) -> int:
    """Turn new events into jobs; returns how many jobs were created."""
    created = 0
    for event in events:
        for spec in route(event):
            job_id = await queue.enqueue(
                spec.kind, spec.payload, key=spec.key, max_attempts=spec.max_attempts
            )
            if job_id is not None:
                created += 1
                log.info("event %s → job %s %s", event.id, job_id, spec.kind)
    return created


async def serve(
    settings: Settings,
    pool: Pool,
    gh: GitHubClient,
    repo: str,
    *,
    branch: str = "main",
    workers: int = 2,
    stop: asyncio.Event,
) -> None:
    for name in await migrate(pool):
        log.info("applied migration %s", name)
    # Bound before anything else starts, so a port in use fails `sf serve` right away.
    web_sock = bind(settings.web_host, settings.web_port) if settings.web_enabled else None
    event_log = PgEventLog(pool)
    states = PgPollStateStore(pool)
    queue = JobQueue(pool)
    state = await states.load(repo, branch)
    poller = RepoPoller(gh, state)
    if state.baseline_at is None:
        log.info("%s: first run, recording a baseline", repo)

    async def on_polled(events: list[Event]) -> None:
        await dispatch(events, queue)

    async def on_events(events: list[Event]) -> None:
        for event in events:
            log.info("event %s", event.summary())

    agent = build_agent(settings)

    async def token() -> str:
        return await gh.token()

    mirrors = {repo: RepoMirror(settings.state_dir, repo, token=token)}
    cycles = 0
    last_status = time.monotonic()

    # State is saved after events are stored and routed, so a crash in between
    # re-polls the same changes and the idempotent log and queue drop the repeats.
    async def after_cycle() -> None:
        nonlocal cycles, last_status
        await states.save(poller.state)
        cycles += 1
        if time.monotonic() - last_status >= STATUS_EVERY_S:
            last_status = time.monotonic()
            rate = gh.rate_limit
            log.info(
                "status: %d cycles, %d counted calls, %d not modified, rate limit %s, jobs %s",
                cycles,
                gh.stats.counted,
                gh.stats.not_modified,
                f"{rate.remaining}/{rate.limit}" if rate else "?",
                await queue.counts() or "{}",
            )

    writer = SpecWriter(agent, mirrors, SpecDraftStore(pool))
    decomposer = Decomposer(agent, mirrors, PlanDraftStore(pool))
    features = FeatureStore(pool)
    planning = PlanningFlow(
        features,
        queue,
        lambda r: Issues(gh, r),
        writer=writer,
        drafts=writer.drafts,
        repos=lambda r: Repo(gh, r),
        approvals=ApprovalsCheck(lambda r: Repo(gh, r), mirrors),
        decomposer=decomposer,
        plan_drafts=decomposer.drafts,
        tasks=TaskStore(pool),
    )
    validator = Validator(lambda r: Repo(gh, r), mirrors)
    delivery: DeliveryFlow | None = None
    if agent.sandbox.isolated:  # the coder needs a shell, so only in the docker sandbox
        delivery = DeliveryFlow(
            features, TaskStore(pool), TaskRunStore(pool), queue,
            lambda r: Issues(gh, r), lambda r: Repo(gh, r), planning=planning,
            coder=Coder(agent, mirrors, agent.sandbox, budget_usd=settings.coder_budget_usd),
            reviewer=Reviewer(agent, mirrors, budget_usd=settings.reviewer_budget_usd),
            deploys=DeployTracker(mirrors),
            max_parallel=settings.max_parallel_tasks,
        )  # fmt: skip
    else:
        log.warning("delivery is off: the coder needs the docker sandbox (SF_SANDBOX=docker)")
    handlers = make_handlers(
        gh, mirrors=mirrors, agent=agent, planning=planning, validator=validator,
        delivery=delivery,
    )  # fmt: skip
    tasks = [
        asyncio.create_task(
            run_poller(
                poller,
                event_log,
                active_interval_s=settings.poll_active_interval_s,
                idle_interval_s=settings.poll_idle_interval_s,
                on_polled=on_polled,
                on_events=on_events,
                after_cycle=after_cycle,
                stop=stop,
                transient=(psycopg.OperationalError, PoolTimeout),
            ),
            name="poller",
        ),
        asyncio.create_task(run_reconciler(features, queue, repo, stop=stop), name="reconciler"),
        *(
            asyncio.create_task(
                Worker(queue, handlers, name=worker_name(i)).run(stop), name=f"w{i}"
            )
            for i in range(workers)
        ),
    ]
    if web_sock is not None:
        tasks.append(asyncio.create_task(web(settings, pool, web_sock, stop), name="web"))
    log.info(
        "serving %s with %d workers, agent %s in %s sandbox",
        repo,
        workers,
        settings.claude_model,
        settings.sandbox,
    )
    await asyncio.gather(*tasks)


async def web(settings: Settings, pool: Pool, sock: socket.socket, stop: asyncio.Event) -> None:
    """The factory UI (§8.7) on an already bound socket, until `stop` is set."""
    ttl = timedelta(days=settings.session_days)
    app = create_app(pool, secure_cookies=settings.web_secure_cookies, session_ttl=ttl)
    await run_web(app, sock, stop=stop, sessions=SessionStore(pool, ttl=ttl))
