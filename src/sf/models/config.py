"""Agent backends and roles, and a repo's `.factory/config.yaml` (ARCHITECTURE.md §9.1)."""

from __future__ import annotations

import os
import re
from enum import StrEnum
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator


class Backend(StrEnum):
    CLAUDE = "claude"
    CODEX = "codex"
    AGY = "agy"


class AgentRole(StrEnum):
    TRIAGE = "triage"
    SPEC_WRITER = "spec_writer"
    SPEC_CRITIC = "spec_critic"
    DECOMPOSER = "decomposer"
    PLAN_CRITIC = "plan_critic"
    CODER = "coder"
    CODE_REVIEWER = "code_reviewer"
    VERIFIER = "verifier"


SECRET_PREFIX = "SF_SMOKE_"
_VAR = re.compile(r"\$\{([A-Z0-9_]+)\}")


class SmokeEnv(BaseModel):
    """Where smoke checks reach one deploy environment (§5.6)."""

    model_config = ConfigDict(extra="forbid")

    # The environment's address. Left out: the URL its deployment reported to GitHub.
    url: str | None = None
    # Sent with every check. `${SF_SMOKE_…}` is read from the server's environment, so a
    # token stays out of the repo; other variables aren't read.
    headers: dict[str, str] = Field(default_factory=dict[str, str])
    smoke: bool = True  # false: no smoke checks here (an environment nobody may poke)

    @field_validator("url")
    @classmethod
    def _url(cls, value: str | None) -> str | None:
        if value is not None and not value.startswith(("http://", "https://")):
            raise ValueError("an http:// or https:// address")
        return value.rstrip("/") if value else value

    @field_validator("headers")
    @classmethod
    def _headers(cls, value: dict[str, str]) -> dict[str, str]:
        for v in value.values():
            for name in _VAR.findall(v):
                if not name.startswith(SECRET_PREFIX):
                    raise ValueError(f"only {SECRET_PREFIX}… variables can be read, not {name}")
        return value

    def resolved_headers(self) -> tuple[dict[str, str], list[str]]:
        """The headers with `${SF_SMOKE_…}` filled in, and the variables that aren't set."""
        missing: list[str] = []

        def fill(m: re.Match[str]) -> str:
            found = os.environ.get(m[1])
            if found is None:
                missing.append(m[1])
                return ""
            return found

        return {k: _VAR.sub(fill, v) for k, v in self.headers.items()}, missing


class FactoryConfig(BaseModel):
    """A repo's `.factory/config.yaml`. Agent routing moved to the factory settings (5.6);
    an `agents:` or `fallback:` key left from before is ignored."""

    model_config = ConfigDict(extra="ignore")

    # How `main` is protected (§6.6): GitHub's ruleset (the default), or `unprotected` for
    # a private repo on GitHub Free, where SF detects foreign commits instead.
    main_protection: Literal["ruleset", "unprotected"] = "ruleset"
    # Deploy environments by their GitHub name, for smoke checks (§5.6).
    environments: dict[str, SmokeEnv] = Field(default_factory=dict[str, SmokeEnv])

    @classmethod
    def from_yaml(cls, text: str) -> FactoryConfig:
        return cls.model_validate(yaml.safe_load(text) or {})
