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


class Settings(BaseModel):
    github_app_id: int
    github_private_key_path: Path = DEFAULT_KEY_PATH
    github_installation_id: int | None = None
    event_source: Literal["poll", "webhook", "both"] = "poll"
    poll_active_interval_s: int = Field(default=20, gt=0)
    poll_idle_interval_s: int = Field(default=180, gt=0)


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
    if "github_private_key_path" in data:
        data["github_private_key_path"] = str(Path(data["github_private_key_path"]).expanduser())
    return Settings.model_validate(data)
