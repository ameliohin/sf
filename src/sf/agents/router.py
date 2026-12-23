"""Per-role backend routing with fallback (ARCHITECTURE.md §9.1).

Each role runs on its routes in order (a backend, a model and a budget per run, from the
factory settings: 5.6), then on the fallback. A
backend that can't run at all (`AgentUnavailable`: no credentials, rejected, over
quota) passes the request on; any other failure is the run's own and is raised.
Every run that ran, failed or not, goes into the cost ledger when there is one.
"""

from __future__ import annotations

import logging
from collections.abc import Callable

from sf.agents.base import (
    AgentBackend,
    AgentError,
    AgentRequest,
    AgentResult,
    AgentUnavailable,
)
from sf.agents.ledger import Ledger
from sf.factory_settings import Route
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


def _default_model(backend: AgentBackend, role: AgentRole) -> str | None:
    """What the backend runs when the route names no model, for the ledger."""
    default = getattr(backend, "default_model", None)
    model = default(role) if callable(default) else None
    return str(model) if model else None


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
        plan: Callable[[AgentRole, str], list[Route]] | None = None,
        ledger: Ledger | None = None,
    ) -> None:
        """`plan(role, repo)`: the routes in force (the factory settings). Without it,
        `routes` and `fallback` name backends, each with its default model."""
        if not backends:
            raise ValueError("no agent backends")
        self.backends = backends
        self.sandbox = sandbox
        self.routes = routes or {}
        self.fallback = fallback or [Backend.CLAUDE]
        self.plan = plan
        self.ledger = ledger

    def steps(self, role: AgentRole, repo: str = "") -> list[Route]:
        """The routes a run tries in turn, without backends this factory doesn't offer."""
        if self.plan is not None:
            wanted = self.plan(role, repo)
        else:
            wanted = [Route(backend=b) for b in [*self.routes.get(role, []), *self.fallback]]
        return [r for r in dict.fromkeys(wanted) if r.backend in self.backends]

    def order(self, role: AgentRole, repo: str = "") -> list[Backend]:
        return list(dict.fromkeys(r.backend for r in self.steps(role, repo)))

    async def run(self, request: AgentRequest) -> AgentResult:
        steps = self.steps(request.role, request.repo)
        if not steps:
            raise AgentUnavailable(f"no backend available for {request.role}")
        reasons = []
        for step in steps:
            backend = step.backend
            routed = request.model_copy(update={
                "model": step.model,
                "budget_usd": step.budget_usd or request.budget_usd,
            })  # fmt: skip
            model = step.model or _default_model(self.backends[backend], request.role)
            try:
                result = await self.backends[backend].run(routed)
            except AgentUnavailable as exc:
                log.warning("%s on %s unavailable, trying the next: %s", request.role,
                            step.label(), exc)  # fmt: skip
                reasons.append(f"{backend}: {exc}")
                if exc.usage and (exc.usage.input_tokens or exc.usage.cost_usd):  # it ran
                    await self._record(request, backend, model, exc)
                continue
            except AgentError as exc:
                await self._record(request, backend, model, exc)
                raise
            await self._record(request, backend, model, result)
            return result
        raise AgentUnavailable(f"every backend failed for {request.role}: {'; '.join(reasons)}")

    async def _record(
        self,
        request: AgentRequest,
        backend: Backend,
        model: str | None,
        outcome: AgentResult | AgentError,
    ) -> None:
        if self.ledger is None:
            return
        usage = outcome.usage
        model = (usage.model if usage else None) or model  # what ran, if the backend says
        try:
            if isinstance(outcome, AgentError):
                transcript = outcome.transcript
                await self.ledger.record(
                    request, backend.value, outcome.usage, error=str(outcome)[:2000],
                    transcript=str(transcript) if transcript else None, model=model,
                )  # fmt: skip
            else:
                transcript = outcome.transcript_path
                await self.ledger.record(
                    request, backend.value, outcome.usage,
                    transcript=str(transcript) if transcript else None, model=model,
                )  # fmt: skip
        except Exception:  # the ledger must never fail the run
            log.exception("could not record the %s run in the cost ledger", request.role)
