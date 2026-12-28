"""`sf serve`: poller → event log → router → job queue → workers, in one process."""

from __future__ import annotations

import asyncio
import logging
import socket
import time
from collections.abc import Awaitable, Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

import psycopg
from psycopg_pool import PoolTimeout

from sf.accounts import SessionStore, TeamStore, UserStore
from sf.agents.base import AgentBackend, AgentError
from sf.agents.claude import ClaudeBackend, claude_auth_env
from sf.agents.codex import CodexBackend, codex_auth
from sf.agents.ledger import Ledger
from sf.agents.router import RoutingBackend
from sf.agents.runs import CheckStore, RunStore, purge_transcripts
from sf.backup import BackupLog, Backups, PgTools
from sf.checks.validate import Validator
from sf.db import Pool, migrate
from sf.db.stores import PgEventLog, PgPollStateStore
from sf.events.models import Event
from sf.events.poller import RepoPoller, run_poller
from sf.factory_settings import (
    DEFAULT_BUDGETS,
    BackendStatus,
    LiveSettings,
    SettingsStore,
    Snapshot,
    pins_from,
)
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
from sf.jobs.queue import Job, JobQueue
from sf.jobs.worker import run_workers
from sf.live import Changes, listen
from sf.models.config import AgentRole, Backend
from sf.orchestrator.delivery import DeliveryFlow, TaskRunStore
from sf.orchestrator.feature import FeatureStore
from sf.orchestrator.handlers import make_handlers
from sf.orchestrator.inbox import Inbox
from sf.orchestrator.notes import NoteStore
from sf.orchestrator.notify import NotificationStore, Notifier, Times
from sf.orchestrator.planning import PlanningFlow
from sf.orchestrator.policy import PolicyFlow
from sf.orchestrator.pulls import PullFlow, PullStore
from sf.orchestrator.reconciler import run_reconciler
from sf.orchestrator.router import route
from sf.orchestrator.tasks import TaskStore
from sf.pipelines.delivery.coder import Coder
from sf.pipelines.delivery.deploys import DeployTracker
from sf.pipelines.delivery.reviewer import Reviewer
from sf.pipelines.delivery.verifier import VerificationStore, Verifier
from sf.pipelines.planning.critic import Critic, CritiqueStore
from sf.pipelines.planning.decomposer import Decomposer, PlanDraftStore
from sf.pipelines.planning.spec_writer import SpecDraftStore, SpecWriter
from sf.repos import DisabledRepos, Repos, supervise
from sf.roadmap import RoadmapFlow, RoadmapStore
from sf.sandbox import DockerSandbox, LocalSandbox, Sandbox
from sf.settings import Settings
from sf.telegram import Bot, Telegram, TelegramStore, read_token
from sf.web import bind, create_app, run_web
from sf.web.app import FileReader
from sf.workspace import Mirrors

log = logging.getLogger(__name__)

STATUS_EVERY_S = 300


def build_agent(
    settings: Settings,
    *,
    ledger: Ledger | None = None,
    live: LiveSettings | None = None,
    runs: RunStore | None = None,
) -> RoutingBackend:
    """The agent backends in the configured sandbox, routed per role by the factory
    settings in force (`live`, 5.6). Fails early without Claude credentials; Codex is
    offered whenever the sandbox can run it, and its credentials are checked on every run
    (a login made later works; until then its routes fall through)."""
    sandbox: Sandbox
    if settings.sandbox == "docker":
        sandbox = DockerSandbox(image=settings.agent_image)
        claude_auth_env(settings.claude_token_path)  # raises AgentError with instructions
    else:
        log.warning("sandbox=local: agents run on this machine without isolation (dev only)")
        sandbox = LocalSandbox()
    backends: dict[Backend, AgentBackend] = {
        Backend.CLAUDE: ClaudeBackend(
            sandbox,
            runs_dir=settings.state_dir / "runs",
            model=settings.claude_model,
            auth_env=lambda: claude_auth_env(settings.claude_token_path),
        )
    }
    if sandbox.isolated:  # Codex needs the Docker sandbox
        backends[Backend.CODEX] = CodexBackend(
            sandbox,
            runs_dir=settings.state_dir / "runs",
            model=settings.codex_model,
            auth=lambda: codex_auth(settings.codex_home),
        )
    live = live or LiveSettings.fixed()
    return RoutingBackend(backends, sandbox=sandbox, plan=live.routes, ledger=ledger,
                          runs=runs)  # fmt: skip


