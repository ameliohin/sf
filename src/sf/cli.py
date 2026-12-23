"""`sf` command line."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import logging
import signal
import sys
from pathlib import Path

import psycopg
from psycopg_pool import PoolTimeout

from sf.accounts import AccountError, SessionStore, TeamStore, UserStore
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


async def web_cmd(host: str | None, port: int | None) -> int:
    """The factory UI alone, without GitHub, the poller or the agents."""
    from datetime import timedelta

    from sf.web import bind, create_app, run_web

    settings = load_settings_without_github()
    try:
        pool = await open_pool(settings.database_url)
    except (psycopg.OperationalError, PoolTimeout) as exc:
        print(f"✗ cannot connect to {settings.database_url}: {exc}")
        return 1
    try:
        await migrate(pool)
        sock = bind(host or settings.web_host, port or settings.web_port)
        ttl = timedelta(days=settings.session_days)
        app = create_app(pool, secure_cookies=settings.web_secure_cookies, session_ttl=ttl)
        bound_host, bound_port = sock.getsockname()[:2]
        print(f"✓ factory UI on http://{bound_host}:{bound_port}  (Ctrl-C to stop)", flush=True)
        await run_web(app, sock, stop=_stop_on_signals(), sessions=SessionStore(pool, ttl=ttl))
    except OSError as exc:
        print(f"✗ {exc}")
        return 1
    finally:
        await pool.close()
    return 0


def load_settings_without_github() -> Settings:
    """Settings for commands that never talk to GitHub: the App id may be unset."""
    import os

    if "SF_GITHUB_APP_ID" not in os.environ:
        from sf.settings import DEFAULT_ENV_FILE, read_env_file

        if "SF_GITHUB_APP_ID" not in read_env_file(DEFAULT_ENV_FILE):
            os.environ["SF_GITHUB_APP_ID"] = "0"
    return load_settings()


def _read_password(password_stdin: bool) -> str:
    if password_stdin:
        return sys.stdin.readline().rstrip("\n")
    first = getpass.getpass("Password: ")
    if getpass.getpass("Repeat password: ") != first:
        raise AccountError("passwords don't match")
    return first


async def accounts_cmd(args: argparse.Namespace) -> int:
    settings = load_settings_without_github()
    try:
        pool = await open_pool(settings.database_url)
    except (psycopg.OperationalError, PoolTimeout) as exc:
        print(f"✗ cannot connect to {settings.database_url}: {exc}")
        print("  start it with `docker compose up -d`")
        return 1
    try:
        await migrate(pool)
        users, teams = UserStore(pool), TeamStore(pool)
        if args.command == "user":
            action = args.user_command
            if action == "create":
                password = _read_password(args.password_stdin)
                user = await users.create(
                    args.name, password, display_name=args.display_name, is_admin=args.admin
                )
                print(f"✓ created {user.username}{' (admin)' if user.is_admin else ''}")
            elif action == "passwd":
                if await users.get(args.name) is None:
                    raise AccountError(f"no user {args.name!r}")
                await users.set_password(args.name, _read_password(args.password_stdin))
                print(f"✓ password changed for {args.name}; their sessions were ended")
            elif action in ("disable", "enable"):
                await users.set_disabled(args.name, action == "disable")
                print(f"✓ {args.name} {action}d")
            elif action == "list":
                for u in await users.list():
                    flags = ", ".join(
                        f for f, on in (("admin", u.is_admin), ("disabled", u.disabled)) if on
                    )
                    print(f"{u.username:<20} {u.display_name:<24} {flags}")
        else:
            action = args.team_command
            if action == "create":
                await teams.create(args.name)
                print(f"✓ created team {args.name}")
            elif action == "add":
                await teams.add(args.team, args.user)
                print(f"✓ {args.user} is in {args.team}")
            elif action == "remove":
                await teams.remove(args.team, args.user)
                print(f"✓ {args.user} is not in {args.team}")
            elif action == "list":
                for t in await teams.list():
                    print(f"{t.name:<20} {', '.join(t.members) or '(no members)'}")
    except AccountError as exc:
        print(f"✗ {exc}")
        return 1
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
    wb = sub.add_parser("web", help="run only the factory UI (no GitHub, no agents)")
    wb.add_argument("--host", help="address to listen on (default: SF_WEB_HOST or 127.0.0.1)")
    wb.add_argument("--port", type=int, help="port (default: SF_WEB_PORT or 8780)")
    us = sub.add_parser("user", help="factory accounts")
    us_sub = us.add_subparsers(dest="user_command", required=True)
    uc = us_sub.add_parser("create", help="create an account (asks for the password)")
    uc.add_argument("name")
    uc.add_argument("--admin", action="store_true", help="can manage users and settings")
    uc.add_argument("--display-name", help="name shown in the UI (default: the username)")
    uc.add_argument("--password-stdin", action="store_true", help="read the password from stdin")
    up = us_sub.add_parser("passwd", help="set a new password and end the user's sessions")
    up.add_argument("name")
    up.add_argument("--password-stdin", action="store_true", help="read the password from stdin")
    for name, text in (("disable", "block logins and end sessions"), ("enable", "allow logins")):
        us_sub.add_parser(name, help=text).add_argument("name")
    us_sub.add_parser("list", help="list accounts")
    tm = sub.add_parser("team", help="factory teams")
    tm_sub = tm.add_subparsers(dest="team_command", required=True)
    tm_sub.add_parser("create", help="create a team").add_argument("name")
    for name, text in (("add", "add a user to a team"), ("remove", "remove a user from a team")):
        tp = tm_sub.add_parser(name, help=text)
        tp.add_argument("team")
        tp.add_argument("user")
    tm_sub.add_parser("list", help="list teams and members")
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
    if args.command == "web":
        return asyncio.run(web_cmd(args.host, args.port))
    if args.command in ("user", "team"):
        return asyncio.run(accounts_cmd(args))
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
