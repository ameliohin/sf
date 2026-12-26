"""Factory settings in the database (ARCHITECTURE.md §9.1, roadmap 5.6).

The operational settings: which backend and model run each agent role, with what budget
per run, the fallback order, the coder limit, workers and the digest hour. Admins edit
them on the Settings page; every save is a version with its author, and `sf serve`
applies the newest at once (the table NOTIFYs like the others). A repo can override the
routes of some roles.

Where each kind of setting lives:
- operational: here, edited in the UI;
- governance (gates, roles, owners, limits, `main_protection`): the repo's `.factory/`,
  changed through the gate;
- bootstrap and secrets (database, App, ports, API keys): the environment.

A value set in the environment (`SF_WORKERS`, `SF_MAX_PARALLEL_TASKS`, `SF_DIGEST_HOUR`,
or `sf serve --workers`) pins it: the UI shows it read-only. The older routing variables
(`SF_AGENTS`, `SF_*_MODEL`, the per-run budgets) only seed the first version.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from sf.db import Pool
from sf.live import Changes
from sf.models.config import AgentRole, Backend
from sf.settings import Settings

log = logging.getLogger(__name__)

TABLE = "settings_versions"
FACTORY = ""  # the scope of the factory-wide version
MAX_ROUTES = 3  # backends a role tries in turn: the first runs, the rest are fallbacks

# What a run may spend when its route sets no budget: the pipelines' own limits.
DEFAULT_BUDGETS: dict[AgentRole, float] = {
    AgentRole.TRIAGE: 1.0,
    AgentRole.SPEC_WRITER: 2.0,
    AgentRole.SPEC_CRITIC: 1.0,
    AgentRole.DECOMPOSER: 2.0,
    AgentRole.PLAN_CRITIC: 1.0,
    AgentRole.CODER: 3.0,
    AgentRole.CODE_REVIEWER: 2.0,
    AgentRole.VERIFIER: 2.0,
    AgentRole.ROADMAP: 1.0,
}

# The roles the factory runs today; triage is planned (1.5).
ACTIVE_ROLES = (
    AgentRole.SPEC_WRITER, AgentRole.SPEC_CRITIC, AgentRole.DECOMPOSER, AgentRole.PLAN_CRITIC,
    AgentRole.CODER, AgentRole.CODE_REVIEWER, AgentRole.VERIFIER, AgentRole.ROADMAP,
)  # fmt: skip

# (author, the role that reviews its work): a reviewer should run on another backend.
REVIEW_PAIRS = (
    (AgentRole.SPEC_WRITER, AgentRole.SPEC_CRITIC),
    (AgentRole.DECOMPOSER, AgentRole.PLAN_CRITIC),
    (AgentRole.CODER, AgentRole.CODE_REVIEWER),
)

# Critics the router moves to another backend than the writer's when one is offered.
CROSS_MODEL = (AgentRole.SPEC_CRITIC, AgentRole.PLAN_CRITIC)

# Model names the backends' CLIs take: aliases or full ids, never anything a shell or a
# flag parser could read as more than one argument.
_MODEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/\[\]@-]{0,99}$")

# Claude's models: an alias runs the newest version of its family, a full name always the
# same version (`claude --help`). Codex lists its own (`codex_models`).
CLAUDE_LATEST = ("fable", "opus", "sonnet", "haiku")
CLAUDE_FIXED = ("claude-fable-5-2", "claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5")
OTHER = "*"  # the route's model is typed in, not picked

# Settings the environment can pin, and the variable that does.
PINNABLE = {
    "max_parallel_tasks": "SF_MAX_PARALLEL_TASKS",
    "workers": "SF_WORKERS",
    "digest_hour": "SF_DIGEST_HOUR",
}

# Environment variables that set routing before 5.6: they seed the first version only.
LEGACY = ("agents", "agent_fallback", "claude_model", "codex_model", "reviewer_model",
          "coder_budget_usd", "reviewer_budget_usd", "verifier_budget_usd")  # fmt: skip


class Route(BaseModel):
    """One way to run a role: a backend, its model (None: the backend's default) and the
    most a run may spend (None: the role's default)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    backend: Backend
    model: str | None = None
    budget_usd: float | None = Field(default=None, gt=0, le=100)

    @field_validator("model", mode="before")
    @classmethod
    def _model_name(cls, value: object) -> object:
        if isinstance(value, str):
            value = value.strip() or None
        if isinstance(value, str) and not _MODEL.match(value):
            raise ValueError(f"{value!r} isn't a model name")
        return value

    def label(self, *, budget: bool = True) -> str:
        text = f"{self.backend.value} · {self.model or 'default'}"
        if budget and self.budget_usd is not None:
            text += f" · ${self.budget_usd:.2f}"
        return text


Routes = dict[AgentRole, list[Route]]


def _drop_empty(value: object) -> object:
    if isinstance(value, dict):
        return {k: v for k, v in value.items() if v}
    return value


class RepoSettings(BaseModel):
    """A repo's overrides: the roles listed here run on these routes in this repo."""

    model_config = ConfigDict(extra="forbid")

    roles: Routes = Field(default_factory=dict)

    _empty = field_validator("roles", mode="before")(_drop_empty)

    @field_validator("roles")
    @classmethod
    def _at_most(cls, roles: Routes) -> Routes:
        for role, routes in roles.items():
            if len(routes) > MAX_ROUTES:
                raise ValueError(f"{role}: at most {MAX_ROUTES} routes")
        return roles


class FactorySettings(RepoSettings):
    """The whole factory's settings. A role with no routes of its own runs on the fallback;
    every role tries the fallback after its own routes."""

    fallback: list[Route] = Field(
        default_factory=lambda: [Route(backend=Backend.CLAUDE, model="sonnet")],
        min_length=1,
        max_length=MAX_ROUTES,
    )
    max_parallel_tasks: int = Field(default=1, ge=1, le=32)
    """Coder runs at the same time, across every repo."""
    workers: int = Field(default=2, ge=1, le=32)
    """Jobs the server works on at the same time."""
    digest_hour: int = Field(default=8, ge=0, le=23)
    """The local hour from which the daily digest goes out."""


def parse(scope: str, data: dict[str, Any]) -> FactorySettings | RepoSettings:
    return (FactorySettings if scope == FACTORY else RepoSettings).model_validate(data)


@dataclass(frozen=True)
class Snapshot:
    """The settings in force: the factory's newest version and each repo's."""

    factory: FactorySettings = field(default_factory=FactorySettings)
    repos: dict[str, RepoSettings] = field(default_factory=dict)
    version: int | None = None
    """The newest version id over every scope; None before the first save."""

    def own(self, role: AgentRole, repo: str | None = None) -> tuple[list[Route], str]:
        """The role's own routes and where they come from: `repo`, `factory` or
        `fallback` (no routes of its own: the fallback alone)."""
        if repo and (routes := self.repos.get(repo, RepoSettings()).roles.get(role)):
            return routes, "repo"
        if routes := self.factory.roles.get(role):
            return routes, "factory"
        return [], "fallback"

    def routes(self, role: AgentRole, repo: str | None = None) -> list[Route]:
        """What a run of `role` tries in turn: its own routes, then the fallback."""
        own, _ = self.own(role, repo)
        return list(dict.fromkeys([*own, *self.factory.fallback]))

    def pinned(self, pins: dict[str, int]) -> Snapshot:
        if not pins:
            return self
        return Snapshot(self.factory.model_copy(update=pins), self.repos, self.version)


def pins_from(settings: Settings, *, workers: int | None = None) -> dict[str, int]:
    """The settings the environment sets (and `sf serve --workers`): pinned."""
    pins = {name: getattr(settings, name) for name in PINNABLE if name in settings.model_fields_set}
    if workers:
        pins["workers"] = workers
    return pins


def from_environment(settings: Settings) -> FactorySettings:
    """The first version, from the variables that set routing before 5.6 (`SF_AGENTS`,
    `SF_AGENT_FALLBACK`, `SF_*_MODEL`, the per-run budgets) and the scalar settings."""
    from sf.agents.router import parse_routes  # the router imports this module

    given = settings.model_fields_set
    models = {Backend.CLAUDE: settings.claude_model, Backend.CODEX: settings.codex_model}
    names = {
        AgentRole.CODER: "coder_budget_usd",
        AgentRole.CODE_REVIEWER: "reviewer_budget_usd",
        AgentRole.VERIFIER: "verifier_budget_usd",
    }
    budgets = {role: getattr(settings, name) for role, name in names.items() if name in given}

    def route(backend: Backend, role: AgentRole | None) -> Route:
        model = models.get(backend)
        if role is AgentRole.CODE_REVIEWER and backend is Backend.CLAUDE:
            model = settings.reviewer_model or model
        return Route(backend=backend, model=model, budget_usd=budgets.get(role) if role else None)

    fallback = [Backend(b.strip()) for b in settings.agent_fallback.split(",") if b.strip()]
    routes = parse_routes(settings.agents)
    special = set(budgets) | ({AgentRole.CODE_REVIEWER} if settings.reviewer_model else set())
    for role in special - set(routes):  # a budget or model of its own: its own routes
        routes[role] = fallback
    return FactorySettings(
        roles={role: [route(b, role) for b in bs][:MAX_ROUTES] for role, bs in routes.items()},
        fallback=[route(b, None) for b in fallback][:MAX_ROUTES] or FactorySettings().fallback,
        max_parallel_tasks=settings.max_parallel_tasks,
        workers=settings.workers,
        digest_hour=settings.digest_hour,
    )


@dataclass(frozen=True)
class ModelChoice:
    value: str
    """`backend:model`; an empty model is the backend's default, `*` one typed in."""
    label: str


def codex_models(homes: list[Path]) -> list[str]:
    """The models Codex offers, from the list it caches in its home (`models_cache.json`,
    refreshed by Codex itself): the first home that has one. Hidden models are left out."""
    for home in homes:
        try:
            data = json.loads((home.expanduser() / "models_cache.json").read_text())
        except (OSError, ValueError):
            continue
        models = data.get("models") if isinstance(data, dict) else None
        slugs = [m["slug"] for m in models or []
                 if isinstance(m, dict) and isinstance(m.get("slug"), str)
                 and m.get("visibility", "list") == "list"]  # fmt: skip
        if slugs:
            return slugs
    return []


def model_choices(
    offered: list[Backend],
    *,
    claude_default: str = "sonnet",
    codex_homes: list[Path] | None = None,
    used: dict[Backend, list[str]] | None = None,
) -> list[tuple[str, list[ModelChoice]]]:
    """The page's choices for a route, grouped by backend: its default, its models (and any
    used before), and Other for a name typed in."""
    groups = []
    used = used or {}
    for backend in offered:
        if backend is Backend.CLAUDE:
            choices = [ModelChoice("claude:", f"Claude default ({claude_default})")]
            choices += [ModelChoice(f"claude:{m}", f"{m} (latest)") for m in CLAUDE_LATEST]
            known = [*CLAUDE_FIXED]
        elif backend is Backend.CODEX:
            choices = [ModelChoice("codex:", "Codex default")]
            known = codex_models(codex_homes or [])
        else:
            choices, known = [ModelChoice(f"{backend.value}:", f"{backend.value} default")], []
        seen = {c.value for c in choices}
        for m in [*known, *used.get(backend, [])]:
            if f"{backend.value}:{m}" not in seen:
                seen.add(f"{backend.value}:{m}")
                choices.append(ModelChoice(f"{backend.value}:{m}", m))
        name = backend.value.capitalize()
        choices.append(ModelChoice(f"{backend.value}:{OTHER}", f"Other {name} model…"))
        groups.append((name, choices))
    return groups


@dataclass(frozen=True)
class Issue:
    level: Literal["error", "warning"]
    message: str


BackendStatus = dict[Backend, str | None]
"""The backends this factory offers: None when ready, else why its runs fall through."""


def check(
    factory: FactorySettings,
    repos: dict[str, RepoSettings] | None = None,
    status: BackendStatus | None = None,
) -> list[Issue]:
    """What's wrong with these settings. Errors block a save; warnings are shown with it.
    `status` None: the backends aren't known here (`sf web` alone), so not checked."""
    issues: list[Issue] = []
    snapshot = Snapshot(factory, repos or {})
    if status is not None:
        if not any(r.backend in status for r in factory.fallback):
            issues.append(Issue("error", "the fallback has no backend this factory offers: "
                                f"{', '.join(b.value for b in status) or 'none'}"))  # fmt: skip
        used: dict[Backend, list[str]] = {}
        scopes: list[tuple[str, RepoSettings]] = [("", factory), *(repos or {}).items()]
        for scope, settings in scopes:
            where = f"{scope}: " if scope else ""
            for role, routes in settings.roles.items():
                for r in routes:
                    used.setdefault(r.backend, []).append(f"{where}{role.value}")
        for r in factory.fallback:
            used.setdefault(r.backend, []).append("fallback")
        for backend, places in used.items():
            if backend not in status:
                issues.append(Issue("warning", f"{backend.value} isn't offered by this factory "
                                    f"(used by {', '.join(places)}): those runs go to the next "
                                    "route"))  # fmt: skip
            elif reason := status[backend]:
                issues.append(Issue("warning", f"{backend.value}: {reason}. Until then its runs "
                                    "go to the next route"))  # fmt: skip
    for repo in [None, *(repos or {})]:
        for author, reviewer in REVIEW_PAIRS:
            if reviewer not in ACTIVE_ROLES:
                continue
            a, r = snapshot.routes(author, repo)[0], snapshot.routes(reviewer, repo)[0]
            spare = status is None or any(b != a.backend and not why for b, why in status.items())
            if reviewer in CROSS_MODEL and spare:
                continue  # the router runs a critic on another backend by itself
            if a.backend == r.backend:
                where = f" in {repo}" if repo else ""
                issues.append(Issue("warning", f"{reviewer.value} reviews {author.value}'s work "
                                    f"on the same backend ({a.backend.value}){where}: a second "
                                    "backend catches more"))  # fmt: skip
    return issues


def describe(before: FactorySettings | RepoSettings | None,
             after: FactorySettings | RepoSettings) -> list[str]:  # fmt: skip
    """What a version changed, one line per setting. The first version of a scope is
    compared with the defaults."""
    if before is None:
        lines = describe(type(after)(), after)
        return ["the defaults"] if lines == ["no change"] else lines
    lines = []

    def routes(rs: list[Route]) -> str:
        return " → ".join(r.label() for r in rs) or "fallback"

    for role in AgentRole:
        old, new = before.roles.get(role, []), after.roles.get(role, [])
        if old != new:
            lines.append(f"{role.value}: {routes(old)} ⇒ {routes(new)}")
    if isinstance(before, FactorySettings) and isinstance(after, FactorySettings):
        if before.fallback != after.fallback:
            lines.append(f"fallback: {routes(before.fallback)} ⇒ {routes(after.fallback)}")
        for name in PINNABLE:
            if (old := getattr(before, name)) != (new := getattr(after, name)):
                lines.append(f"{name.replace('_', ' ')}: {old} ⇒ {new}")
    return lines or ["no change"]


@dataclass(frozen=True)
class Version:
    id: int
    scope: str
    author: str
    note: str
    at: datetime
    changes: list[str]
    current: bool
    """The newest of its scope: the one in force."""


class SettingsStore:
    def __init__(self, pool: Pool) -> None:
        self.pool = pool

    async def snapshot(self) -> Snapshot:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                f"SELECT DISTINCT ON (scope) id, scope, data FROM {TABLE} ORDER BY scope, id DESC"
            )
            rows = await cur.fetchall()
        factory, repos = FactorySettings(), {}
        for row in rows:
            try:
                settings = parse(row["scope"], row["data"])
            except ValidationError as exc:  # saved by an older or newer sf: keep going
                log.error("settings version %s doesn't load: %s", row["id"], exc)
                continue
            if isinstance(settings, FactorySettings):
                factory = settings
            elif settings.roles:
                repos[row["scope"]] = settings
        return Snapshot(factory, repos, max((r["id"] for r in rows), default=None))

    async def save(
        self, scope: str, settings: FactorySettings | RepoSettings, *, author: str, note: str = ""
    ) -> int:
        data = settings.model_dump(mode="json", exclude_defaults=False)
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                f"INSERT INTO {TABLE} (scope, data, author, note) VALUES (%s, %s, %s, %s)"
                " RETURNING id",
                (scope, json.dumps(data), author, note),
            )
            row = await cur.fetchone()
        assert row is not None
        return int(row["id"])

    async def seed(self, settings: FactorySettings, *, note: str) -> int | None:
        """The first factory version, unless there is one already."""
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                f"INSERT INTO {TABLE} (scope, data, author, note)"
                " SELECT '', %s, 'sf', %s"
                f" WHERE NOT EXISTS (SELECT 1 FROM {TABLE} WHERE scope = '')"
                " RETURNING id",
                (json.dumps(settings.model_dump(mode="json")), note),
            )
            row = await cur.fetchone()
        return int(row["id"]) if row else None

    async def history(self, *, limit: int = 30) -> list[Version]:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT id, scope, data, author, note, at,"
                " lag(data) OVER (PARTITION BY scope ORDER BY id) AS before,"
                " id = max(id) OVER (PARTITION BY scope) AS current"
                f" FROM {TABLE} ORDER BY id DESC LIMIT %s",
                (limit,),
            )
            rows = await cur.fetchall()
        versions = []
        for row in rows:
            try:
                after = parse(row["scope"], row["data"])
                before = parse(row["scope"], row["before"]) if row["before"] else None
                changes = describe(before, after)
            except ValidationError:
                changes = ["(doesn't load)"]
            versions.append(Version(row["id"], row["scope"], row["author"], row["note"],
                                    row["at"], changes, row["current"]))  # fmt: skip
        return versions

    async def get(self, version: int) -> tuple[str, FactorySettings | RepoSettings] | None:
        """A version's scope and settings; None if there is no such version."""
        async with self.pool.connection() as conn:
            cur = await conn.execute(f"SELECT scope, data FROM {TABLE} WHERE id = %s", (version,))
            row = await cur.fetchone()
        return (row["scope"], parse(row["scope"], row["data"])) if row else None

    async def models_used(self) -> dict[Backend, list[str]]:
        """Models runs have used, newest first, to suggest on the page."""
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT backend, model FROM agent_runs WHERE model IS NOT NULL"
                " GROUP BY backend, model ORDER BY max(at) DESC LIMIT 50"
            )
            rows = await cur.fetchall()
        used: dict[Backend, list[str]] = {}
        for row in rows:
            if row["backend"] in Backend:
                used.setdefault(Backend(row["backend"]), []).append(row["model"])
        return used


