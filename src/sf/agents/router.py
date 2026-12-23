"""Per-role backend routing with fallback (ARCHITECTURE.md §9.1).

Each role runs on its configured backends in order, then on the fallback order. A
backend that can't run at all (`AgentUnavailable`: no credentials, rejected, over
quota) passes the request on; any other failure is the run's own and is raised.
Every run that ran, failed or not, goes into the cost ledger when there is one.
"""

from __future__ import annotations

import logging

from sf.agents.base import (
    AgentBackend,
    AgentError,
    AgentRequest,
    AgentResult,
    AgentUnavailable,
)
from sf.agents.ledger import Ledger
from sf.models.config import AgentRole, Backend
from sf.sandbox import Sandbox

log = logging.getLogger(__name__)


def parse_routes(text: str) -> dict[AgentRole, list[Backend]]:
    """`code_reviewer=codex, plan_critic=codex+claude` → routes (`+` lists several)."""
    routes: dict[AgentRole, list[Backend]] = {}
    for part in filter(None, (p.strip() for p in text.split(","))):
        role, sep, backends = part.partition("=")
        if not sep:
            raise ValueError(f"{part!r}: expected role=backend")
        routes[AgentRole(role.strip())] = [Backend(b.strip()) for b in backends.split("+")]
    return routes


class RoutingBackend:
    """Looks like one backend to the pipelines."""

    name = Backend.CLAUDE  # the default; each result names the backend that ran

    def __init__(
        self,
        backends: dict[Backend, AgentBackend],
        *,
        sandbox: Sandbox,
        routes: dict[AgentRole, list[Backend]] | None = None,
        fallback: list[Backend] | None = None,
        ledger: Ledger | None = None,
    ) -> None:
        if not backends:
            raise ValueError("no agent backends")
        self.backends = backends
        self.sandbox = sandbox
        self.routes = routes or {}
        self.fallback = fallback or [Backend.CLAUDE]
        self.ledger = ledger

    def order(self, role: AgentRole) -> list[Backend]:
        wanted = [*self.routes.get(role, []), *self.fallback]
        return [b for b in dict.fromkeys(wanted) if b in self.backends]

    async def run(self, request: AgentRequest) -> AgentResult:
        order = self.order(request.role)
        if not order:
            raise AgentUnavailable(f"no backend available for {request.role}")
        reasons = []
        for backend in order:
            try:
                result = await self.backends[backend].run(request)
            except AgentUnavailable as exc:
                log.warning("%s on %s unavailable, trying the next: %s", request.role, backend, exc)
                reasons.append(f"{backend}: {exc}")
                if exc.usage and (exc.usage.input_tokens or exc.usage.cost_usd):  # it ran
                    await self._record(request, backend, exc)
                continue
            except AgentError as exc:
                await self._record(request, backend, exc)
                raise
            await self._record(request, backend, result)
            return result
        raise AgentUnavailable(f"every backend failed for {request.role}: {'; '.join(reasons)}")

    async def _record(
        self, request: AgentRequest, backend: Backend, outcome: AgentResult | AgentError
    ) -> None:
        if self.ledger is None:
            return
        try:
            if isinstance(outcome, AgentError):
                transcript = outcome.transcript
                await self.ledger.record(
                    request, backend.value, outcome.usage, error=str(outcome)[:2000],
                    transcript=str(transcript) if transcript else None,
                )  # fmt: skip
            else:
                transcript = outcome.transcript_path
                await self.ledger.record(
                    request, backend.value, outcome.usage,
                    transcript=str(transcript) if transcript else None,
                )  # fmt: skip
        except Exception:  # the ledger must never fail the run
            log.exception("could not record the %s run in the cost ledger", request.role)
