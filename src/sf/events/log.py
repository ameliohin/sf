"""The event log: every event is stored once, keyed by `Event.id` (ARCHITECTURE.md §8.2).

The Postgres log comes with the job queue (roadmap 0.4). Until then `JsonlEventLog`
keeps events in a local file so `sf poll` survives restarts.
"""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path
from typing import Protocol

from sf.events.models import Event


class EventLog(Protocol):
    async def append(self, events: Iterable[Event]) -> list[Event]:
        """Store events not seen before and return only those."""
        ...


class MemoryEventLog:
    def __init__(self) -> None:
        self.events: list[Event] = []
        self._ids: set[str] = set()

    async def append(self, events: Iterable[Event]) -> list[Event]:
        new = []
        for event in events:
            if event.id not in self._ids:
                self._ids.add(event.id)
                new.append(event)
        self.events.extend(new)
        return new


class JsonlEventLog(MemoryEventLog):
    def __init__(self, path: Path) -> None:
        super().__init__()
        self.path = path
        if path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    event = Event.model_validate_json(line)
                    self._ids.add(event.id)
                    self.events.append(event)

    async def append(self, events: Iterable[Event]) -> list[Event]:
        new = await super().append(events)
        if new:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as fh:
                for event in new:
                    fh.write(event.model_dump_json() + "\n")
        return new
