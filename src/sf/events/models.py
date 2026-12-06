"""Factory events (ARCHITECTURE.md §8.2, §8.5).

Webhooks and the poller both produce `Event`s in this shape. `id` is a
deterministic key, so the same change seen twice (two poll cycles, or a webhook
and a poll) is stored once.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, Field


class EventKind(StrEnum):
    ISSUE_OPENED = "issue_opened"
    ISSUE_UPDATED = "issue_updated"  # first seen after the baseline, previous state unknown
    ISSUE_EDITED = "issue_edited"  # title or body changed
    ISSUE_CLOSED = "issue_closed"
    ISSUE_REOPENED = "issue_reopened"
    LABEL_ADDED = "label_added"
    LABEL_REMOVED = "label_removed"
    PR_OPENED = "pr_opened"
    PR_CLOSED = "pr_closed"
    PR_MERGED = "pr_merged"
    PR_REOPENED = "pr_reopened"
    PR_SYNCHRONIZED = "pr_synchronized"  # new head commit: a push, or a newly opened PR
    COMMENT_CREATED = "comment_created"
    COMMENT_EDITED = "comment_edited"
    REVIEW_COMMENT_CREATED = "review_comment_created"
    REVIEW_COMMENT_EDITED = "review_comment_edited"
    REVIEW_SUBMITTED = "review_submitted"
    CHECKS_COMPLETED = "checks_completed"  # every CI check on a PR's head commit finished
    DEPLOYMENT_FINISHED = "deployment_finished"  # a deployment succeeded or failed
    PUSH = "push"


class Event(BaseModel):
    id: str
    kind: EventKind
    source: Literal["poll", "webhook"]
    repo: str
    number: int | None = None  # issue or PR number
    actor: str | None = None  # None when the source can't tell (e.g. polled label changes)
    occurred_at: datetime
    payload: dict[str, Any] = Field(default_factory=dict)

    def summary(self) -> str:
        where = f"#{self.number}" if self.number is not None else ""
        who = f" by {self.actor}" if self.actor else ""
        detail = self.payload.get("label") or self.payload.get("state") or ""
        detail = f" {detail}" if detail else ""
        at = self.occurred_at.astimezone()
        return f"{at:%H:%M:%S} {self.repo}{where} {self.kind}{detail}{who}"
