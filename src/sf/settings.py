"""Server settings, from environment variables or `~/.config/sf/env`.

Secrets (the App's private key) are referenced by path and never stored here.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

DEFAULT_ENV_FILE = Path("~/.config/sf/env")
DEFAULT_KEY_PATH = Path("~/.config/sf/github-app.pem")
DEFAULT_STATE_DIR = Path("~/.local/state/sf")


class Settings(BaseModel):
    github_app_id: int
    github_private_key_path: Path = DEFAULT_KEY_PATH
    github_installation_id: int | None = None
    # The repos this factory serves (§8.6), comma-separated owner/name. Empty: every repo
    # the App's installation covers, re-read every 10 minutes.
    repos: str = ""
    event_source: Literal["poll", "webhook", "both"] = "poll"
    poll_active_interval_s: int = Field(default=20, gt=0)
    poll_idle_interval_s: int = Field(default=180, gt=0)
    database_url: str = "postgresql://sf:sf@127.0.0.1:5433/sf"  # docker-compose.yml
    # Set here, workers, max_parallel_tasks and digest_hour pin the factory settings (5.6):
    # the Settings page shows them read-only. Unset, admins choose them there.
    workers: int = Field(default=2, gt=0)
    sandbox: Literal["docker", "local"] = "docker"  # local: no isolation, dev only
    agent_image: str = "sf-agent:latest"
    claude_model: str = "sonnet"  # a Claude route with no model of its own runs this
    claude_token_path: Path = Path("~/.config/sf/claude-token")  # from `claude setup-token`
    state_dir: Path = DEFAULT_STATE_DIR  # poll snapshots and the local event log
    max_parallel_tasks: int = Field(default=1, gt=0)  # coder runs at the same time
    codex_model: str | None = None  # a Codex route with no model; None: Codex's default
    codex_home: Path = Path("~/.config/sf/codex")  # the factory's own `codex login`
    # Before 5.6 these set routing; now they only seed the first version of the factory
    # settings, and the Settings page sets routing, models and budgets per role.
    agents: str = ""  # e.g. `code_reviewer=codex`
    agent_fallback: str = "claude"
    reviewer_model: str | None = None
    coder_budget_usd: float = Field(default=3.0, gt=0)
    reviewer_budget_usd: float = Field(default=2.0, gt=0)
    verifier_budget_usd: float = Field(default=2.0, gt=0)
    # The factory UI (§8.7). Listens on localhost by default: put it behind HTTPS (a tunnel
    # or a reverse proxy) before exposing it, and then set web_secure_cookies.
    web_enabled: bool = True
    web_host: str = "127.0.0.1"
    web_port: int = Field(default=8780, gt=0, lt=65536)
    web_secure_cookies: bool = False  # True: cookies only over HTTPS
    web_public_url: str | None = None  # e.g. https://sf.example.ts.net: links in PRs to the UI
    session_days: int = Field(default=30, gt=0)
    transcript_days: int = Field(default=90, gt=0)  # agent transcripts are kept this long
    # Telegram (5.4): the bot's token from @BotFather, saved here (chmod 600). No file: off.
    telegram_token_path: Path = Path("~/.config/sf/telegram-token")
    digest_hour: int = Field(default=8, ge=0, le=23)  # local time of the daily digest
    # Backups (§8.6): a daily dump, verified by a restore into a scratch database. Put
    # backup_dir on storage off the machine. backup_hour -1 turns the daily backup off.
    backup_dir: Path = DEFAULT_STATE_DIR / "backups"
    backup_keep: int = Field(default=14, gt=0)
    backup_hour: int = Field(default=3, ge=-1, le=23)
    pg_tools: Literal["auto", "local", "docker"] = "auto"  # how to run pg_dump/pg_restore
    pg_image: str = "postgres:17"  # with pg_tools=docker: the server's major version or newer


def read_env_file(path: Path) -> dict[str, str]:
    """Parse simple KEY=VALUE lines. Blank lines and # comments are ignored."""
    values: dict[str, str] = {}
    path = path.expanduser()
    if not path.exists():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip().strip("'\"")
    return values


def load_settings(env_file: Path = DEFAULT_ENV_FILE) -> Settings:
    """Environment variables override the env file. Keys are `SF_<FIELD>` in upper case."""
    merged = {**read_env_file(env_file), **os.environ}
    data = {
        name: merged[f"SF_{name.upper()}"]
        for name in Settings.model_fields
        if f"SF_{name.upper()}" in merged
    }
    settings = Settings.model_validate(data)
    settings.github_private_key_path = settings.github_private_key_path.expanduser()
    settings.state_dir = settings.state_dir.expanduser()
    settings.claude_token_path = settings.claude_token_path.expanduser()
    settings.codex_home = settings.codex_home.expanduser()
    settings.telegram_token_path = settings.telegram_token_path.expanduser()
    return settings
