"""`.factory/config.yaml`: which backend runs each agent role (ARCHITECTURE.md §9.1)."""

from __future__ import annotations

from enum import StrEnum
from typing import Literal, Self

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from sf.models.common import ValidationIssue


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


# (author role, role that reviews its work). Reviewers should run on other backends.
REVIEW_PAIRS = (
    (AgentRole.SPEC_WRITER, AgentRole.SPEC_CRITIC),
    (AgentRole.DECOMPOSER, AgentRole.PLAN_CRITIC),
    (AgentRole.CODER, AgentRole.CODE_REVIEWER),
)


class FactoryConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agents: dict[AgentRole, list[Backend]]
    fallback: list[Backend] = Field(min_length=1)
    # How `main` is protected (§6.6): GitHub's ruleset (the default), or `unprotected` for
    # a private repo on GitHub Free, where SF detects foreign commits instead.
    main_protection: Literal["ruleset", "unprotected"] = "ruleset"

    @field_validator("agents", mode="before")
    @classmethod
    def _single_to_list(cls, value: object) -> object:
        if isinstance(value, dict):
            return {k: v if isinstance(v, list) else [v] for k, v in value.items()}
        return value

    @model_validator(mode="after")
    def _every_role_configured(self) -> Self:
        missing = [r.value for r in AgentRole if not self.agents.get(r)]
        if missing:
            raise ValueError(f"agents: no backend for {', '.join(missing)}")
        return self

    def backends_for(self, role: AgentRole) -> list[Backend]:
        """Configured backends for the role, then the fallback order without duplicates."""
        ordered = [*self.agents[role], *self.fallback]
        return list(dict.fromkeys(ordered))

    def cross_model_issues(self) -> list[ValidationIssue]:
        """Reviewers that share a backend with the author they review.

        Mandatory to fix in solo mode, where the critics are the only second opinion.
        """
        issues = []
        for author, reviewer in REVIEW_PAIRS:
            shared = set(self.agents[author]) & set(self.agents[reviewer])
            if shared:
                issues.append(
                    ValidationIssue(
                        code="config.cross_model",
                        message=f"{reviewer} reviews {author} on the same backend "
                        f"({', '.join(sorted(shared))})",
                        ref=reviewer.value,
                    )
                )
        return issues

    @classmethod
    def from_yaml(cls, text: str) -> FactoryConfig:
        return cls.model_validate(yaml.safe_load(text) or {})
