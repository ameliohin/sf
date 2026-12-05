"""`sf` command line."""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import sys

from sf.events.log import JsonlEventLog
from sf.events.models import Event
from sf.events.poller import PollState, RepoPoller, run_poller
from sf.github.auth import GitHubAppAuth
from sf.github.client import GitHubClient
from sf.github.errors import GitHubError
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
        if repo is None:
            repos = await auth.installation_repositories(settings.github_installation_id)
            if len(repos) != 1:
                print("✗ the installation has several repos: pass --repo owner/name")
                return 1
            repo = repos[0]["full_name"]
        assert repo is not None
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

        def after_cycle() -> None:
            state.save(state_path)
            rate = gh.rate_limit
            remaining = f", rate limit {rate.remaining}/{rate.limit}" if rate else ""
            logging.getLogger("sf.poll").info(
                "cycle done: %d counted calls, %d not modified%s",
                gh.stats.counted,
                gh.stats.not_modified,
                remaining,
            )

        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop.set)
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
    parser.error("unknown command")
    return 2


if __name__ == "__main__":
    sys.exit(main())
