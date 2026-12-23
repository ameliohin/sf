"""`sf serve`: poller → event log → router → job queue → workers, in one process."""

from __future__ import annotations

import asyncio
import logging
import socket
import time
from collections.abc import Callable
from datetime import timedelta

import psycopg
from psycopg_pool import PoolTimeout

from sf.accounts import SessionStore, TeamStore, UserStore
from sf.agents.base import AgentBackend, AgentUnavailable
from sf.agents.claude import ClaudeBackend, claude_auth_env
from sf.agents.codex import CodexBackend, codex_auth
from sf.agents.ledger import Ledger
from sf.agents.router import RoutingBackend, parse_routes
from sf.backup import BackupLog, Backups, PgTools
from sf.checks.validate import Validator
from sf.db import Pool, migrate
from sf.db.stores import PgEventLog, PgPollStateStore
from sf.events.models import Event
from sf.events.poller import RepoPoller, run_poller
from sf.gate.keeper import Gatekeeper
from sf.gate.store import (
    AccountDirectory,
    ApprovalStore,
    MergeLog,
    SnapshotStore,
    ThreadStore,
)
from sf.gate.watch import ForeignCommitStore, MainWatch, StatusStore
from sf.github.client import GitHubClient
from sf.github.repo import Repo
from sf.jobs.queue import JobQueue
from sf.jobs.worker import Worker, worker_name
from sf.live import Changes, listen
from sf.models.config import AgentRole, Backend
from sf.orchestrator.delivery import DeliveryFlow, TaskRunStore
from sf.orchestrator.feature import FeatureStore
from sf.orchestrator.handlers import make_handlers
from sf.orchestrator.inbox import Inbox
from sf.orchestrator.notes import NoteStore
from sf.orchestrator.notify import NotificationStore, Notifier
from sf.orchestrator.planning import PlanningFlow
from sf.orchestrator.pulls import PullFlow, PullStore
from sf.orchestrator.reconciler import run_reconciler
from sf.orchestrator.router import route
from sf.orchestrator.tasks import TaskStore
from sf.pipelines.delivery.coder import Coder
from sf.pipelines.delivery.deploys import DeployTracker
from sf.pipelines.delivery.reviewer import Reviewer
from sf.pipelines.delivery.verifier import VerificationStore, Verifier
from sf.pipelines.planning.decomposer import Decomposer, PlanDraftStore
from sf.pipelines.planning.spec_writer import SpecDraftStore, SpecWriter
from sf.repos import Repos, supervise
from sf.sandbox import DockerSandbox, LocalSandbox, Sandbox
from sf.settings import Settings
from sf.web import bind, create_app, run_web
from sf.workspace import Mirrors

log = logging.getLogger(__name__)

STATUS_EVERY_S = 300


