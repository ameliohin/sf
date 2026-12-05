"""`sf` command line."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import signal
import sys
from pathlib import Path

import psycopg
from psycopg_pool import PoolTimeout

from sf.agents.base import AgentError
from sf.db import migrate, open_pool
from sf.db.stores import PgEventLog
from sf.events.log import JsonlEventLog
from sf.events.models import Event
from sf.events.poller import PollState, RepoPoller, run_poller
from sf.github.auth import GitHubAppAuth
from sf.github.client import GitHubClient
from sf.github.errors import GitHubError
from sf.jobs.queue import JobQueue
from sf.server import serve
from sf.settings import Settings, load_settings


def _auth(settings: Settings) -> GitHubAppAuth | None:
    key_path = settings.github_private_key_path
    if not key_path.exists():
        print(f"✗ private key not found at {key_path}")
        return None
    return GitHubAppAuth.from_key_file(settings.github_app_id, key_path)


async def github_check() -> int:
    """Check the App credentials and show where the App is installed."""
    settings = load_settings()
    auth = _auth(settings)
    if auth is None:
        return 1
    try:
        app = await auth.get_app()
        print(f"✓ App: {app['name']} (id {app['id']}, owner {app['owner']['login']})")
        perms = ", ".join(f"{k}={v}" for k, v in sorted(app.get("permissions", {}).items()))
        print(f"  permissions: {perms}")
        print(f"  events: {', '.join(app.get('events', [])) or '(none: webhook off)'}")
        installations = await auth.list_installations()
        if not installations:
            print("✗ the App is not installed anywhere")
            return 1
        for inst in installations:
            repos = await auth.installation_repositories(inst["id"])
            names = ", ".join(r["full_name"] for r in repos) or "(none)"
            print(f"✓ installation {inst['id']} on {inst['account']['login']}: {names}")
    except GitHubError as exc:
        print(f"✗ {exc}")
        return 1
    finally:
        await auth.aclose()
    return 0


async def _resolve_repo(auth: GitHubAppAuth, installation_id: int, repo: str | None) -> str | None:
    if repo:
        return repo
    repos = await auth.installation_repositories(installation_id)
    if len(repos) != 1:
        print("✗ the installation has several repos: pass --repo owner/name")
        return None
    return repos[0]["full_name"]


async def poll(repo: str | None, branch: str, once: bool) -> int:
    """Poll one repo and print new events (ARCHITECTURE.md §8.5)."""
    settings = load_settings()
    if settings.github_installation_id is None:
        print("✗ SF_GITHUB_INSTALLATION_ID is not set (see `sf github check`)")
        return 1
    auth = _auth(settings)
    if auth is None:
        return 1
    try:
        repo = await _resolve_repo(auth, settings.github_installation_id, repo)
        if repo is None:
            return 1
        gh = GitHubClient(auth, settings.github_installation_id)
        slug = repo.replace("/", "__")
        state_path = settings.state_dir / "poll" / f"{slug}.json"
        state = PollState.load(state_path, repo, branch)
        poller = RepoPoller(gh, state)
        event_log = JsonlEventLog(settings.state_dir / "events" / f"{slug}.jsonl")
        if state.baseline_at is None:
            print(f"• {repo}: first run, recording a baseline (no events are emitted)")
        else:
            print(f"• {repo}: resuming from {state_path}")

        async def show(events: list[Event]) -> None:
            for event in events:
                print(event.summary(), flush=True)

        async def after_cycle() -> None:
            state.save(state_path)
            rate = gh.rate_limit
            remaining = f", rate limit {rate.remaining}/{rate.limit}" if rate else ""
            logging.getLogger("sf.poll").info(
                "cycle done: %d counted calls, %d not modified%s",
                gh.stats.counted,
                gh.stats.not_modified,
                remaining,
            )

        stop = _stop_on_signals()
        await run_poller(
            poller,
            event_log,
            active_interval_s=settings.poll_active_interval_s,
            idle_interval_s=settings.poll_idle_interval_s,
            on_events=show,
            after_cycle=after_cycle,
            stop=stop,
            once=once,
        )
    except GitHubError as exc:
        print(f"✗ {exc}")
        return 1
    finally:
        await auth.aclose()
    return 0


def _stop_on_signals() -> asyncio.Event:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    return stop


async def serve_cmd(repo: str | None, branch: str, workers: int | None) -> int:
    """Run the factory: poller, router and workers backed by Postgres."""
    settings = load_settings()
    if settings.github_installation_id is None:
        print("✗ SF_GITHUB_INSTALLATION_ID is not set (see `sf github check`)")
        return 1
    auth = _auth(settings)
    if auth is None:
        return 1
    try:
        repo = await _resolve_repo(auth, settings.github_installation_id, repo)
        if repo is None:
            return 1
        pool = await open_pool(settings.database_url)
        try:
            gh = GitHubClient(auth, settings.github_installation_id)
            await serve(
                settings,
                pool,
                gh,
                repo,
                branch=branch,
                workers=workers or settings.workers,
                stop=_stop_on_signals(),
            )
        finally:
            await pool.close()
    except (GitHubError, AgentError, OSError, psycopg.OperationalError, PoolTimeout) as exc:
        print(f"✗ {exc}")
        return 1
    finally:
        await auth.aclose()
    return 0


async def db_cmd(action: str) -> int:
    settings = load_settings()
    try:
        pool = await open_pool(settings.database_url)
    except (psycopg.OperationalError, PoolTimeout) as exc:
        print(f"✗ cannot connect to {settings.database_url}: {exc}")
        print("  start it with `docker compose up -d`")
        return 1
    try:
        if action == "migrate":
            applied = await migrate(pool)
            print("\n".join(f"✓ applied {name}" for name in applied) or "✓ up to date")
        elif action == "jobs":
            for job in reversed(await JobQueue(pool).list()):
                error = (job.last_error or "").strip().splitlines()[-1:] or [""]
                print(
                    f"{job.id:>5} {job.kind:<10} {job.status:<8} "
                    f"attempt {job.attempts}/{job.max_attempts} {job.key or ''} {error[0]}"
                )
        elif action == "events":
            for event in await PgEventLog(pool).recent():
                print(event.summary())
    finally:
        await pool.close()
    return 0


def repo_graph_cmd(path: str, as_json: bool, changed: list[str] | None) -> int:
    from sf.repo import GraphError, load_repo_graph

    try:
        graph = load_repo_graph(Path(path).expanduser().resolve())
    except (GraphError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if changed is not None:
        print("\n".join(sorted(graph.affected(changed))))
    elif as_json:
        print(json.dumps([p.model_dump() for p in graph.packages()], indent=2))
    else:
        print(graph.describe())
        print(f"\nCODEOWNERS: {graph.codeowners.source or 'none'}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="sf", description="Software Factory")
    parser.add_argument("-v", "--verbose", action="store_true", help="log each poll cycle")
    sub = parser.add_subparsers(dest="command", required=True)
    gh = sub.add_parser("github", help="GitHub App commands")
    gh_sub = gh.add_subparsers(dest="github_command", required=True)
    gh_sub.add_parser("check", help="check App credentials and installations")
    p = sub.add_parser("poll", help="poll a repo and print new events")
    p.add_argument("--repo", help="owner/name (default: the installation's only repo)")
    p.add_argument("--branch", default="main")
    p.add_argument("--once", action="store_true", help="run one cycle and exit")
    srv = sub.add_parser("serve", help="run the factory (poller, router, workers)")
    srv.add_argument("--repo", help="owner/name (default: the installation's only repo)")
    srv.add_argument("--branch", default="main")
    srv.add_argument("--workers", type=int, help="number of workers (default: SF_WORKERS or 2)")
    db = sub.add_parser("db", help="database commands")
    db.add_argument("action", choices=["migrate"])
    rp = sub.add_parser("repo", help="repo structure commands")
    rp_sub = rp.add_subparsers(dest="repo_command", required=True)
    rg = rp_sub.add_parser("graph", help="show the packages of a checkout")
    rg.add_argument("path", nargs="?", default=".", help="checkout to read (default: .)")
    rg.add_argument("--json", action="store_true", help="print packages as JSON")
    rg.add_argument(
        "--affected", nargs="*", metavar="PATH", help="print packages affected by these paths"
    )
    sub.add_parser("jobs", help="list recent jobs")
    sub.add_parser("events", help="list recent events")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO if args.verbose else logging.WARNING,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%H:%M:%S",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    if args.command == "github" and args.github_command == "check":
        return asyncio.run(github_check())
    if args.command == "poll":
        return asyncio.run(poll(args.repo, args.branch, args.once))
    if args.command == "serve":
        return asyncio.run(serve_cmd(args.repo, args.branch, args.workers))
    if args.command == "db":
        return asyncio.run(db_cmd(args.action))
    if args.command == "repo":
        return repo_graph_cmd(args.path, args.json, args.affected)
    if args.command in ("jobs", "events"):
        return asyncio.run(db_cmd(args.command))
    parser.error("unknown command")
    return 2


if __name__ == "__main__":
    sys.exit(main())
