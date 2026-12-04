"""Types shared across models."""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel


class Risk(StrEnum):
    LOW = "low"
    HIGH = "high"


class ValidationIssue(BaseModel):
    """One problem found by a deterministic check (reported through `sf/validate`)."""

    code: str
    """Stable machine-readable identifier, e.g. `plan.coverage`."""
    message: str
    ref: str | None = None
    """What the issue is about, e.g. an AC or task key."""

    def __str__(self) -> str:
        where = f"[{self.ref}] " if self.ref else ""
        return f"{self.code}: {where}{self.message}"