def build_agent(settings: Settings, *, ledger: Ledger | None = None) -> RoutingBackend:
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
    agent = RoutingBackend(
        backends, sandbox=sandbox, routes=routes, fallback=fallback, ledger=ledger
    )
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
    repos: Repos,
    *,
    branch: str = "main",
    workers: int = 2,
    stop: asyncio.Event,
) -> None:
    """The factory for every repo in `repos` (§8.6): one poller per repo, one worker
    pool, one reconciler and one UI for all of them."""
    for name in await migrate(pool):
        log.info("applied migration %s", name)
    # Bound before anything else starts, so a port in use fails `sf serve` right away.
    web_sock = bind(settings.web_host, settings.web_port) if settings.web_enabled else None
    event_log = PgEventLog(pool)
    states = PgPollStateStore(pool)
    queue = JobQueue(pool)
    await repos.refresh()  # a GitHub error here fails `sf serve` at once
    if not repos():
        log.warning("the App's installation covers no repo yet: waiting for one")

    async def on_polled(events: list[Event]) -> None:
        await dispatch(events, queue)

    async def on_events(events: list[Event]) -> None:
        for event in events:
            log.info("event %s", event.summary())

    ledger = Ledger(pool)
    agent = build_agent(settings, ledger=ledger)

    async def token() -> str:
        return await gh.token()

    mirrors = Mirrors(settings.state_dir, token=token)
    cycles = 0
    last_status = time.monotonic()

    async def status() -> None:
        nonlocal cycles, last_status
        cycles += 1
        if time.monotonic() - last_status >= STATUS_EVERY_S:
            last_status = time.monotonic()
            rate = gh.rate_limit
            log.info(
                "status: %d repo(s), %d cycles, %d counted calls, %d not modified, "
                "rate limit %s, jobs %s",
                len(repos()),
                cycles,
                gh.stats.counted,
                gh.stats.not_modified,
                f"{rate.remaining}/{rate.limit}" if rate else "?",
                await queue.counts() or "{}",
            )

    async def poll_repo(repo: str) -> None:
        state = await states.load(repo, branch)
        poller = RepoPoller(gh, state)
        if state.baseline_at is None:
            log.info("%s: first run, recording a baseline", repo)

        # State is saved after events are stored and routed, so a crash in between
        # re-polls the same changes and the idempotent log and queue drop the repeats.
        async def after_cycle() -> None:
            await states.save(poller.state)
            await status()

        await run_poller(
            poller,
            event_log,
            active_interval_s=settings.poll_active_interval_s,
            idle_interval_s=settings.poll_idle_interval_s,
            on_polled=on_polled,
            on_events=on_events,
            after_cycle=after_cycle,
            stop=stop,
            transient=(psycopg.OperationalError, PoolTimeout),
        )

    writer = SpecWriter(agent, mirrors, SpecDraftStore(pool))
    decomposer = Decomposer(agent, mirrors, PlanDraftStore(pool))
    features = FeatureStore(pool)
    notes = NoteStore(pool)
    threads = ThreadStore(pool)
    merges = MergeLog(pool)
    watch = MainWatch(lambda r: Repo(gh, r), merges, ForeignCommitStore(pool),
                      statuses=StatusStore(pool))  # fmt: skip

    def directory() -> AccountDirectory:
        return AccountDirectory(UserStore(pool), TeamStore(pool))

    gatekeeper = Gatekeeper(
        lambda r: Repo(gh, r), ApprovalStore(pool), merges, directory=directory,
        guard=watch.guard,
    )  # fmt: skip
    snapshots = SnapshotStore(pool)
    planning = PlanningFlow(
        features,
        queue,
        notes,
        ui_url=settings.web_public_url,
        writer=writer,
        drafts=writer.drafts,
        repos=lambda r: Repo(gh, r),
        gatekeeper=gatekeeper,
        threads=threads,
        decomposer=decomposer,
        plan_drafts=decomposer.drafts,
        tasks=TaskStore(pool),
        ledger=ledger,
        # The verifier runs tests, so like the coder only in the docker sandbox.
        verifier=Verifier(
            agent,
            mirrors,
            agent.sandbox,
            VerificationStore(pool),
            budget_usd=settings.verifier_budget_usd,
        )
        if agent.sandbox.isolated
        else None,
    )
    validator = Validator(lambda r: Repo(gh, r), mirrors)
    delivery: DeliveryFlow | None = None
    if agent.sandbox.isolated:  # the coder needs a shell, so only in the docker sandbox
        delivery = DeliveryFlow(
            features, TaskStore(pool), TaskRunStore(pool), queue,
            notes, lambda r: Repo(gh, r), planning=planning, gatekeeper=gatekeeper,
            threads=threads, snapshots=snapshots,
            coder=Coder(agent, mirrors, agent.sandbox, budget_usd=settings.coder_budget_usd),
            reviewer=Reviewer(agent, mirrors, budget_usd=settings.reviewer_budget_usd),
            deploys=DeployTracker(mirrors),
            max_parallel=settings.max_parallel_tasks,
        )  # fmt: skip
    else:
        log.warning("delivery is off: the coder needs the docker sandbox (SF_SANDBOX=docker)")
    pulls = PullFlow(PullStore(pool), lambda r: Repo(gh, r), gatekeeper, snapshots,
                     directory, ui_url=settings.web_public_url)  # fmt: skip
    users = UserStore(pool)
    inbox = Inbox(features, TaskStore(pool), notes, users, pulls=PullStore(pool),
                  foreign=ForeignCommitStore(pool), statuses=StatusStore(pool),
                  backups=BackupLog(pool))  # fmt: skip
    notifier = Notifier(inbox, users, NotificationStore(pool))
    backups = Backups(PgTools(settings.pg_tools, settings.pg_image), settings.database_url,
                      settings.backup_dir, settings.backup_keep, BackupLog(pool))  # fmt: skip
    handlers = make_handlers(
        planning=planning, validator=validator, delivery=delivery, pulls=pulls, watch=watch,
        notifier=notifier, backups=backups,
    )  # fmt: skip
    changes = Changes()
    tasks = [
        asyncio.create_task(supervise(repos, poll_repo, stop), name="repos"),
        asyncio.create_task(
            run_reconciler(
                features,
                queue,
                repos,
                stop=stop,
                digest_hour=settings.digest_hour,
                backup_hour=settings.backup_hour if settings.backup_hour >= 0 else None,
            ),
            name="reconciler",
        ),
        asyncio.create_task(listen(settings.database_url, changes, stop), name="live"),
        asyncio.create_task(notify_on_changes(changes, queue, stop), name="notify"),
        *(
            asyncio.create_task(
                Worker(queue, handlers, name=worker_name(i)).run(stop), name=f"w{i}"
            )
            for i in range(workers)
        ),
    ]
    if web_sock is not None:
        tasks.append(
            asyncio.create_task(
                web(settings, pool, web_sock, stop, repos=repos, changes=changes), name="web"
            )
        )
    log.info(
        "serving %s with %d workers, agent %s in %s sandbox",
        ", ".join(repos()) or "(no repo yet)",
        workers,
        settings.claude_model,
        settings.sandbox,
    )
    await asyncio.gather(*tasks)


