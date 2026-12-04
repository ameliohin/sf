"""`sf` command line."""

from __future__ import annotations

import argparse
import asyncio
import sys

from sf.github.auth import GitHubAppAuth, GitHubAuthError
from sf.settings import load_settings


async def github_check() -> int:
    """Check the App credentials and show where the App is installed."""
    settings = load_settings()
    key_path = settings.github_private_key_path.expanduser()
    if not key_path.exists():
        print(f"✗ private key not found at {key_path}")
        return 1
    auth = GitHubAppAuth.from_key_file(settings.github_app_id, key_path)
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
    except GitHubAuthError as exc:
        print(f"✗ {exc}")
        return 1
    finally:
        await auth.aclose()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="sf", description="Software Factory")
    sub = parser.add_subparsers(dest="command", required=True)
    gh = sub.add_parser("github", help="GitHub App commands")
    gh_sub = gh.add_subparsers(dest="github_command", required=True)
    gh_sub.add_parser("check", help="check App credentials and installations")
    args = parser.parse_args(argv)

    if args.command == "github" and args.github_command == "check":
        return asyncio.run(github_check())
    parser.error("unknown command")
    return 2


if __name__ == "__main__":
    sys.exit(main())
