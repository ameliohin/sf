"""Task plans: `specs/<feature#>-<slug>/plan.md` (ARCHITECTURE.md §5.3)."""

from __future__ import annotations

import re
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field, field_validator

TASK_KEY_RE = re.compile(r"^T[1-9]\d*$")


class TaskKind(StrEnum):
    CODE = "code"
    MIGRATION = "migration"
    CONTRACT = "contract"
    PIPELINE = "pipeline"
    DOCS = "docs"


class TaskSize(StrEnum):
    S = "S"
    M = "M"
    L = "L"


class TaskStatus(StrEnum):
    ACTIVE = "active"
    CANCELLED = "cancelled"
    """Cancelled tasks stay in the plan, struck through, so their keys are never reused."""


class PlannedTask(BaseModel):
    key: str = Field(pattern=TASK_KEY_RE.pattern)
    title: str = Field(min_length=1)
    kind: TaskKind
    package: str = Field(min_length=1)
    touches: list[str] = Field(default_factory=list[str])
    """Path globs the task will modify. Used for path locks."""
    implements: list[str] = Field(default_factory=list[str])
    """Spec AC IDs, e.g. ["AC-1", "AC-3"]."""
    acceptance: list[str] = Field(default_factory=list[str])
    tests: list[str] = Field(default_factory=list[str])
    depends_on: list[str] = Field(default_factory=list[str])
    size: TaskSize
    reason: str | None = None
    """Why a pipeline/docs task implements no AC."""
    status: TaskStatus = TaskStatus.ACTIVE

    @property
    def active(self) -> bool:
        return self.status is TaskStatus.ACTIVE

    @property
    def number(self) -> int:
        return int(self.key.removeprefix("T"))


class TaskPlan(BaseModel):
    feature: int = Field(gt=0)
    title: str
    spec_version: int = Field(ge=1)
    spec_sha: str = Field(min_length=7)
    revision: int = Field(ge=1)
    tasks: list[PlannedTask]

    @field_validator("spec_sha", mode="before")
    @classmethod
    def _sha_as_text(cls, value: Any) -> Any:
        # A hand-edited, unquoted all-digit SHA is loaded by YAML as an int.
        return str(value) if isinstance(value, int) else value

    @property
    def active_tasks(self) -> list[PlannedTask]:
        return [t for t in self.tasks if t.active]

    def task(self, key: str) -> PlannedTask | None:
        return next((t for t in self.tasks if t.key == key), None)
