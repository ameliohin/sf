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
    event_source: Literal["poll", "webhook", "both"] = "poll"
    poll_active_interval_s: int = Field(default=20, gt=0)
    poll_idle_interval_s: int = Field(default=180, gt=0)
    database_url: str = "postgresql://sf:sf@127.0.0.1:5433/sf"  # docker-compose.yml
    workers: int = Field(default=2, gt=0)
    sandbox: Literal["docker", "local"] = "docker"  # local: no isolation, dev only
    agent_image: str = "sf-agent:latest"
    claude_model: str = "sonnet"
    claude_token_path: Path = Path("~/.config/sf/claude-token")  # from `claude setup-token`
    state_dir: Path = DEFAULT_STATE_DIR  # poll snapshots and the local event log
    max_parallel_tasks: int = Field(default=1, gt=0)  # coder runs at the same time
    coder_budget_usd: float = Field(default=3.0, gt=0)  # per agent run
    # The reviewer should differ from the coder (§6.2 solo mode); until the Codex adapter
    # exists, a different Claude model is the closest. None: the same model as the others.
    reviewer_model: str | None = None
    reviewer_budget_usd: float = Field(default=2.0, gt=0)  # per review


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
    return settings