class LiveSettings:
    """The settings in force in this process, refreshed when a new version is saved.
    Readers take `current` without awaiting: a run uses what was in force when it began."""

    def __init__(
        self,
        store: SettingsStore,
        *,
        pins: dict[str, int] | None = None,
        status: Callable[[], BackendStatus] | None = None,
        claude_default: str = "sonnet",
        codex_homes: list[Path] | None = None,
    ) -> None:
        """`claude_default`: what a Claude route with no model runs; `codex_homes`: where
        to read the models Codex offers (the factory's own login first)."""
        self.store = store
        self.pins = pins or {}
        self.status = status
        self.claude_default = claude_default
        self.codex_homes = codex_homes or []
        self._snapshot = Snapshot().pinned(self.pins)

    @property
    def current(self) -> Snapshot:
        return self._snapshot

    async def refresh(self) -> Snapshot:
        self._snapshot = (await self.store.snapshot()).pinned(self.pins)
        return self._snapshot

    async def start(self, settings: Settings) -> Snapshot:
        """Seeds the first version from the environment if there is none, then loads."""
        given = [f"SF_{n.upper()}" for n in LEGACY if n in settings.model_fields_set]
        note = ("from the environment: " + ", ".join(given)) if given else "the defaults"
        if await self.store.seed(from_environment(settings), note=note) is not None:
            log.info("factory settings: first version, %s", note)
        elif given:
            log.warning("%s no longer set routing: the Settings page does (roadmap 5.6); "
                        "remove them from the environment", ", ".join(given))  # fmt: skip
        return await self.refresh()

    def routes(self, role: AgentRole, repo: str | None = None) -> list[Route]:
        return self._snapshot.routes(role, repo or None)

    async def follow(
        self,
        changes: Changes,
        stop: asyncio.Event,
        *,
        on_change: Callable[[Snapshot, Snapshot], Awaitable[None]] | None = None,
    ) -> None:
        """Reload on every new version until `stop`; `on_change(before, now)` after."""
        async with changes.subscribe() as updates:
            while not stop.is_set():
                table = await updates.get()
                if table == "":
                    return
                if table not in (TABLE, "*"):
                    continue
                before = self._snapshot
                try:
                    now = await self.refresh()
                    if now.version == before.version:
                        continue
                    log.info("factory settings: version %s in force", now.version)
                    if on_change is not None:
                        await on_change(before, now)
                except Exception:
                    log.exception("could not apply the factory settings")

    @classmethod
    def fixed(cls, factory: FactorySettings | None = None) -> Self:
        """Settings that never change: for tests and one-off commands."""
        live = cls(SettingsStore(None))  # type: ignore[arg-type]
        live._snapshot = Snapshot(factory or FactorySettings())
        return live
