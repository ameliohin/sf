"""The unified agent wrapper (ARCHITECTURE.md §9.1).

Every backend (Claude, Codex, Agy) is an *agent run*: it can read and edit the
working copy and run tools inside a sandbox. SF owns git and GitHub; agents
never get a GitHub token.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from sf.models.config import AgentRole, Backend
from sf.sandbox import Mount


class ToolPolicy(StrEnum):
    READ_ONLY = "read_only"
    """Triage, critics, decomposer, reviewer, verifier."""
    EDIT = "edit"
    """Spec writer."""
    EDIT_AND_SHELL = "edit_and_shell"
    """Coder."""


class AgentRequest(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    role: AgentRole
    prompt: str
    workdir: Path
    tools: ToolPolicy
    allowed_paths: list[str] = Field(default_factory=lambda: ["**"])
    """Globs the agent may change. SF checks the diff against them after the run."""
    output_schema: type[BaseModel] | None = None
    mounts: list[Mount] = Field(default_factory=list)
    """Extra read-only mounts, e.g. the repo mirror a shared clone borrows objects from."""
    timeout_s: int = Field(default=1800, gt=0)
    budget_usd: float = Field(default=5.0, gt=0)
    model: str | None = None
    """The model to run (the router sets it from the route); None: the backend's default."""
    # Who the run is for, for the cost ledger: the repo, and the feature and task if any.
    repo: str = ""
    feature: int | None = None
    task: str | None = None
    avoid_backend: Backend | None = None
    """Run on another backend if one is offered: the author's, for a critic (the router)."""
    started: Callable[[Path], Awaitable[None]] | None = Field(default=None, exclude=True)
    """Called with the transcript's path before the agent starts, so the screens can show
    the run while it is written (the router sets it)."""


class Usage(BaseModel):
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    duration_s: float = 0.0
    model: str | None = None
    """The model that ran, as the backend reports it (e.g. `claude-opus-5-5` for `opus`)."""


class AgentResult(BaseModel):
    backend: Backend
    output: Any
    """An instance of the request's output_schema, or the final text if there is none."""
    changed_files: list[str]
    """Computed by SF from git after the run, never reported by the agent."""
    usage: Usage
    transcript_path: Path | None = None


class AgentError(RuntimeError):
    """The run failed: timeout, crash, budget exceeded, or invalid structured output.

    `usage` is what the failed run used, when the backend reported it: it was spent."""

    def __init__(
        self, message: str, *, usage: Usage | None = None, transcript: Path | None = None
    ) -> None:
        super().__init__(message)
        self.usage = usage
        self.transcript = transcript


class AgentUnavailable(AgentError):
    """The backend can't run at all (no credentials, rejected, over quota): the router
    tries the next backend in the fallback order."""


@runtime_checkable
class AgentBackend(Protocol):
    name: Backend

    async def run(self, request: AgentRequest) -> AgentResult: ...