def live_settings(settings: Settings, pool: Pool, *, workers: int | None = None) -> LiveSettings:
    """The factory settings for this process: pinned by the environment, with the models
    the page offers (Codex's list from the factory's own login, else the user's)."""
    return LiveSettings(
        SettingsStore(pool),
        pins=pins_from(settings, workers=workers),
        claude_default=settings.claude_model,
        codex_homes=[settings.codex_home, Path("~/.codex")],
    )


def backend_status(settings: Settings, agent: RoutingBackend) -> BackendStatus:
    """Each backend this factory offers: None when it can run, else why not (no login)."""
    status: BackendStatus = {}
    for backend in agent.backends:
        try:
            if backend is Backend.CLAUDE and agent.sandbox.isolated:
                claude_auth_env(settings.claude_token_path)
            elif backend is Backend.CODEX:
                codex_auth(settings.codex_home)
            status[backend] = None
        except AgentError as exc:  # AgentUnavailable is one
            status[backend] = str(exc)
    return status


def log_routes(live: LiveSettings) -> None:
    for role in AgentRole:
        log.info("%s runs on %s", role, " → ".join(r.label() for r in live.routes(role)))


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
    workers: int | None = None,
    stop: asyncio.Event,
) -> None:
    """The factory for every repo in `repos` (§8.6): one poller per repo, one worker
    pool, one reconciler and one UI for all of them. `workers` pins the number of workers
    (`sf serve --workers`); otherwise the factory settings set it."""
    for name in await migrate(pool):
        log.info("applied migration %s", name)
    # Bound before anything else starts, so a port in use fails `sf serve` right away.
    web_sock = bind(settings.web_host, settings.web_port) if settings.web_enabled else None
    event_log = PgEventLog(pool)
    states = PgPollStateStore(pool)
    queue = JobQueue(pool)
    repos.disabled = DisabledRepos(pool).names
    await repos.refresh()  # a GitHub error here fails `sf serve` at once
    if not repos():
        log.warning("the App's installation covers no repo yet: waiting for one")

    async def on_polled(events: list[Event]) -> None:
        await dispatch(events, queue)

    async def on_events(events: list[Event]) -> None:
        for event in events:
            log.info("event %s", event.summary())

    ledger = Ledger(pool)
    live = live_settings(settings, pool, workers=workers)
    await live.start(settings)
    runs = RunStore(pool)
    if cleared := await runs.clear():
        log.info("cleared %d run(s) a stop left listed as running", cleared)
    checks = CheckStore(pool)
    if cleared := await checks.clear():
        log.info("cleared %d sandbox command(s) a stop left listed as running", cleared)
    agent = build_agent(settings, ledger=ledger, live=live, runs=runs)
    live.status = lambda: backend_status(settings, agent)
    log_routes(live)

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

    budget = DEFAULT_BUDGETS  # a route's own budget wins (the router applies it)
    writer = SpecWriter(agent, mirrors, SpecDraftStore(pool),
                        budget_usd=budget[AgentRole.SPEC_WRITER])  # fmt: skip
    decomposer = Decomposer(agent, mirrors, PlanDraftStore(pool),
                            budget_usd=budget[AgentRole.DECOMPOSER])  # fmt: skip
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
        critic=Critic(agent, mirrors, budget_usd=budget[AgentRole.SPEC_CRITIC]),
        critiques=CritiqueStore(pool),
        # The verifier runs tests, so like the coder only in the docker sandbox.
        verifier=Verifier(
            agent,
            mirrors,
            agent.sandbox,
            VerificationStore(pool),
            budget_usd=budget[AgentRole.VERIFIER],
            checks=checks,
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
            coder=Coder(agent, mirrors, agent.sandbox, budget_usd=budget[AgentRole.CODER],
                        checks=checks),
            reviewer=Reviewer(agent, mirrors, budget_usd=budget[AgentRole.CODE_REVIEWER]),
            deploys=DeployTracker(mirrors),
            max_parallel=lambda: live.current.factory.max_parallel_tasks,
        )  # fmt: skip
    else:
        log.warning("delivery is off: the coder needs the docker sandbox (SF_SANDBOX=docker)")
    pulls = PullFlow(PullStore(pool), lambda r: Repo(gh, r), gatekeeper, snapshots,
                     directory, ui_url=settings.web_public_url)  # fmt: skip
    users = UserStore(pool)
    inbox = Inbox(features, TaskStore(pool), notes, users, pulls=PullStore(pool),
                  foreign=ForeignCommitStore(pool), statuses=StatusStore(pool),
                  backups=BackupLog(pool))  # fmt: skip
    telegram = None
    if bot_token := read_token(settings.telegram_token_path):
        local = f"http://{settings.web_host}:{settings.web_port}"
        telegram = Telegram(Bot(bot_token), TelegramStore(pool),
                            base_url=settings.web_public_url, local_url=local)  # fmt: skip
        log.info("Telegram: on (token in %s)", settings.telegram_token_path)
    reminder_times = ReminderTimes(planning.policy)
    notifier = Notifier(inbox, users, NotificationStore(pool), times=reminder_times,
                        deliver=telegram.deliver if telegram else None)  # fmt: skip
    backups = Backups(PgTools(settings.pg_tools, settings.pg_image), settings.database_url,
                      settings.backup_dir, settings.backup_keep, BackupLog(pool))  # fmt: skip
    handlers = make_handlers(
        planning=planning, validator=validator, delivery=delivery, pulls=pulls, watch=watch,
        notifier=notifier, backups=backups,
    )  # fmt: skip
    digest = handlers["digest.daily"]
    runs_dir = settings.state_dir / "runs"

    async def daily(job: Job) -> dict[str, Any]:
        """The digest, then the transcripts past their keeping time (5.3)."""
        result = await digest(job)
        days = settings.transcript_days
        removed = await asyncio.to_thread(purge_transcripts, runs_dir, days=days)
        return {**(result or {}), "transcripts_deleted": removed}

    handlers["digest.daily"] = daily
    roadmap = RoadmapFlow(RoadmapStore(pool), features, queue, agent=agent, mirrors=mirrors,
                          budget_usd=budget[AgentRole.ROADMAP])  # fmt: skip
    handlers["roadmap.reply"] = roadmap.reply
    handlers["policy.propose"] = PolicyFlow(lambda r: Repo(gh, r), PullStore(pool), queue,
                                            ui_url=settings.web_public_url).propose  # fmt: skip
    if telegram is not None:
        bot = telegram

        async def telegram_test(job: Job) -> dict[str, Any]:
            return {"reached": await bot.test(job.payload["username"])}

        handlers["telegram.test"] = telegram_test

    async def read_file(repo: str, path: str, ref: str) -> str | None:
        """A file of a repo at a ref, for the policy editor (the UI never writes)."""
        found = await Repo(gh, repo).file(path, ref)
        return found[0] if found else None

    changes = Changes()
    switched = asyncio.Event()  # a repo turned off or on: re-read the served repos now

    async def rescheduled(before: Snapshot, now: Snapshot) -> None:
        """A higher coder limit starts waiting tasks now, not at the next event."""
        if now.factory.max_parallel_tasks > before.factory.max_parallel_tasks:
            for repo in repos():
                await queue.enqueue("task.schedule", {"repo": repo},
                                    key=f"task.schedule:{repo}:settings-{now.version}")  # fmt: skip

    tasks = [
        asyncio.create_task(supervise(repos, poll_repo, stop, wake=switched), name="repos"),
        asyncio.create_task(wake_on_switch(changes, switched, stop), name="switches"),
        asyncio.create_task(
            run_reconciler(
                features,
                queue,
                repos,
                stop=stop,
                digest_hour=lambda: live.current.factory.digest_hour,
                backup_hour=settings.backup_hour if settings.backup_hour >= 0 else None,
            ),
            name="reconciler",
        ),
        asyncio.create_task(listen(settings.database_url, changes, stop), name="live"),
        *([asyncio.create_task(telegram.run(stop), name="telegram")] if telegram else []),
        asyncio.create_task(notify_on_changes(changes, queue, stop), name="notify"),
        asyncio.create_task(live.follow(changes, stop, on_change=rescheduled), name="settings"),
        asyncio.create_task(
            run_workers(
                queue,
                handlers,
                lambda: live.current.factory.workers,
                stop,
                on_dead={"task.code": delivery.gave_up} if delivery else None,
            ),
            name="workers",
        ),
    ]
    if web_sock is not None:
        tasks.append(
            asyncio.create_task(
                web(
                    settings,
                    pool,
                    web_sock,
                    stop,
                    repos=repos,
                    changes=changes,
                    live=live,
                    read_file=read_file,
                ),
                name="web",
            )
        )
    log.info(
        "serving %s with %d workers in the %s sandbox (settings version %s)",
        ", ".join(repos()) or "(no repo yet)",
        live.current.factory.workers,
        settings.sandbox,
        live.current.version,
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
    live: LiveSettings | None = None,
    read_file: FileReader | None = None,
) -> None:
    """The factory UI (§8.7) on an already bound socket, until `stop` is set. New features
    are created in one of `repos()`. Alone (`sf web`), it listens for live updates itself."""
    ttl = timedelta(days=settings.session_days)
    helper = None
    if changes is None:
        changes = Changes()
        helper = asyncio.create_task(listen(settings.database_url, changes, stop), name="web-live")
    app = create_app(pool, repos=repos, secure_cookies=settings.web_secure_cookies,
                     installed=repos.installed if isinstance(repos, Repos) else None,
                     session_ttl=ttl, changes=changes,
                     public_url=settings.web_public_url,
                     live=live or live_settings(settings, pool),
                     runs_dir=settings.state_dir / "runs",
                     transcript_days=settings.transcript_days,
                     read_file=read_file)  # fmt: skip
    try:
        await run_web(app, sock, stop=stop, sessions=SessionStore(pool, ttl=ttl), changes=changes)
    finally:
        if helper is not None:
            helper.cancel()


NOTIFY_EVERY_S = 10
TIMES_FOR_S = 600


class ReminderTimes:
    """Each repo's `reminders` from its policy on main, re-read every 10 minutes."""

    def __init__(self, policy: Callable[[str], Awaitable[Any]]) -> None:
        self.policy = policy
        self._cache: dict[str, tuple[float, Times]] = {}

    async def __call__(self, repo: str) -> Times:
        cached = self._cache.get(repo)
        if cached and time.monotonic() - cached[0] < TIMES_FOR_S:
            return cached[1]
        r = (await self.policy(repo)).reminders
        times = Times(remind_after=r.remind_after, escalate_after=r.escalate_after)
        self._cache[repo] = (time.monotonic(), times)
        return times


async def wake_on_switch(changes: Changes, wake: asyncio.Event, stop: asyncio.Event) -> None:
    """An admin turned a repo off or on: the supervisor re-reads the repos at once."""
    async with changes.subscribe() as updates:
        while not stop.is_set():
            table = await updates.get()
            if table == "":
                return
            if table == "disabled_repos":
                wake.set()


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