async def web(
    settings: Settings,
    pool: Pool,
    sock: socket.socket,
    stop: asyncio.Event,
    *,
    repos: Callable[[], list[str]],
    changes: Changes | None = None,
) -> None:
    """The factory UI (§8.7) on an already bound socket, until `stop` is set. New features
    are created in one of `repos()`. Alone (`sf web`), it listens for live updates itself."""
    ttl = timedelta(days=settings.session_days)
    helper = None
    if changes is None:
        changes = Changes()
        helper = asyncio.create_task(listen(settings.database_url, changes, stop), name="web-live")
    app = create_app(pool, repos=repos, secure_cookies=settings.web_secure_cookies,
                     session_ttl=ttl, changes=changes,
                     public_url=settings.web_public_url)  # fmt: skip
    try:
        await run_web(app, sock, stop=stop, sessions=SessionStore(pool, ttl=ttl), changes=changes)
    finally:
        if helper is not None:
            helper.cancel()


NOTIFY_EVERY_S = 10


async def notify_on_changes(changes: Changes, queue: JobQueue, stop: asyncio.Event) -> None:
    """A change to what inboxes show queues `notify.scan`, at most one per 10 s window
    (the queue's key drops the rest)."""
    async with changes.subscribe() as updates:
        while not stop.is_set():
            table = await updates.get()
            if table == "":
                return
            if table in ("notifications", "jobs"):
                continue
            window = int(time.time() // NOTIFY_EVERY_S)
            try:
                await queue.enqueue("notify.scan", {}, key=f"notify.scan:live:{window}")
            except Exception:
                log.exception("couldn't queue notify.scan")
