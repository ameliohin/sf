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
    ROADMAP = "roadmap"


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


_PLACEHOLDER = re.compile(r"(?<!\$)\{(\w+)\}")
"""`{packages}` in a command; `${VAR}` is the shell's and stays as written."""


def placeholders(command: str) -> set[str]:
    return set(_PLACEHOLDER.findall(command))


def fill(command: str, values: dict[str, str]) -> str:
    """The command with its placeholders replaced (values already shell-quoted)."""
    return _PLACEHOLDER.sub(lambda m: values.get(m[1], m[0]), command)


class TestsConfig(BaseModel):
    """How SF runs a repo's tests and checks (§7), when it can't tell from the repo itself
    or should do it differently. Each command runs with `sh -c` in the sandbox, from the
    repo's root."""

    __test__ = False  # not a pytest class
    model_config = ConfigDict(extra="forbid")

    # Run first, before tests and before checks: installing dependencies, typically.
    setup: str | None = None
    # The tests of the packages a change affects. `{packages}`: their paths, `{names}`:
    # their names, space-separated. Without either it runs as written (every test).
    command: str | None = None
    # Exactly these tests: the ones a `covers:` marker names. `{tests}`: `file::name` IDs,
    # `{files}`: their files, `{pattern}`: their names as one regex. Left out: SF runs the
    # tests of the packages holding those files.
    single: str | None = None
    # The lint, format and type checks CI runs besides the tests, over the whole repo.
    checks: list[str] | None = None

    @field_validator("command")
    @classmethod
    def _command(cls, value: str | None) -> str | None:
        return _only(value, {"packages", "names"})

    @field_validator("single")
    @classmethod
    def _single(cls, value: str | None) -> str | None:
        return _only(value, {"tests", "files", "pattern"})

    @field_validator("setup")
    @classmethod
    def _setup(cls, value: str | None) -> str | None:
        return _only(value, set())

    @field_validator("checks")
    @classmethod
    def _checks(cls, value: list[str] | None) -> list[str] | None:
        for c in value or []:
            _only(c, set())
        return value


def _only(command: str | None, allowed: set[str]) -> str | None:
    if command is None:
        return None
    if not command.strip():
        raise ValueError("an empty command")
    if unknown := placeholders(command) - allowed:
        known = ", ".join(f"{{{a}}}" for a in sorted(allowed)) or "none"
        raise ValueError(f"unknown placeholder {{{sorted(unknown)[0]}}} (here: {known})")
    return command.strip()


class CdConfig(BaseModel):
    """Whether SF may write the repo's CD (§10)."""

    model_config = ConfigDict(extra="forbid")

    # SF's coder may write `.github/workflows/` (`pipeline` tasks). The GitHub App then
    # needs the Workflows permission too. Every workflow change needs a person's approval.
    write_workflows: bool = False


class FactoryConfig(BaseModel):
    """A repo's `.factory/config.yaml`. Agent routing moved to the factory settings (5.6);
    an `agents:` or `fallback:` key left from before is ignored."""

    model_config = ConfigDict(extra="ignore")

    # How `main` is protected (§6.6): GitHub's ruleset (the default), or `unprotected` for
    # a private repo on GitHub Free, where SF detects foreign commits instead.
    main_protection: Literal["ruleset", "unprotected"] = "ruleset"
    # Deploy environments by their GitHub name, for smoke checks (§5.6).
    environments: dict[str, SmokeEnv] = Field(default_factory=dict[str, SmokeEnv])
    # How to run the tests and checks, when the repo's own files don't say (§7).
    tests: TestsConfig | None = None
    cd: CdConfig = Field(default_factory=CdConfig)

    @classmethod
    def from_yaml(cls, text: str) -> FactoryConfig:
        return cls.model_validate(yaml.safe_load(text) or {})
