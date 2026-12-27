"""A task's timeline (roadmap 7.5): what happened to it, in order, in one list.

Agent runs (with time, cost and a link to the transcript), the factory's notes about the
task (commits, fix rounds, merges, supersessions) and the decisions on its commits (the
code reviewer's and people's), oldest first.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

from sf.agents.runs import Run

Kind = Literal["agent", "note", "decision"]

VERDICTS = {"approve": "approved", "request_changes": "requested changes on",
            "withdraw": "withdrew from"}  # fmt: skip
ROLE_LABELS = {"coder": "Coder", "code_reviewer": "Code reviewer", "verifier": "Verifier"}


@dataclass(frozen=True)
class Event:
    at: datetime
    kind: Kind
    who: str
    text: str  # Markdown, one paragraph
    state: str = ""  # agent: running, ok, failed; note: its kind; decision: its verdict
    cost_usd: Decimal | None = None
    duration_s: float | None = None
    url: str | None = None
    details_title: str | None = None
    details: str | None = None


def task_timeline(
    runs: list[Run], notes: list[Any], approvals: list[Any], *, agent: str = "sf:code_reviewer"
) -> list[Event]:
    """One task's events, oldest first. `notes`: the feature's notes (others are left
    out by the caller); `approvals`: the decisions on the task's commits."""
    events: list[Event] = []
    for r in runs:
        role = ROLE_LABELS.get(r.role, r.label.capitalize())
        model = f"{r.backend}{f' · {r.model}' if r.model else ''}"
        state = "running" if r.running else "ok" if r.ok else "failed"
        what = {"running": "running", "ok": "ran", "failed": "failed"}[state]
        events.append(Event(
            r.at, "agent", role, f"{role} {what} ({model})"
            + (f": {r.error}" if state == "failed" and r.error else ""), state,
            cost_usd=None if r.running else r.cost_usd,
            duration_s=None if r.running else r.duration_s, url=r.url,
        ))  # fmt: skip
    for n in notes:
        events.append(Event(n.created_at, "note", n.author or "factory", n.body, n.kind,
                            details_title=n.details_title, details=n.details))  # fmt: skip
    for a in approvals:
        who = "Code reviewer" if a.username == agent else a.username
        body = "" if a.username == agent or not a.body else f": {a.body.strip()}"
        events.append(Event(a.created_at, "decision", who,
                            f"{who} {VERDICTS.get(a.verdict, a.verdict)} `{a.subject[:7]}`{body}",
                            a.verdict))  # fmt: skip
    return sorted(events, key=lambda e: e.at)


def spent(events: list[Event]) -> Decimal:
    return sum((e.cost_usd or Decimal(0) for e in events), Decimal(0))
