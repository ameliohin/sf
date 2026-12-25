"""Per-role backend routing with fallback (ARCHITECTURE.md §9.1).

Each role runs on its routes in order (a backend, a model and a budget per run, from the
factory settings: 5.6), then on the fallback. A
backend that can't run at all (`AgentUnavailable`: no credentials, rejected, over
quota) passes the request on; any other failure is the run's own and is raised.
Every run that ran, failed or not, goes into the cost ledger when there is one, and while
it runs it is listed in `running_agents` for the screens (5.3).
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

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

if TYPE_CHECKING:
    from sf.agents.runs import RunStore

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
        runs: RunStore | None = None,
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
        self.runs = runs

    def steps(self, role: AgentRole, repo: str = "") -> list[Route]:
        """The routes a run tries in turn, without backends this factory doesn't offer."""
        if self.plan is not None:
            wanted = self.plan(role, repo)
        else:
            wanted = [Route(backend=b) for b in [*self.routes.get(role, []), *self.fallback]]
        return [r for r in dict.fromkeys(wanted) if r.backend in self.backends]

    def cross_model(self, steps: list[Route], avoid: Backend | None) -> list[Route]:
        """Another backend than `avoid` first (a critic or reviewer on another model than
        the author's): the role's own routes on other backends, else any other backend
        this factory offers, with its default model. `avoid` stays as the last resort."""
        if avoid is None:
            return steps
        others = [r for r in steps if r.backend != avoid]
        if not others:
            spare = next((b for b in self.backends if b != avoid), None)
            others = [Route(backend=spare)] if spare else []
        return [*others, *(r for r in steps if r.backend == avoid)]

    def order(self, role: AgentRole, repo: str = "") -> list[Backend]:
        return list(dict.fromkeys(r.backend for r in self.steps(role, repo)))

    async def run(self, request: AgentRequest) -> AgentResult:
        steps = self.cross_model(self.steps(request.role, request.repo), request.avoid_backend)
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
            running = await self._started(routed, backend, model)
            if running is not None:
                routed = routed.model_copy(update={"started": self._attach(running)})
            try:
                result = await self.backends[backend].run(routed)
            except AgentUnavailable as exc:
                log.warning("%s on %s unavailable, trying the next: %s", request.role,
                            step.label(), exc)  # fmt: skip
                reasons.append(f"{backend}: {exc}")
                if exc.usage and (exc.usage.input_tokens or exc.usage.cost_usd):  # it ran
                    await self._record(request, backend, model, exc)
                await self._finished(running)
                continue
            except AgentError as exc:
                await self._record(request, backend, model, exc)
                await self._finished(running)
                raise
            except BaseException:
                await self._finished(running)
                raise
            await self._record(request, backend, model, result)
            await self._finished(running)
            return result
        raise AgentUnavailable(f"every backend failed for {request.role}: {'; '.join(reasons)}")

    async def _started(
        self, request: AgentRequest, backend: Backend, model: str | None
    ) -> int | None:
        if self.runs is None:
            return None
        try:
            return await self.runs.start(request, backend.value, model)
        except Exception:  # the screens must never fail the run
            log.exception("could not list the running %s run", request.role)
            return None

    def _attach(self, running: int) -> Callable[[Path], Any]:
        async def attach(path: Path) -> None:
            assert self.runs is not None
            try:
                await self.runs.attach(running, path)
            except Exception:
                log.exception("could not attach a transcript to a running run")

        return attach

    async def _finished(self, running: int | None) -> None:
        if self.runs is None or running is None:
            return
        try:
            await self.runs.finish(running)
        except Exception:
            log.exception("could not clear a finished run")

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
