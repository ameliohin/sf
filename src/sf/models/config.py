"""Agent backends and roles, and a repo's `.factory/config.yaml` (ARCHITECTURE.md §9.1)."""

from __future__ import annotations

from enum import StrEnum
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict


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


class FactoryConfig(BaseModel):
    """A repo's `.factory/config.yaml`. Agent routing moved to the factory settings (5.6);
    an `agents:` or `fallback:` key left from before is ignored."""

    model_config = ConfigDict(extra="ignore")

    # How `main` is protected (§6.6): GitHub's ruleset (the default), or `unprotected` for
    # a private repo on GitHub Free, where SF detects foreign commits instead.
    main_protection: Literal["ruleset", "unprotected"] = "ruleset"

    @classmethod
    def from_yaml(cls, text: str) -> FactoryConfig:
        return cls.model_validate(yaml.safe_load(text) or {})
