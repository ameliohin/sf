"""The factory UI (ARCHITECTURE.md §8.7): FastAPI with server-rendered Jinja pages.

Accounts, login and sessions (roadmap 3.1); features created here (3.2); the inbox, the
board and the feature page with its actions and conversation (3.3); the spec, plan and
task review screens, where people comment, edit, request changes and approve (3.4-3.6).
Every state-changing route takes the CSRF token and checks it with `check_csrf`. Routes
never change a feature's state themselves: they enqueue the job that does, so the
orchestrator stays the only writer of transitions (§8.7). Comments and decisions are
written directly: they are records, not transitions, and the gate job reads them.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import functools
import hashlib
import logging
import re
import socket
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, NamedTuple
from urllib.parse import quote, urlsplit

import uvicorn
import yaml
from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markdown_it import MarkdownIt
from markupsafe import Markup
from pydantic import ValidationError

from sf.accounts import Session, SessionStore, TeamStore, User, UserStore
from sf.agents.ledger import Ledger, spending_report
from sf.agents.runs import Run, RunStore, transcript_file
from sf.agents.transcript import read as read_transcript
from sf.agents.transcript import redact
from sf.backup import BackupLog
from sf.db import Pool
from sf.factory_settings import (
    ACTIVE_ROLES,
    DEFAULT_BUDGETS,
    FACTORY,
    MAX_ROUTES,
    OTHER,
    PINNABLE,
    FactorySettings,
    LiveSettings,
    RepoSettings,
    SettingsStore,
    Snapshot,
    check,
    model_choices,
    parse,
)
from sf.gate.store import (
    ApprovalStore,
    Item,
    MergeLog,
    SnapshotStore,
    ThreadStore,
    content_hash,
)
from sf.gate.watch import ForeignCommitStore, StatusStore
from sf.jobs.queue import JobQueue
from sf.live import Changes
from sf.metrics import duration as span
from sf.metrics import product_report
from sf.models.config import AgentRole, Backend
from sf.models.plan import TaskPlan
from sf.models.spec import Spec, SpecParseError, parse_spec
from sf.orchestrator import steps as stepping
from sf.orchestrator import waiting
from sf.orchestrator.feature import (
    PLANNING,
    TERMINAL,
    Feature,
    FeatureState,
    FeatureStore,
    TransitionConflict,
)
from sf.orchestrator.inbox import Inbox, needs_people, pull_url
from sf.orchestrator.notes import NoteStore
from sf.orchestrator.notify import NotificationStore
from sf.orchestrator.policy import base_hash, open_policy_pull
from sf.orchestrator.pulls import Pull, PullStore
from sf.orchestrator.steps import Step, Steps
from sf.orchestrator.tasks import BUSY, TaskState, TaskStore
from sf.passkeys import PasskeyError, Passkeys, PasskeyStore, parse_credential
from sf.pipelines.delivery.verifier import VerificationStore, followups
from sf.pipelines.planning.critic import CritiqueStore
from sf.pipelines.planning.decomposer import PlanDraftStore
from sf.pipelines.planning.plan_md import PlanParseError, parse_plan
from sf.pipelines.planning.spec_writer import SpecDraftStore
from sf.policy import POLICY_PATH
from sf.policy import editor as policy_editor
from sf.repo.paths import allowed
from sf.repos import DisabledRepos
from sf.roadmap import RoadmapFlow, RoadmapStore
from sf.roadmap import preview as roadmap_preview
from sf.telegram import TelegramStore
from sf.web.review import (
    anchors,
    coverage,
    doc_diff,
    patch_lines,
    plan_changes,
    plan_graph,
    render_document,
    slug,
)
from sf.web.security import (
    CSRF_COOKIE,
    LoginThrottle,
    check_csrf,
    new_csrf_token,
    safe_next,
    security_headers,
)
from sf.web.timeline import spent, task_timeline

log = logging.getLogger(__name__)

HERE = Path(__file__).parent
SESSION_COOKIE = "sf_session"


class LoginRequired(Exception):
    pass


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else ""


# Notes carry agent output: raw HTML stays escaped, and unsafe link schemes are dropped.
_MD = MarkdownIt("commonmark", {"html": False, "linkify": False}).enable("table")


def render_markdown(text: str) -> Markup:
    return Markup(_MD.render(text or ""))  # html=False above: the output is escaped


def render_markdown_inline(text: str) -> Markup:
    """One line of Markdown (code spans, emphasis) without the paragraph around it."""
    return Markup(_MD.renderInline(text or ""))


S = FeatureState
ACTION_LABELS = {
    "start": "Start planning", "pause": "Pause", "resume": "Resume", "retry": "Retry",
    "replan": "Re-plan", "spec_change": "Change the spec", "cancel": "Cancel feature",
    "split": "Split", "start_when_ready": "Start when ready", "stop_waiting": "Don't wait",
}  # fmt: skip
WAIT_ACTIONS = frozenset({"start_when_ready", "stop_waiting"})
"""Done at once, with no job: whether a draft waits for its needs (§5.9)."""
NEEDS_REASON = frozenset({"replan", "spec_change"})
"""Actions that ask why: the reason goes to the agent that acts on it."""


def actions(feature: Feature, unmet: Sequence[Feature] = ()) -> list[str]:
    """What people can do with a feature in its current state (§3.1, the Feature screen).
    `unmet`: the features it needs that aren't delivered yet (§5.9)."""
    state, out = feature.state, []
    if state == S.DRAFT and feature.starts_when_ready_by:
        out += ["start", "stop_waiting"]
    elif state == S.DRAFT and unmet:
        out += ["start_when_ready", "start"]
    elif state == S.DRAFT or state in TERMINAL:
        out.append("start")
    if state not in TERMINAL and state != S.DRAFT:
        out.append("resume" if feature.paused_at else "pause")
    if state == S.BLOCKED_HUMAN:
        out.append("retry")
    if state in (S.IN_DELIVERY, S.VERIFYING) or feature.blocked_from == S.VERIFYING:
        out.append("replan")
    if state == S.IN_DELIVERY:
        out.append("spec_change")
    if state not in TERMINAL:
        out.append("cancel")
    return out


def start_label(feature: Feature, unmet: Sequence[Feature]) -> dict[str, str]:
    """A draft that waits for its needs starts *now*, or *anyway* (§5.9)."""
    if feature.state != S.DRAFT or not unmet:
        return {}
    return {"start": "Start now" if feature.starts_when_ready_by else "Start anyway"}


def waiting_for_answer(feature: Feature) -> bool:
    return feature.state in (S.NEEDS_INFO, S.BLOCKED_HUMAN)


BOARD_COLUMNS: list[tuple[str, set[FeatureState]]] = [
    ("Draft", {S.DRAFT}),
    ("Spec", {S.TRIAGE, S.NEEDS_INFO, S.SPEC_DRAFTING, S.SPEC_REVIEW, S.SPEC_APPROVAL}),
    ("Plan", {S.DECOMPOSING, S.PLAN_REVIEW, S.PLAN_APPROVAL}),
    ("Delivery", {S.IN_DELIVERY}),
    ("Verifying", {S.VERIFYING}),
    ("Done", {S.DONE}),
]


def board(features: list[Feature], *, done_limit: int = 10) -> list[tuple[str, list[Feature]]]:
    """Features by phase. A blocked feature stays in the column it stopped in, marked;
    cancelled features are left out; only the latest finished ones are shown."""
    columns: list[tuple[str, list[Feature]]] = [(name, []) for name, _ in BOARD_COLUMNS]
    for f in features:
        state = f.blocked_from or f.state
        for (_, states), (_, items) in zip(BOARD_COLUMNS, columns, strict=True):
            if state in states:
                items.append(f)
    done = columns[-1][1]
    del done[done_limit:]
    return columns


SPENDING_PERIODS = {"7": "7 days", "30": "30 days", "90": "90 days", "0": "Everything"}
"""The spending report's periods, by the `days` query value (0: since the ledger began)."""

IN_FLIGHT_ACTIONS = frozenset({"replan", "spec_change"})
"""Actions refused while a task is in flight: a plan can't change under a coder or review."""


def splittable(task: object, feature: Feature) -> bool:
    """A stuck task can be split into smaller ones by a re-plan (§5.5)."""
    return getattr(task, "state", None) == TaskState.BLOCKED_HUMAN and (
        feature.state == S.IN_DELIVERY
    )


class TaskLine(NamedTuple):
    """A task as the board shows it: one coloured line in its feature's tile."""

    key: str
    title: str
    state: str
    """A task state, or `planned`: in a plan that is still being reviewed."""
    step: Step | None = None
    task: Any = None  # the task, once delivery has it

    @property
    def label(self) -> str:
        return TASK_LEGEND.get(self.state, self.state.replace("_", " "))


TASK_LEGEND = {
    "planned": "planned", "blocked": "waiting on others", "ready": "ready",
    "in_progress": "coding", "in_review": "in review", "blocked_human": "needs you",
    "spec_change_requested": "needs you", "awaiting_approval": "needs you",
    "merged": "merged", "deployed": "deployed",
}  # fmt: skip
"""Task line colours on the board, by state, and what each means."""

BOARD_LEGEND = [
    (state, label)
    for state, label in TASK_LEGEND.items()
    if state not in ("spec_change_requested", "awaiting_approval")
]
PLAN_STATES = frozenset({S.PLAN_REVIEW, S.PLAN_APPROVAL})


def task_lines(
    tasks: list[Any], plan: TaskPlan | None = None, steps: Steps | None = None
) -> list[TaskLine]:
    """A feature's tasks for its board tile and its page, in key order: the ones delivery
    knows, in their state, and the plan's others as `planned` (a plan in review, or one
    just approved whose tasks aren't created yet), so the list keeps its rows when they
    are. Cancelled tasks are left out."""
    known = {t.key for t in tasks}
    lines = [TaskLine(t.key, t.title, line_state(t), steps.task(t) if steps else None, t)
             for t in tasks if t.state != TaskState.CANCELLED]  # fmt: skip
    lines += [TaskLine(p.key, p.title, "planned") for p in (plan.active_tasks if plan else [])
              if p.key not in known]  # fmt: skip
    return sorted(lines, key=lambda t: int(t.key.removeprefix("T")))


STEP_ORDER = {"you": 0, "stuck": 1, "interrupted": 2, "running": 3, "queued": 4, "waiting": 5}


def tile_step(feature_step: Step | None, lines: list[TaskLine]) -> Step | None:
    """One line for a board tile: the feature's own step, else its most pressing task's."""
    if feature_step is not None:
        return feature_step
    found = [(t.key, t.step) for t in lines if t.step is not None]
    if not found:
        return None
    key, step = min(found, key=lambda f: STEP_ORDER.get(f[1].kind, 9))
    return dataclasses.replace(step, text=f"{key}: {step.text}")


_MENTIONED = re.compile(r"`([^`\s]+/[^`\s/]+\.[A-Za-z0-9]+)`")


def repo_globs(text: str, *, limit: int = 20) -> list[str]:
    """Paths or globs a person typed, one per line: relative to the repo root."""
    out: list[str] = []
    for line in text.replace(",", "\n").splitlines():
        g = line.strip().strip("`").strip()
        if not g:
            continue
        if g.startswith(("/", "~")) or "\\" in g or ".." in g.split("/") or len(g) > 200:
            raise ValueError(f"`{g}` isn't a path in the repo: write it from the repo root")
        if g.strip("/*") in ("", "."):
            raise ValueError(f"`{g}` would allow every file: name the files or folders")
        if g not in out:
            out.append(g)
    if not out:
        raise ValueError("name at least one file or folder")
    if len(out) > limit:
        raise ValueError(f"at most {limit} paths at a time")
    return out


def mentioned_files(text: str, touches: Sequence[str] = ()) -> list[str]:
    """Files the coder named in its note (`dir/file.ext`) that its paths don't allow."""
    out: list[str] = []
    for path in _MENTIONED.findall(text or ""):
        if path not in out and not allowed(path, touches):
            out.append(path)
    return out


def shows_plan(feature: Feature, tasks: list[Any]) -> bool:
    """Whether a feature's task list takes rows from its plan draft: in plan review, or
    approved before its tasks are created (the second between the merge and the tasks)."""
    revision = (feature.data.get("plan_approved") or {}).get("revision")
    applied = not tasks or (revision and all(t.plan_revision < revision for t in tasks))
    return bool((feature.data.get("plan_draft") or {}).get("id")) and bool(
        feature.state in PLAN_STATES or feature.blocked_from in PLAN_STATES
        or (feature.state == S.IN_DELIVERY and applied)
    )  # fmt: skip


def line_state(task: Any) -> str:
    """A task's colour: in review, it needs a person once its gate waits on one (the
    reviewer agent approved, or can't decide alone) rather than on the agent or CI."""
    if task.state == TaskState.IN_REVIEW and needs_people(task.data.get("gate")):
        return "awaiting_approval"
    return task.state.value


def when(dt: datetime | str | None) -> Markup:
    """A time for a page: UTC, marked, in a `<time>` the browser shows in the viewer's own
    time zone (static/time.js). Without the script, it reads as UTC. Takes ISO text too
    (times kept in a row's JSON)."""
    if isinstance(dt, str):
        try:
            dt = datetime.fromisoformat(dt)
        except ValueError:
            return Markup("")
    if dt is None:
        return Markup("")
    utc = (dt if dt.tzinfo else dt.replace(tzinfo=UTC)).astimezone(UTC)
    return Markup('<time class="when" datetime="{}">{} UTC</time>').format(
        utc.isoformat(timespec="seconds").replace("+00:00", "Z"), utc.strftime("%Y-%m-%d %H:%M")
    )


def server_time(dt: datetime | None) -> str:
    """A time where no browser can say its zone (the PDFs): the server's, named."""
    if dt is None:
        return ""
    return (dt if dt.tzinfo else dt.replace(tzinfo=UTC)).astimezone().strftime("%Y-%m-%d %H:%M %Z")


def static_url(path: str) -> str:
    """A static file's URL with its content hash, so browsers fetch it again when it
    changes instead of using a stale cached copy. Re-hashed when the file changes."""
    file = HERE / "static" / path
    return f"/static/{path}?v={_digest(file, file.stat().st_mtime_ns)}"


def assets_version() -> str:
    """One hash over every static file: an open page whose version differs after an
    in-place reload is from an older release, and reloads in full (`release.js`)."""
    files = sorted(f for f in (HERE / "static").rglob("*") if f.is_file())
    joined = "".join(_digest(f, f.stat().st_mtime_ns) for f in files)
    return hashlib.sha256(joined.encode()).hexdigest()[:10]


@functools.cache
def _digest(file: Path, mtime_ns: int) -> str:
    return hashlib.sha256(file.read_bytes()).hexdigest()[:10]


def spec_problems(tasks: list[Any]) -> str | None:
    """The reason for one spec change that settles every problem the coder reported on
    the tasks waiting for it (§5.5), or None when no task waits."""
    waiting = [
        t for t in tasks
        if t.state == TaskState.SPEC_CHANGE_REQUESTED and t.data.get("spec_problem")
    ]  # fmt: skip
    if not waiting:
        return None
    lines = ["The coder found problems with the spec:", ""]
    for t in waiting:
        problem = " ".join(str(t.data["spec_problem"]).split())
        lines.append(f"- {t.key} ({t.title}): {problem}")
    lines += ["", "Change the spec so these tasks can be done as written."]
    return "\n".join(lines)


def task_retryable(task: object) -> bool:
    state = getattr(task, "state", None)
    data = getattr(task, "data", {}) or {}
    return state in (TaskState.BLOCKED_HUMAN, TaskState.SPEC_CHANGE_REQUESTED) or bool(
        state == TaskState.IN_REVIEW and data.get("stalled")
    )


CodeForm = dict[str, Any]
"""The fields of a code review screen's forms (comment, resolve, decide)."""


def code_form(
    body: Annotated[str, Form()] = "", anchor: Annotated[str, Form()] = "",
    parent: Annotated[int | None, Form()] = None, thread: Annotated[int, Form()] = 0,
    reopen: Annotated[str, Form()] = "", verdict: Annotated[str, Form()] = "",
    subject: Annotated[str, Form()] = "",
) -> CodeForm:  # fmt: skip
    return {"body": body, "anchor": anchor, "parent": parent, "thread": thread,
            "reopen": reopen, "verdict": verdict, "subject": subject}  # fmt: skip


def _parse_plan_or_none(markdown: str) -> TaskPlan | None:
    try:
        return parse_plan(markdown)
    except PlanParseError:
        return None


def _parse_spec_or_none(markdown: str) -> Spec | None:
    try:
        return parse_spec(markdown)
    except SpecParseError:
        return None


RUN_NAME = re.compile(r"[a-z_]+(?:-codex)?-[0-9a-f]{6,32}")
DOC_ROLES = {"spec": ("spec_writer", "spec_critic"), "plan": ("decomposer", "plan_critic")}
STEP_KINDS = {
    "start": "Start", "message": "Said", "thinking": "Thought", "command": "Ran",
    "read": "Read", "edit": "Edited", "search": "Searched", "tool": "Tool",
    "output": "Answer", "result": "End", "error": "Error",
}  # fmt: skip


class PdfUnavailable(RuntimeError):
    pass


def _no_fetch(url: str, *args: Any, **kwargs: Any) -> Any:
    """PDFs are made from the document alone: no image or stylesheet is fetched."""
    raise ValueError(f"not fetched: {url[:80]}")


def to_pdf(html: str) -> bytes:
    """HTML to PDF with WeasyPrint (it needs Pango on the machine)."""
    try:
        from weasyprint import HTML
    except (ImportError, OSError) as exc:
        raise PdfUnavailable(
            "PDF export needs WeasyPrint and its system libraries (Pango) on the factory's "
            f"machine: {exc}"
        ) from None
    return HTML(string=html, url_fetcher=_no_fetch).write_pdf() or b""


def duration(seconds: float) -> str:
    s = round(seconds or 0)
    if s < 60:
        return f"{s} s"
    if s < 3600:
        return f"{s // 60} min {s % 60} s"
    return f"{s // 3600} h {s % 3600 // 60} min"


FileReader = Callable[[str, str, str], Awaitable[str | None]]
"""(repo, path, ref) → the file's text, or None if it isn't there: GitHub, read only."""


def create_app(
    pool: Pool,
    *,
    repos: Callable[[], list[str]] | Sequence[str] = (),
    secure_cookies: bool = False,
    session_ttl: timedelta = timedelta(days=30),
    throttle: LoginThrottle | None = None,
    changes: Changes | None = None,
    heartbeat_s: float = 25,
    public_url: str | None = None,
    live: LiveSettings | None = None,
    runs_dir: Path | None = None,
    transcript_days: int = 90,
    installed: Callable[[], list[str]] | None = None,
    read_file: FileReader | None = None,
) -> FastAPI:
    """The factory UI. `repos` are the repos new features can be created in: the ones
    `sf serve` serves now (a callable, since the set changes while it runs). `installed`
    adds the ones the App covers that an admin turned off."""
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    fixed = list(repos) if not callable(repos) else []
    served: Callable[[], list[str]] = repos if callable(repos) else (lambda: fixed)
    disabled = DisabledRepos(pool)
    notifications = NotificationStore(pool)
    passkey_store = PasskeyStore(pool)
    passkeys = Passkeys(passkey_store, UserStore(pool))
    users = UserStore(pool)
    sessions = SessionStore(pool, ttl=session_ttl)
    features = FeatureStore(pool)
    tasks = TaskStore(pool)
    notes = NoteStore(pool)
    queue = JobQueue(pool)
    approvals, threads = ApprovalStore(pool), ThreadStore(pool)
    snapshots = SnapshotStore(pool)
    spec_drafts, plan_drafts = SpecDraftStore(pool), PlanDraftStore(pool)
    pulls, foreign, statuses = PullStore(pool), ForeignCommitStore(pool), StatusStore(pool)
    merges, backups, ledger = MergeLog(pool), BackupLog(pool), Ledger(pool)
    verifications = VerificationStore(pool)
    runs = RunStore(pool)
    critiques = CritiqueStore(pool)
    telegram = TelegramStore(pool)
    roadmaps = RoadmapStore(pool)
    roadmap_flow = RoadmapFlow(roadmaps, features, queue)  # the agent answers in a job
    live = live or LiveSettings(SettingsStore(pool))
    inbox = Inbox(features, tasks, notes, users, pulls=pulls, foreign=foreign,
                  statuses=statuses, backups=backups)  # fmt: skip
    throttle = throttle or LoginThrottle()
    templates = Jinja2Templates(directory=HERE / "templates")
    templates.env.filters["when"] = when
    templates.env.filters["server_time"] = server_time
    templates.env.filters["markdown"] = render_markdown
    templates.env.filters["markdown_inline"] = render_markdown_inline
    templates.env.filters["span"] = span
    templates.env.filters["anchor_id"] = slug
    templates.env.globals["task_retryable"] = task_retryable
    templates.env.globals["static"] = static_url
    templates.env.globals["assets_version"] = assets_version
    templates.env.globals["splittable"] = splittable
    templates.env.globals["planning_states"] = PLANNING
    templates.env.globals["action_labels"] = ACTION_LABELS
    templates.env.globals["needs_reason"] = NEEDS_REASON
    templates.env.globals["duration"] = duration
    templates.env.globals["kinds"] = STEP_KINDS
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    app.middleware("http")(security_headers)

    async def current(request: Request) -> Session | None:
        if not hasattr(request.state, "session"):
            token = request.cookies.get(SESSION_COOKIE, "")
            request.state.session = await sessions.get(token) if token else None
        return request.state.session

    async def require(request: Request) -> Session:
        session = await current(request)
        if session is None:
            raise LoginRequired
        return session

    @app.exception_handler(LoginRequired)
    async def to_login(request: Request, _exc: LoginRequired) -> Response:
        target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        url = f"/login?next={quote(target, safe='/')}"
        if request.headers.get("hx-request"):  # HTMX follows this header, not a 303
            return Response(status_code=401, headers={"HX-Redirect": url})
        return RedirectResponse(url, status_code=303)

    def page(
        request: Request, name: str, context: dict[str, Any], *, status_code: int = 200
    ) -> HTMLResponse:
        session: Session | None = getattr(request.state, "session", None)
        csrf = session.csrf_token if session else context.pop("_anon_csrf", "")
        return templates.TemplateResponse(
            request,
            name,
            {"session": session, "csrf_token": csrf, "nav": request.url.path, **context},
            status_code=status_code,
        )

    async def page_for(
        request: Request, session: Session, name: str, context: dict[str, Any]
    ) -> HTMLResponse:
        """A logged-in page: adds the inbox and notification badges to the navigation.
        Visiting a page reads the notifications that point to it."""
        await notifications.mark_visited(session.user.username, request.url.path)
        known = await known_repos()
        off = await disabled.names()
        badges = {"inbox_count": await inbox.count(session.user),
                  "unread": await notifications.unread(session.user.username),
                  "live": changes is not None, "repos": known, "multi": len(known) > 1,
                  "repo_filter": shown_repo(request, known), "path": request.url.path,
                  "can_create": any(r not in off for r in served()), "off_repos": off,
                  "budget_holds": await ledger.holds()}  # fmt: skip
        return page(request, name, {**badges, **context})

    async def known_repos() -> list[str]:
        """The repos served now or turned off, and those with features from before (§8.6)."""
        return sorted(set(served()) | set(installed() if installed else [])
                      | await features.repo_names())  # fmt: skip

    async def creatable() -> list[str]:
        """The served repos new features can go to: not one turned off (read here, so it
        holds before `sf serve` re-reads its repos)."""
        off = await disabled.names()
        return [r for r in served() if r not in off]

    def shown_repo(request: Request, known: list[str]) -> str | None:
        """`?repo=owner/name` narrows a list to one repo; anything else shows them all."""
        wanted = request.query_params.get("repo")
        return wanted if wanted in known else None

    async def repo_query(request: Request) -> str | None:
        return shown_repo(request, await known_repos())

    def anon_csrf(request: Request) -> str:
        return request.cookies.get(CSRF_COOKIE) or new_csrf_token()

    def with_anon_csrf(response: Response, token: str) -> Response:
        response.set_cookie(
            CSRF_COOKIE, token, httponly=True, samesite="strict", secure=secure_cookies,
            path="/login",
        )  # fmt: skip
        return response

    @app.get("/healthz", response_class=PlainTextResponse)
    async def healthz() -> str:
        return "ok"

    @app.get("/login", response_class=HTMLResponse)
    async def login_form(request: Request, next: str = "/") -> Response:
        if await current(request):
            return RedirectResponse(safe_next(next), status_code=303)
        token = anon_csrf(request)
        has_users = await users.count() > 0
        response = page(
            request,
            "login.html",
            {"_anon_csrf": token, "next": safe_next(next), "has_users": has_users},
        )
        return with_anon_csrf(response, token)

    @app.post("/login", response_class=HTMLResponse)
    async def login(
        request: Request,
        username: Annotated[str, Form()] = "",
        password: Annotated[str, Form()] = "",
        csrf_token: Annotated[str, Form()] = "",
        next: Annotated[str, Form()] = "/",
    ) -> Response:
        check_csrf(request, request.cookies.get(CSRF_COOKIE), csrf_token)
        ip = _client_ip(request)

        def again(message: str, status_code: int) -> Response:
            token = new_csrf_token()
            context = {
                "_anon_csrf": token,
                "next": safe_next(next),
                "has_users": True,
                "username": username,
                "error": message,
            }
            response = page(request, "login.html", context, status_code=status_code)
            return with_anon_csrf(response, token)

        if throttle.blocked(username, ip):
            log.warning("login throttled for %r from %s", username, ip)
            return again("Too many failed attempts. Try again in 15 minutes.", 429)
        user = await users.authenticate(username, password)
        if user is None:
            throttle.failure(username, ip)
            log.warning("failed login for %r from %s", username, ip)
            return again("Wrong username or password.", 400)
        throttle.success(username)
        return await logged_in(request, user, RedirectResponse(safe_next(next), status_code=303))

    async def logged_in(request: Request, user: User, response: Response) -> Response:
        """Starts a session for `user` on `response`."""
        ip = _client_ip(request)
        token = await sessions.create(user, user_agent=request.headers.get("user-agent", ""), ip=ip)
        response.set_cookie(
            SESSION_COOKIE, token, max_age=int(session_ttl.total_seconds()), httponly=True,
            samesite="lax", secure=secure_cookies, path="/",
        )  # fmt: skip
        response.delete_cookie(CSRF_COOKIE, path="/login")
        log.info("%s logged in from %s", user.username, ip)
        return response

    # ---- passkeys (3.1) ------------------------------------------------------------------

    def relying_party(request: Request) -> tuple[str, str]:
        """(rp_id, origin): the public URL's host when set, else the host the browser used."""
        if public_url:
            parts = urlsplit(public_url)
            return parts.hostname or "", f"{parts.scheme}://{parts.netloc}"
        return request.url.hostname or "", f"{request.url.scheme}://{request.url.netloc}"

    def json_error(exc: Exception, status_code: int = 400) -> JSONResponse:
        return JSONResponse({"error": str(exc)}, status_code=status_code)

    @app.post("/login/passkey/options")
    async def passkey_login_options(request: Request) -> Response:
        anon = request.cookies.get(CSRF_COOKIE)
        check_csrf(request, anon, None)
        rp_id, _ = relying_party(request)
        return Response(passkeys.authentication_options(f"login:{anon}", rp_id),
                        media_type="application/json")  # fmt: skip

    @app.post("/login/passkey")
    async def passkey_login(request: Request) -> Response:
        anon = request.cookies.get(CSRF_COOKIE)
        check_csrf(request, anon, None)
        ip = _client_ip(request)
        if throttle.blocked("passkey", ip):
            return json_error(PasskeyError("too many failed attempts: try again later"), 429)
        rp_id, origin = relying_party(request)
        try:
            credential, rest = parse_credential(await request.body())
            user = await passkeys.authenticate(f"login:{anon}", credential, rp_id=rp_id,
                                               origin=origin)  # fmt: skip
        except PasskeyError as exc:
            throttle.failure("passkey", ip)
            log.warning("failed passkey login from %s: %s", ip, exc)
            return json_error(exc)
        target = safe_next(str(rest.get("next") or "/"))
        return await logged_in(request, user, JSONResponse({"redirect": target}))

    @app.get("/account", response_class=HTMLResponse)
    async def account_page(request: Request) -> Response:
        session = await require(request)
        link = await telegram.get(session.user.username)
        context = {"passkeys": await passkey_store.for_user(session.user),
                   "added": request.query_params.get("added"),
                   "bot_name": await telegram.bot_name(), "telegram": link,
                   "telegram_code_valid": bool(link and link.code_until
                                               and link.code_until > datetime.now(UTC)),
                   "tested": request.query_params.get("tested")}  # fmt: skip
        return await page_for(request, session, "account.html", context)

    @app.post("/account/telegram/{op}")
    async def telegram_op(
        request: Request, op: str, csrf_token: Annotated[str, Form()] = ""
    ) -> Response:
        """Connect (a one-time code for the bot), disconnect, or send a test message."""
        session = await require(request)
        check_csrf(request, session.csrf_token, csrf_token)
        name = session.user.username
        if op == "connect":
            await telegram.new_code(name)
        elif op == "disconnect":
            await telegram.unlink(username=name)
            log.info("%s disconnected Telegram", name)
        elif op == "test":
            await queue.enqueue("telegram.test", {"username": name},
                                key=f"telegram.test:{name}:{int(time.time() // 10)}")  # fmt: skip
            return RedirectResponse("/account?tested=1#telegram", status_code=303)
        else:
            raise HTTPException(404)
        return RedirectResponse("/account#telegram", status_code=303)

    @app.post("/account/passkeys/options")
    async def passkey_options(request: Request) -> Response:
        session = await require(request)
        check_csrf(request, session.csrf_token, None)
        rp_id, _ = relying_party(request)
        options = await passkeys.registration_options(session.user, f"add:{session.csrf_token}",
                                                      rp_id)  # fmt: skip
        return Response(options, media_type="application/json")

    @app.post("/account/passkeys")
    async def add_passkey(request: Request) -> Response:
        session = await require(request)
        check_csrf(request, session.csrf_token, None)
        rp_id, origin = relying_party(request)
        try:
            credential, rest = parse_credential(await request.body())
            added = await passkeys.register(
                session.user, f"add:{session.csrf_token}", credential, rp_id=rp_id,
                origin=origin, name=str(rest.get("name") or ""),
            )  # fmt: skip
        except PasskeyError as exc:
            return json_error(exc)
        log.info("%s added passkey %r", session.user.username, added.name)
        return JSONResponse({"redirect": "/account?added=1"})

    @app.post("/account/passkeys/{id}/delete")
    async def delete_passkey(
        request: Request, id: int, csrf_token: Annotated[str, Form()] = ""
    ) -> Response:
        session = await require(request)
        check_csrf(request, session.csrf_token, csrf_token)
        if not await passkey_store.delete(session.user, id):
            raise HTTPException(404, "no such passkey")
        log.info("%s removed a passkey", session.user.username)
        return RedirectResponse("/account", status_code=303)

    @app.post("/logout")
    async def logout(request: Request, csrf_token: Annotated[str, Form()] = "") -> Response:
        session = await current(request)
        if session is not None:
            check_csrf(request, session.csrf_token, csrf_token)
            await sessions.delete(request.cookies.get(SESSION_COOKIE, ""))
        response = RedirectResponse("/login", status_code=303)
        response.delete_cookie(SESSION_COOKIE, path="/")
        return response

    @app.get("/", response_class=HTMLResponse)
    async def home(request: Request) -> Response:
        session = await require(request)
        items = await inbox.for_user(session.user)
        if wanted := await repo_query(request):
            items = [i for i in items if i.repo in (wanted, "")]
        context = {"items": items,
                   "digest": await notifications.latest_digest(session.user.username)}  # fmt: skip
        return await page_for(request, session, "inbox.html", context)

    @app.get("/events")
    async def events(request: Request) -> Response:
        """Live updates (§8.7): `change` events naming what changed, for `live.js`."""
        await require(request)
        if changes is None:
            return Response(status_code=204)  # EventSource stops reconnecting on 204
        hub = changes

        async def stream() -> AsyncIterator[str]:
            yield "retry: 5000\n\n"
            async with hub.subscribe() as updates:
                while True:
                    try:
                        table = await asyncio.wait_for(updates.get(), timeout=heartbeat_s)
                    except TimeoutError:
                        if await request.is_disconnected():
                            return
                        yield ": ping\n\n"
                        continue
                    if table == "":  # shutting down
                        return
                    yield f"event: change\ndata: {table}\n\n"

        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"X-Accel-Buffering": "no"})  # fmt: skip

    @app.get("/notifications", response_class=HTMLResponse)
    async def notifications_page(request: Request) -> Response:
        session = await require(request)
        context = {"notifications": await notifications.recent(session.user.username)}
        return await page_for(request, session, "notifications.html", context)

    @app.get("/notifications/{id}")
    async def open_notification(request: Request, id: int) -> Response:
        """Marks it read and goes where it points (only to a page of this site)."""
        session = await require(request)
        found = await notifications.get(session.user.username, id)
        if found is None:
            raise HTTPException(404, "no such notification")
        await notifications.mark_read(session.user.username, id)
        return RedirectResponse(safe_next(found.url), status_code=303)

    @app.post("/notifications/read")
    async def read_all(request: Request, csrf_token: Annotated[str, Form()] = "") -> Response:
        session = await require(request)
        check_csrf(request, session.csrf_token, csrf_token)
        await notifications.mark_read(session.user.username)
        return RedirectResponse("/notifications", status_code=303)

    async def shown_plan(feature: Feature, own: list[Any]) -> TaskPlan | None:
        """The plan draft a feature's task list takes rows from, if it shows one."""
        if not shows_plan(feature, own):
            return None
        return _parse_plan_or_none(
            (await plan_drafts.get(feature.data["plan_draft"]["id"])).markdown
        )

    @app.get("/activity", response_class=HTMLResponse)
    async def activity_page(request: Request) -> Response:
        """What the factory is doing now (7.8): each worker's job, the queue, the agents
        and sandbox commands running, and the jobs that failed lately."""
        session = await require(request)
        snap = await stepping.snapshot(pool)
        shown = await features.recent()
        steps = Steps(snap, shown, await tasks.in_states(None, set(TaskState)))
        quiet = [j for j in snap.jobs if j.kind in stepping.QUIET]
        lines = [stepping.describe(steps, j) for j in snap.jobs if j.kind not in stepping.QUIET]
        context = {
            "workers": live.current.factory.workers if live else None,
            "running": [ln for ln in lines if ln.job.status == "running"],
            "queued": [ln for ln in lines if ln.job.status == "queued"],
            "quiet": len(quiet),
            "agents": snap.runs,
            "checks": snap.checks,
            "failures": [(f, stepping.failure_line(steps, f))
                         for f in await stepping.failures(pool)],
            "now": snap.now,
        }  # fmt: skip
        return await page_for(request, session, "activity.html", context)

    @app.get("/board", response_class=HTMLResponse)
    async def board_page(request: Request) -> Response:
        session = await require(request)
        repo = await repo_query(request)
        shown = await features.recent(repo=repo)
        # Each tile lists its feature's tasks: delivered and in flight, or still planned.
        by_feature: dict[tuple[str, int], list[Any]] = {}
        for t in await tasks.in_states(repo, set(TaskState)):
            by_feature.setdefault((t.repo, t.feature), []).append(t)
        steps = Steps(await stepping.snapshot(pool), shown,
                      [t for ts in by_feature.values() for t in ts])  # fmt: skip
        lines: dict[tuple[str, int], list[TaskLine]] = {}
        tiles: dict[tuple[str, int], Step] = {}  # what each feature is doing now (7.1)
        for f in shown:
            own = by_feature.get((f.repo, f.number), [])
            plan = await shown_plan(f, own)
            if found := task_lines(own, plan, steps):
                lines[(f.repo, f.number)] = found
            if step := tile_step(steps.feature(f), found):
                tiles[(f.repo, f.number)] = step
        waits = {}  # drafts that start by themselves, and what they wait for (§5.9)
        for f in shown:
            if f.state == S.DRAFT and f.starts_when_ready_by:
                waits[(f.repo, f.number)] = [u.number for u in await waiting.unmet(features, f)]
        context = {"columns": board(shown), "task_lines": lines, "legend": BOARD_LEGEND,
                   "waits": waits, "tiles": tiles}  # fmt: skip
        return await page_for(request, session, "board.html", context)

    # ---- the roadmap (Phase 6) --------------------------------------------------------

    def roadmap_url(repo: str, error: str = "", anchor: str = "") -> str:
        query = f"?repo={quote(repo, safe='/')}" + (f"&error={quote(error)}" if error else "")
        return f"/roadmap{query}{anchor}"

    @app.get("/roadmap", response_class=HTMLResponse)
    async def roadmap_page(request: Request) -> Response:
        session = await require(request)
        names = await creatable()
        known = await known_repos()
        repo = shown_repo(request, known) or (names[0] if len(names) == 1 else None)
        context: dict[str, Any] = {"repo": repo, "choices": names,
                                   "error": request.query_params.get("error", "")}  # fmt: skip
        if repo is not None:
            version, roadmap = await roadmaps.current(repo)
            numbers = [f.feature for _, _, f in roadmap.numbered() if f.feature is not None]
            found = await features.by_numbers(numbers)
            waits = {}
            for n, f in found.items():
                if f.state == S.DRAFT and f.starts_when_ready_by:
                    waits[n] = [u.number for u in await waiting.unmet(features, f)]
            # Progress (7.9): each converted milestone's share delivered, and what each of
            # its features is doing now.
            progress = []
            for milestone in roadmap.milestones:
                mine = [found[f.feature] for f in milestone.features
                        if f.feature is not None and f.feature in found]  # fmt: skip
                progress.append({
                    "total": len(mine),
                    "delivered": sum(waiting.delivered(f) for f in mine),
                    "done": sum(f.state == S.DONE for f in mine),
                    "cancelled": sum(f.state == S.CANCELLED for f in mine),
                })  # fmt: skip
            own = [t for t in await tasks.in_states(repo, set(TaskState)) if t.feature in found]
            steps = Steps(await stepping.snapshot(pool), list(found.values()), own)
            nows = {}
            for n, f in found.items():
                lines = task_lines([t for t in own if t.feature == n], None, steps)
                if step := tile_step(steps.feature(f), lines):
                    nows[n] = step
            messages = await roadmaps.messages(repo)
            previews = {}
            for msg in messages:
                if msg.proposal is not None and msg.status == "open":
                    base = await roadmaps.at(repo, msg.base_version)
                    previews[msg.id] = roadmap_preview(base, msg.proposal)
            people = [m for m in messages if m.author is not None]
            answered = {m.id for m in messages if m.author is None}
            unanswered = bool(people) and not any(m.id > people[-1].id for m in messages
                                                  if m.id in answered)  # fmt: skip
            context |= {"version": version, "roadmap": roadmap, "refs": roadmap.refs(),
                        "found": found, "waits": waits, "messages": messages,
                        "progress": progress, "nows": nows,
                        "previews": previews,
                        "waiting": unanswered, "next": roadmap.next_to_convert(),
                        "history": await roadmaps.history(repo, limit=10),
                        "runs": await runs.for_role(repo, "roadmap"),
                        "can_edit": repo in names}  # fmt: skip
        return await page_for(request, session, "roadmap.html", context)

    async def roadmap_repo(repo: str) -> str:
        if repo not in await creatable():
            raise HTTPException(409, "SF isn't on for this repo")
        return repo

    @app.post("/roadmap/say")
    async def roadmap_say(
        request: Request,
        repo: Annotated[str, Form()] = "",
        body: Annotated[str, Form()] = "",
        csrf_token: Annotated[str, Form()] = "",
    ) -> Response:
        session = await require(request)
        check_csrf(request, session.csrf_token, csrf_token)
        repo = await roadmap_repo(repo)
        if not body.strip():
            return RedirectResponse(roadmap_url(repo, "Write a message first."), status_code=303)
        await roadmap_flow.say(repo, session.user.username, body)
        return RedirectResponse(roadmap_url(repo, anchor="#chat-end"), status_code=303)

    @app.post("/roadmap/{op}")
    async def roadmap_op(
        request: Request,
        op: str,
        repo: Annotated[str, Form()] = "",
        message: Annotated[int, Form()] = 0,
        milestone: Annotated[int, Form()] = 0,
        then: Annotated[str, Form()] = "draft",
        csrf_token: Annotated[str, Form()] = "",
    ) -> Response:
        session = await require(request)
        check_csrf(request, session.csrf_token, csrf_token)
        repo = await roadmap_repo(repo)
        user = session.user.username
        try:
            if op == "accept":
                await roadmap_flow.accept(repo, message, user)
            elif op == "reject":
                await roadmap_flow.reject(repo, message, user)
            elif op == "convert":
                await roadmap_flow.convert(repo, milestone, user, start=then == "start")
            else:
                raise HTTPException(404, "no such action")
        except ValueError as exc:
            return RedirectResponse(roadmap_url(repo, str(exc)), status_code=303)
        anchor = "#chat-end" if op in ("accept", "reject") else ""
        return RedirectResponse(roadmap_url(repo, anchor=anchor), status_code=303)

    @app.get("/features", response_class=HTMLResponse)
    async def features_page(request: Request) -> Response:
        session = await require(request)
        context = {"features": await features.recent(repo=await repo_query(request))}
        return await page_for(request, session, "features.html", context)

    @app.get("/features/new", response_class=HTMLResponse)
    async def new_feature_form(request: Request) -> Response:
        session = await require(request)
        names = await creatable()
        wanted = request.query_params.get("repo")
        chosen = wanted if wanted in names else (names[0] if len(names) == 1 else "")
        context = {"choices": names, "chosen": chosen, "title": "", "description": ""}
        return await page_for(request, session, "feature_new.html", context)

    @app.post("/features")
    async def create_feature(
        request: Request,
        title: Annotated[str, Form()] = "",
        description: Annotated[str, Form()] = "",
        then: Annotated[str, Form()] = "save",
        repo: Annotated[str, Form()] = "",
        csrf_token: Annotated[str, Form()] = "",
    ) -> Response:
        session = await require(request)
        check_csrf(request, session.csrf_token, csrf_token)
        names = await creatable()
        if not names:
            raise HTTPException(409, "this UI isn't connected to a repository SF is on for")
        if not repo and len(names) == 1:
            repo = names[0]
        error = ("Give the feature a title." if not title.strip() else
                 "Choose the repo it belongs to." if repo not in names else None)  # fmt: skip
        if error:
            context = {
                "choices": names,
                "chosen": repo if repo in names else "",
                "title": title,
                "description": description,
                "error": error,
            }
            response = await page_for(request, session, "feature_new.html", context)
            response.status_code = 400
            return response
        feature = await features.new(repo, title, description, created_by=session.user.username)
        log.info("F-%s created by %s", feature.number, session.user.username)
        if then == "start":
            await enqueue(feature, "start", session)
        return RedirectResponse(f"/features/{feature.number}", status_code=303)

    async def load(number: int) -> Feature:
        feature = await features.by_number(number)
        if feature is None:
            raise HTTPException(404, f"there is no feature F-{number}")
        return feature

    async def active_users() -> list[User]:
        return [u for u in await users.list() if not u.disabled]

    async def may_act(user: User, feature: Feature) -> bool:
        """The feature_owner role decides on a feature (§6.2). Admins may stand in, and
        anyone may when the owner is gone, so nothing waits on nobody."""
        if user.is_admin or feature.owner == user.username:
            return True
        return feature.owner not in {u.username for u in await active_users()}

    async def require_owner(user: User, feature: Feature) -> None:
        if not await may_act(user, feature):
            raise HTTPException(403, f"only {feature.owner} (the owner) or an admin can")

    async def enqueue(
        feature: Feature,
        action: str,
        session: Session,
        key: str = "",
        since: Any = None,
        extra: dict[str, Any] | None = None,
        once: bool = True,
    ) -> None:
        """The job behind a button. Keyed by when the feature (or the task) entered its
        state, so a double click, or two people clicking, makes one job. Actions that can
        repeat in one state (`once=False`: pause, resume, answer) rely on their handlers
        to ignore a repeat instead."""
        kind = f"feature.{action}"
        payload: dict[str, Any] = {
            "repo": feature.repo,
            "number": feature.number,
            "actor": session.user.username,
            **(extra or {}),
        }
        if key:
            payload |= {"feature": feature.number, "key": key}
        job_key = None
        if once:
            job_key = (
                f"{kind}:F-{feature.number}{f'/{key}' if key else ''}:"
                f"{(since or feature.updated_at).isoformat()}"
            )
        await queue.enqueue(kind, payload, key=job_key)
        log.info("%s on F-%s%s by %s", kind, feature.number, f"/{key}" if key else "",
                 session.user.username)  # fmt: skip

    @app.get("/features/{number}", response_class=HTMLResponse)
    async def feature_page(request: Request, number: int) -> Response:
        session = await require(request)
        feature = await load(number)
        allowed = await may_act(session.user, feature)
        verification = await verifications.latest(feature.repo, feature.number)
        feature_tasks = await tasks.for_feature(feature.repo, feature.number)
        steps = Steps(await stepping.snapshot(pool), [feature], feature_tasks)
        plan = await shown_plan(feature, feature_tasks)
        needed = await features.by_numbers(feature.needs)
        unmet = await waiting.unmet(features, feature)
        context = {
            "feature": feature,
            "needed": [needed[n] for n in feature.needs if n in needed],
            "unmet": unmet,
            "delivered": waiting.delivered,
            "labels": start_label(feature, unmet),
            # Re-plan and Change the spec wait for these (§5.5).
            "in_flight": [t for t in feature_tasks if t.state in BUSY],
            "actions": actions(feature, unmet) if allowed else [],
            "may_act": allowed,
            "answering": allowed and waiting_for_answer(feature),
            "history": await features.history(feature.repo, feature.number),
            "notes": await notes.for_feature(feature.repo, feature.number),
            "tasks": feature_tasks,
            "users": await active_users(),
            "pending": request.query_params.get("queued"),
            "verification": verification,
            # After a failed verification, Re-plan is "Plan follow-ups", its reason drafted.
            "followups": followups(verification)
            if verification and feature.blocked_from == S.VERIFYING
            else None,
            # The coder's spec problems: Change the spec opens with them as its reason.
            "spec_problems": spec_problems(feature_tasks),
            "runs": await runs.for_feature(feature.repo, feature.number),
            "step": steps.feature(feature),
            "rows": task_lines(feature_tasks, plan, steps),
        }
        return await page_for(request, session, "feature.html", context)

    @app.post("/features/{number}/edit")
    async def edit_feature(
        request: Request,
        number: int,
        title: Annotated[str, Form()] = "",
        description: Annotated[str, Form()] = "",
        csrf_token: Annotated[str, Form()] = "",
    ) -> Response:
        session = await require(request)
        check_csrf(request, session.csrf_token, csrf_token)
        feature = await load(number)
        await require_owner(session.user, feature)
        if feature.state in TERMINAL:
            raise HTTPException(409, f"F-{number} is {feature.state.display}")
        if not title.strip():
            raise HTTPException(400, "a feature needs a title")
        await features.edit(feature, title=title, description=description)
        log.info("F-%s edited by %s", number, session.user.username)
        return RedirectResponse(f"/features/{number}", status_code=303)

    @app.post("/features/{number}/comment")
    async def comment(
        request: Request,
        number: int,
        body: Annotated[str, Form()] = "",
        answer: Annotated[str, Form()] = "",
        csrf_token: Annotated[str, Form()] = "",
    ) -> Response:
        """A comment on the feature. With `answer`, it answers the factory's question and
        the feature goes on (from `needs_info` or `blocked_human`)."""
        session = await require(request)
        check_csrf(request, session.csrf_token, csrf_token)
        feature = await load(number)
        if not body.strip():
            raise HTTPException(400, "write something first")
        reply_to = None
        if answer:
            await require_owner(session.user, feature)
            if not waiting_for_answer(feature):
                raise HTTPException(409, f"F-{number} isn't waiting for an answer")
            asks = [n for n in await notes.for_feature(feature.repo, number)
                    if n.kind in ("question", "warning") and n.task_key is None]  # fmt: skip
            reply_to = asks[-1].id if asks else None
        await notes.say(feature.repo, number, body, author=session.user.username,
                        reply_to=reply_to)  # fmt: skip
        if answer:
            await enqueue(feature, "answer", session, once=False)
            return RedirectResponse(f"/features/{number}?queued=answer", status_code=303)
        return RedirectResponse(f"/features/{number}#activity", status_code=303)

    @app.post("/features/{number}/owner")
    async def change_owner(
        request: Request,
        number: int,
        owner: Annotated[str, Form()] = "",
        csrf_token: Annotated[str, Form()] = "",
    ) -> Response:
        session = await require(request)
        check_csrf(request, session.csrf_token, csrf_token)
        feature = await load(number)
        await require_owner(session.user, feature)
        if owner not in {u.username for u in await active_users()}:
            raise HTTPException(400, f"there is no active user {owner!r}")
        if owner != feature.owner:
            await features.set_owner(feature, owner)
            was = feature.owner or "nobody"
            await notes.post(
                feature.repo, number, f"{session.user.username} made {owner} the owner (was {was})."
            )
        return RedirectResponse(f"/features/{number}", status_code=303)

    @app.post("/features/{number}/{action}")
    async def feature_action(
        request: Request,
        number: int,
        action: str,
        reason: Annotated[str, Form()] = "",
        csrf_token: Annotated[str, Form()] = "",
    ) -> Response:
        session = await require(request)
        check_csrf(request, session.csrf_token, csrf_token)
        feature = await load(number)
        if action not in actions(feature, await waiting.unmet(features, feature)):
            raise HTTPException(409, f"F-{number} is {feature.state.display}: can't {action}")
        await require_owner(session.user, feature)
        if action in WAIT_ACTIONS:
            by = session.user.username if action == "start_when_ready" else None
            try:
                await features.wait_to_start(feature, by)
            except TransitionConflict as exc:
                raise HTTPException(409, str(exc)) from exc
            if by:  # its needs may be delivered by now
                await queue.enqueue("feature.start_ready", {"repo": feature.repo})
            log.info("F-%s %s by %s", number, action, session.user.username)
            return RedirectResponse(f"/features/{number}", status_code=303)
        if action in IN_FLIGHT_ACTIONS and (busy := [
            t.key for t in await tasks.for_feature(feature.repo, number) if t.state in BUSY
        ]):  # fmt: skip
            raise HTTPException(409, f"wait until {', '.join(busy)} are merged or stopped")
        extra: dict[str, Any] = {}
        if action in NEEDS_REASON:
            if not reason.strip():
                raise HTTPException(400, "say why: the agent works from your reason")
            extra["reason"] = reason.strip()
            await notes.say(feature.repo, number, f"**{ACTION_LABELS[action]}:** {reason}",
                            author=session.user.username)  # fmt: skip
        await enqueue(feature, action, session, extra=extra,
                      once=action not in ("pause", "resume"))  # fmt: skip
        return RedirectResponse(f"/features/{number}?queued={action}", status_code=303)

    @app.post("/features/{number}/tasks/{key}/retry")
    async def retry_task(
        request: Request, number: int, key: str, csrf_token: Annotated[str, Form()] = ""
    ) -> Response:
        session = await require(request)
        check_csrf(request, session.csrf_token, csrf_token)
        feature = await load(number)
        await require_owner(session.user, feature)
        task = await tasks.get(feature.repo, feature.number, key)
        if task is None:
            raise HTTPException(404, f"F-{number} has no task {key}")
        if not task_retryable(task):
            raise HTTPException(409, f"{task.ref} is {task.state.display}: nothing to retry")
        if feature.state in PLANNING:
            raise HTTPException(409, f"F-{number} is {feature.state.display}: wait for the plan")
        await enqueue(feature, "retry", session, key=key, since=task.updated_at)
        return RedirectResponse(f"/features/{number}?queued=retry", status_code=303)

    @app.post("/features/{number}/tasks/{key}/allow")
    async def allow_files(
        request: Request,
        number: int,
        key: str,
        paths: Annotated[str, Form()] = "",
        csrf_token: Annotated[str, Form()] = "",
    ) -> Response:
        """Allow a stopped task more files than its plan gives it, then retry: when the
        coder needs a file outside its paths to do what the review asks."""
        session = await require(request)
        check_csrf(request, session.csrf_token, csrf_token)
        feature = await load(number)
        await require_owner(session.user, feature)
        task = await tasks.get(feature.repo, feature.number, key)
        if task is None:
            raise HTTPException(404, f"F-{number} has no task {key}")
        if not task_retryable(task):
            raise HTTPException(409, f"{task.ref} is {task.state.display}: nothing to retry")
        if feature.state in PLANNING:
            raise HTTPException(409, f"F-{number} is {feature.state.display}: wait for the plan")
        try:
            globs = repo_globs(paths)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        await enqueue(feature, "retry", session, key=key, since=task.updated_at,
                      extra={"allow": globs}, once=False)  # fmt: skip
        return RedirectResponse(f"/features/{number}?queued=retry", status_code=303)

    @app.post("/features/{number}/tasks/{key}/split")
    async def split_task(
        request: Request,
        number: int,
        key: str,
        reason: Annotated[str, Form()] = "",
        csrf_token: Annotated[str, Form()] = "",
    ) -> Response:
        """Replace a stuck task with smaller ones: a re-plan that cancels it (§5.5)."""
        session = await require(request)
        check_csrf(request, session.csrf_token, csrf_token)
        feature = await load(number)
        await require_owner(session.user, feature)
        task = await tasks.get(feature.repo, feature.number, key)
        if task is None:
            raise HTTPException(404, f"F-{number} has no task {key}")
        if not splittable(task, feature):
            raise HTTPException(409, f"{task.ref} is {task.state.display}: only a stuck task "
                                "can be split")  # fmt: skip
        if busy := [t.key for t in await tasks.for_feature(feature.repo, number)
                    if t.state in BUSY]:  # fmt: skip
            raise HTTPException(409, f"wait until {', '.join(busy)} are merged or stopped")
        if reason.strip():
            await notes.say(feature.repo, number, f"**Split {key}:** {reason.strip()}",
                            author=session.user.username)  # fmt: skip
        await enqueue(feature, "split", session, key=key, since=task.updated_at,
                      extra={"reason": reason.strip()})  # fmt: skip
        return RedirectResponse(f"/features/{number}?queued=split", status_code=303)

    # ---- review screens: spec, plan (3.4, 3.5) and task (3.6) -----------------------

    def doc_item(feature: Feature, kind: str) -> Item:
        return Item(repo=feature.repo, gate=kind, feature=feature.number)  # type: ignore[arg-type]

    def task_item(feature: Feature, key: str) -> Item:
        return Item(repo=feature.repo, gate="code", feature=feature.number, task_key=key)

    async def doc_drafts(feature: Feature, kind: str) -> list[Any]:
        store = spec_drafts if kind == "spec" else plan_drafts
        return await store.history(feature.repo, feature.number)

    def current_id(feature: Feature, kind: str) -> int | None:
        return (feature.data.get(f"{kind}_draft") or {}).get("id")

    @app.get("/features/{number}/{kind}/pdf")
    async def doc_pdf(request: Request, number: int, kind: str, rev: int | None = None) -> Response:
        """The spec or plan revision as a PDF to download: the document, with a header
        saying which revision it is and whether it was approved."""
        if kind not in ("spec", "plan"):
            raise HTTPException(404)
        await require(request)
        feature = await load(number)
        drafts = await doc_drafts(feature, kind)
        current = current_id(feature, kind) or (drafts[-1].id if drafts else None)
        chosen = next((d for d in drafts if d.id == (rev or current)), None)
        if chosen is None:
            raise HTTPException(404, f"F-{number} has no such {kind} revision")
        approved = feature.data.get(f"{kind}_approved") or {}
        label = f"v{chosen.version}" if kind == "spec" else f"revision {chosen.revision}"
        html = templates.get_template("doc_pdf.html").render(
            feature=feature, kind=kind, draft=chosen, label=label,
            document=render_document(chosen.markdown), is_current=chosen.id == current,
            committed=approved if approved.get("draft") == chosen.id else None,
            generated=datetime.now().astimezone(),
        )  # fmt: skip
        try:
            pdf = await asyncio.to_thread(to_pdf, html)
        except PdfUnavailable as exc:
            raise HTTPException(503, str(exc)) from None
        name = f"F-{feature.number}-{kind}-{label.replace('revision ', 'rev')}.pdf"
        disposition = f'attachment; filename="{name}"'
        return Response(pdf, media_type="application/pdf",
                        headers={"Content-Disposition": disposition})  # fmt: skip

    @app.get("/features/{number}/{kind}", response_class=HTMLResponse)
    async def doc_page(
        request: Request, number: int, kind: str, rev: int | None = None
    ) -> Response:
        if kind not in ("spec", "plan"):
            raise HTTPException(404)
        session = await require(request)
        feature = await load(number)
        drafts = await doc_drafts(feature, kind)
        if not drafts:
            raise HTTPException(404, f"F-{number} has no {kind} yet")
        current = current_id(feature, kind) or drafts[-1].id
        chosen = next((d for d in drafts if d.id == (rev or current)), None)
        if chosen is None:
            raise HTTPException(404, f"no {kind} revision {rev}")
        index = drafts.index(chosen)
        before = drafts[index - 1] if index else None
        hashes = {content_hash(d.markdown): d.id for d in drafts}
        item = doc_item(feature, kind)
        subject = content_hash(chosen.markdown)
        gate = feature.data.get("gate") or {}
        approval_state = S.SPEC_APPROVAL if kind == "spec" else S.PLAN_APPROVAL
        context: dict[str, Any] = {
            "feature": feature, "kind": kind, "drafts": drafts, "draft": chosen,
            "current": current, "is_current": chosen.id == current, "subject": subject,
            "document": render_document(chosen.markdown),
            "anchors": anchors(chosen.markdown),
            "diff": doc_diff(before.markdown, chosen.markdown) if before else [],
            "before": before,
            "threads": await threads.threads(item),
            "approvals": [(a, hashes.get(a.subject)) for a in await approvals.for_item(item)],
            "gate": gate if gate.get("kind") == kind and gate.get("subject") == subject else None,
            "reviewing": feature.state == approval_state and chosen.id == current,
            "may_edit": await may_act(session.user, feature),
            "pending": request.query_params.get("queued"),
            "protection": await statuses.get(feature.repo),
            # The approved revision's commit PR while it goes in, and once it is in.
            "commit_pr": commit_pr if (commit_pr := feature.data.get(f"{kind}_pr") or {})
            .get("subject") == subject else None,
            "committed": committed_doc
            if (committed_doc := feature.data.get(f"{kind}_approved") or {}).get("draft")
            == chosen.id and feature.state != approval_state else None,
            "runs": await runs.for_feature(feature.repo, feature.number,
                                           roles=DOC_ROLES[kind]),
            "critique": await critiques.for_draft(kind, chosen.id),
            "critique_rounds": await critiques.for_feature(feature.repo, feature.number, kind),
            "critic_running": chosen.id == current
            and feature.state == (S.SPEC_REVIEW if kind == "spec" else S.PLAN_REVIEW),
            "critic_revising": chosen.id == current
            and feature.state == (S.SPEC_DRAFTING if kind == "spec" else S.DECOMPOSING)
            and bool((feature.data.get("revision") or {}).get("critique")),
        }  # fmt: skip
        if kind == "plan":
            plan = _parse_plan_or_none(chosen.markdown)
            spec_info = feature.data.get("spec_draft") or {}
            spec = None
            if spec_info.get("id"):
                spec = _parse_spec_or_none((await spec_drafts.get(spec_info["id"])).markdown)
            committed_id = (feature.data.get("plan_approved") or {}).get("draft")
            committed = None
            if committed_id and committed_id != chosen.id:
                committed = _parse_plan_or_none((await plan_drafts.get(committed_id)).markdown)
            states = {t.key: t.state.value
                      for t in await tasks.for_feature(feature.repo, feature.number)}  # fmt: skip
            spec_changes = feature.data.get("spec_changes") or {}
            context |= {
                "plan": plan,
                "spec_changes": spec_changes.get("items")
                if plan and spec_changes.get("revision") == plan.revision
                else None,
                "graph": plan_graph(plan, states) if plan else "",
                "coverage": coverage(spec, plan),
                "changes": plan_changes(committed, plan) if plan else [],
                "committed": committed,
            }
        return await page_for(request, session, "review_doc.html", context)

    async def doc_for_post(request: Request, number: int, kind: str, csrf_token: str) -> Any:
        if kind not in ("spec", "plan"):
            raise HTTPException(404)
        session = await require(request)
        check_csrf(request, session.csrf_token, csrf_token)
        return session, await load(number)

    async def current_draft(feature: Feature, kind: str, subject: str) -> Any:
        """The revision a decision is for. It must be the one the person saw."""
        draft_id = current_id(feature, kind)
        approval_state = S.SPEC_APPROVAL if kind == "spec" else S.PLAN_APPROVAL
        if feature.state != approval_state or draft_id is None:
            raise HTTPException(409, f"the {kind} isn't waiting for review")
        store = spec_drafts if kind == "spec" else plan_drafts
        draft = await store.get(draft_id)
        if content_hash(draft.markdown) != subject:
            raise HTTPException(409, f"a newer revision of the {kind} exists: reload the page")
        return draft

    @app.post("/features/{number}/{kind}/comment")
    async def doc_comment(
        request: Request, number: int, kind: str,
        body: Annotated[str, Form()] = "", anchor: Annotated[str, Form()] = "",
        parent: Annotated[int | None, Form()] = None, rev: Annotated[int, Form()] = 0,
        csrf_token: Annotated[str, Form()] = "",
    ) -> Response:  # fmt: skip
        session, feature = await doc_for_post(request, number, kind, csrf_token)
        if not body.strip():
            raise HTTPException(400, "write something first")
        drafts = await doc_drafts(feature, kind)
        draft = next((d for d in drafts if d.id == rev), None)
        if draft is None:
            raise HTTPException(404, f"no {kind} revision {rev}")
        await threads.comment(
            doc_item(feature, kind), body.strip(), subject=content_hash(draft.markdown),
            author=session.user.username, anchor=anchor.strip()[:200], revision=draft.id,
            parent=parent,
        )  # fmt: skip
        return RedirectResponse(f"/features/{number}/{kind}?rev={rev}#threads", status_code=303)

    @app.post("/features/{number}/{kind}/resolve")
    async def doc_resolve(
        request: Request, number: int, kind: str, thread: Annotated[int, Form()] = 0,
        reopen: Annotated[str, Form()] = "", csrf_token: Annotated[str, Form()] = "",
    ) -> Response:  # fmt: skip
        session, feature = await doc_for_post(request, number, kind, csrf_token)
        await threads.set_resolved(doc_item(feature, kind), thread,
                                   by=None if reopen else session.user.username)  # fmt: skip
        return RedirectResponse(f"/features/{number}/{kind}#threads", status_code=303)

    @app.post("/features/{number}/{kind}/decide")
    async def doc_decide(
        request: Request, number: int, kind: str,
        verdict: Annotated[str, Form()] = "", subject: Annotated[str, Form()] = "",
        body: Annotated[str, Form()] = "", csrf_token: Annotated[str, Form()] = "",
    ) -> Response:  # fmt: skip
        """Approve, request changes on or withdraw from exactly the revision on screen."""
        session, feature = await doc_for_post(request, number, kind, csrf_token)
        if verdict not in ("approve", "request_changes", "withdraw"):
            raise HTTPException(400, "unknown decision")
        if verdict == "request_changes" and not body.strip():
            raise HTTPException(400, "say what should change: the agent works from it")
        draft = await current_draft(feature, kind, subject)
        await approvals.record(
            doc_item(feature, kind), subject=subject, username=session.user.username,
            verdict=verdict, body=body.strip(), revision=draft.id,  # type: ignore[arg-type]
        )  # fmt: skip
        await queue.enqueue("gate.check", {"repo": feature.repo, "number": number}, key=None)
        log.info("%s %s on F-%s %s by %s", verdict, kind, number, draft.id, session.user.username)
        return RedirectResponse(f"/features/{number}/{kind}?queued={verdict}", status_code=303)

    @app.post("/features/{number}/{kind}/edit")
    async def doc_edit(
        request: Request, number: int, kind: str,
        markdown: Annotated[str, Form()] = "", subject: Annotated[str, Form()] = "",
        csrf_token: Annotated[str, Form()] = "",
    ) -> Response:  # fmt: skip
        """A person's edit: validated and stored as a new revision by the `*.edit` job."""
        session, feature = await doc_for_post(request, number, kind, csrf_token)
        await require_owner(session.user, feature)
        draft = await current_draft(feature, kind, subject)
        if not markdown.strip():
            raise HTTPException(400, f"the {kind} can't be empty")
        await queue.enqueue(
            f"{kind}.edit",
            {"repo": feature.repo, "number": number, "kind": kind, "base": draft.id,
             "actor": session.user.username, "markdown": markdown},
            key=f"{kind}.edit:{feature.repo}#{number}:{draft.id}:{content_hash(markdown)}",
        )  # fmt: skip
        return RedirectResponse(f"/features/{number}/{kind}?queued=edit", status_code=303)

    async def code_context(item: Item, repo_name: str, pr: int | None, head: str | None) -> Any:
        """What a code review screen shows (task or pull): the head commit's snapshot, its
        diff with the threads on each line, and the decisions."""
        snapshot = await snapshots.get(repo_name, pr, head) if pr and head else None
        all_threads = await threads.threads(item)
        by_anchor: dict[str, list[Any]] = {}
        for t in all_threads:
            by_anchor.setdefault(t.root.anchor, []).append(t)
        files = [(f, patch_lines(f.get("patch"))) for f in (snapshot.files if snapshot else [])]
        lines = [f"{f['filename']}:{ln.new}" for f, pl in files for ln in pl
                 if ln.kind == "add" and ln.new][:500]  # fmt: skip
        return {
            "head": head, "snapshot": snapshot, "files": files, "threads": all_threads,
            "by_anchor": by_anchor, "line_anchors": lines,
            "approvals": await approvals.for_item(item),
            "protection": await statuses.get(repo_name),
        }  # fmt: skip

    async def code_post(
        session: Session, item: Item, op: str, *, head: str | None, reviewing: bool,
        back: str, pr: int | None, form: dict[str, Any],
    ) -> Response:  # fmt: skip
        """Comments, thread resolution and decisions on a head commit (§6.5)."""
        if op == "comment":
            body = form["body"].strip()
            if not body:
                raise HTTPException(400, "write something first")
            await threads.comment(
                item, body, subject=head or "", parent=form["parent"],
                author=session.user.username, anchor=form["anchor"].strip()[:300],
            )  # fmt: skip
            return RedirectResponse(f"{back}#threads", status_code=303)
        if op == "resolve":
            by = None if form["reopen"] else session.user.username
            await threads.set_resolved(item, form["thread"], by=by)
            return RedirectResponse(f"{back}#threads", status_code=303)
        if op != "decide":
            raise HTTPException(404)
        verdict = form["verdict"]
        if verdict not in ("approve", "request_changes", "withdraw"):
            raise HTTPException(400, "unknown decision")
        if not reviewing or not head or not pr:
            raise HTTPException(409, "nothing is waiting for review here")
        if form["subject"] != head:
            raise HTTPException(409, "the branch has a newer commit: reload the page")
        if verdict == "request_changes" and not form["body"].strip():
            raise HTTPException(400, "say what should change")
        await approvals.record(item, subject=head, username=session.user.username,
                               verdict=verdict, body=form["body"].strip())  # fmt: skip
        await queue.enqueue("pr.review", {"repo": item.repo, "number": pr}, key=None)
        log.info("%s on %s at %s by %s", verdict, back, head[:7], session.user.username)
        return RedirectResponse(f"{back}?queued={verdict}", status_code=303)

    @app.get("/features/{number}/tasks/{key}", response_class=HTMLResponse)
    async def task_page(request: Request, number: int, key: str) -> Response:
        session = await require(request)
        feature = await load(number)
        task = await tasks.get(feature.repo, feature.number, key)
        if task is None:
            raise HTTPException(404, f"F-{number} has no task {key}")
        head = task.data.get("head")
        gate = task.data.get("gate") or {}
        context = await code_context(task_item(feature, key), feature.repo, task.pr, head)
        context |= {
            "feature": feature, "task": task,
            "gate": gate if gate.get("sha") == head else None,
            "review": task.data.get("review") or {},
            "reviewing": task.state == TaskState.IN_REVIEW and bool(head),
            "may_act": await may_act(session.user, feature),
            "pending": request.query_params.get("queued"),
            "in_flight": [t for t in await tasks.for_feature(feature.repo, number)
                          if t.state in BUSY],
            "step": Steps(await stepping.snapshot(pool), [feature], [task]).task(task),
        }  # fmt: skip
        context["timeline"] = task_timeline(
            await runs.for_feature(feature.repo, feature.number, task=key),
            [n for n in await notes.for_feature(feature.repo, feature.number)
             if n.task_key == key],
            context.get("approvals") or [],
        )  # fmt: skip
        context["timeline_cost"] = spent(context["timeline"])
        context["touches"], context["allow_hint"] = [], []
        if task_retryable(task):
            draft = feature.data.get("plan_draft")
            plan = draft and _parse_plan_or_none((await plan_drafts.get(draft["id"])).markdown)
            planned = plan.task(key) if plan else None
            touches = [*(planned.touches if planned else []),
                       *(task.data.get("allowed_extra") or [])]  # fmt: skip
            said = task.data.get("blocked") or task.data.get("spec_problem") or ""
            context["touches"] = touches
            context["allow_hint"] = mentioned_files(said, touches)
        return await page_for(request, session, "task.html", context)

    # ---- agent runs and their transcripts (5.3) --------------------------------------

    async def find_run(run: str) -> Run:
        if not RUN_NAME.fullmatch(run):
            raise HTTPException(404, "no such run")
        found = await runs.find(run)
        if found is None:
            raise HTTPException(404, "no such run")
        return found

    def run_context(found: Run) -> dict[str, Any]:
        path = transcript_file(found, runs_dir)
        where = next((k for k, roles in DOC_ROLES.items() if found.role in roles), None)
        return {"run": found, "transcript": read_transcript(path) if path else None,
                "has_file": path is not None, "keep_days": transcript_days,
                "where": where}  # fmt: skip

    @app.get("/runs/{run}", response_class=HTMLResponse)
    async def run_page(request: Request, run: str) -> Response:
        session = await require(request)
        found = await find_run(run)
        context = await asyncio.to_thread(run_context, found)
        return await page_for(request, session, "run.html", context)

    @app.get("/runs/{run}/steps", response_class=HTMLResponse)
    async def run_steps(request: Request, run: str) -> Response:
        """The transcript alone, which a page reloads while the run goes on."""
        await require(request)
        found = await find_run(run)
        context = await asyncio.to_thread(run_context, found)
        return page(request, "_run_steps.html", context)

    @app.get("/runs/{run}/raw")
    async def run_raw(request: Request, run: str) -> Response:
        """The transcript file, with what looks like a secret hidden."""
        await require(request)
        found = await find_run(run)
        path = transcript_file(found, runs_dir)
        if path is None:
            raise HTTPException(404, "the transcript is gone")
        text = await asyncio.to_thread(lambda: redact(path.read_text(errors="replace")))
        return PlainTextResponse(
            text, headers={"Content-Disposition": f'attachment; filename="{found.run}.jsonl"'}
        )

    @app.post("/features/{number}/tasks/{key}/{op}")
    async def task_post(
        request: Request, number: int, key: str, op: str,
        form: Annotated[CodeForm, Depends(code_form)], csrf_token: Annotated[str, Form()] = "",
    ) -> Response:  # fmt: skip
        session = await require(request)
        check_csrf(request, session.csrf_token, csrf_token)
        feature = await load(number)
        task = await tasks.get(feature.repo, feature.number, key)
        if task is None:
            raise HTTPException(404, f"F-{number} has no task {key}")
        return await code_post(
            session, task_item(feature, key), op, head=task.data.get("head"),
            reviewing=task.state == TaskState.IN_REVIEW, pr=task.pr,
            back=f"/features/{number}/tasks/{key}", form=form,
        )  # fmt: skip

    # ---- pull requests people opened (3.7) and the admin page (3.8) ------------------

    @app.get("/pulls", response_class=HTMLResponse)
    async def pulls_page(request: Request) -> Response:
        session = await require(request)
        shown = await pulls.recent(repo=await repo_query(request))
        return await page_for(request, session, "pulls.html", {"pulls": shown})

    async def load_pull(owner: str, name: str, number: int) -> Pull:
        pull = await pulls.get(f"{owner}/{name}", number)
        if pull is None:
            raise HTTPException(404, f"the factory hasn't seen {owner}/{name}#{number}")
        return pull

    @app.get("/spending", response_class=HTMLResponse)
    async def spending_page(request: Request) -> Response:
        """Where the agents' money went (roadmap 4.6): by role, feature, backend and day."""
        session = await require(request)
        wanted = request.query_params.get("days", "30")
        days = int(wanted) if wanted in SPENDING_PERIODS else 30
        report = await spending_report(pool, repo=await repo_query(request), days=days or None)
        context = {"report": report, "days": days, "periods": SPENDING_PERIODS}
        return await page_for(request, session, "spending.html", context)

    @app.get("/metrics", response_class=HTMLResponse)
    async def metrics_page(request: Request) -> Response:
        """Whether planning and delivery work (§11): lead time, waits, first-pass rates."""
        session = await require(request)
        wanted = request.query_params.get("days", "30")
        days = int(wanted) if wanted in SPENDING_PERIODS else 30
        report = await product_report(pool, repo=await repo_query(request), days=days or None)
        context = {"report": report, "days": days, "periods": SPENDING_PERIODS}
        return await page_for(request, session, "metrics.html", context)

    @app.get("/pulls/{number}")
    async def old_pull_link(request: Request, number: int) -> Response:
        """Links from before 3.11 had no repo: follow one if only one repo has the number."""
        await require(request)
        found = await pulls.with_number(number)
        if len(found) != 1:
            raise HTTPException(404, f"#{number} is ambiguous or unknown: see Pull requests")
        return RedirectResponse(pull_url(found[0].repo, number), status_code=308)

    @app.get("/pulls/{owner}/{name}/{number}", response_class=HTMLResponse)
    async def pull_page(request: Request, owner: str, name: str, number: int) -> Response:
        session = await require(request)
        pull = await load_pull(owner, name, number)
        gate = pull.data.get("gate") or {}
        context = await code_context(pull.item, pull.repo, pull.number, pull.head_sha)
        context |= {
            "pull": pull, "gate": gate if gate.get("sha") == pull.head_sha else None,
            "reviewing": pull.state == "open",
            "pending": request.query_params.get("queued"),
        }  # fmt: skip
        return await page_for(request, session, "pull.html", context)

    @app.post("/pulls/{owner}/{name}/{number}/{op}")
    async def pull_post(
        request: Request, owner: str, name: str, number: int, op: str,
        form: Annotated[CodeForm, Depends(code_form)], csrf_token: Annotated[str, Form()] = "",
    ) -> Response:  # fmt: skip
        session = await require(request)
        check_csrf(request, session.csrf_token, csrf_token)
        pull = await load_pull(owner, name, number)
        return await code_post(
            session, pull.item, op, head=pull.head_sha, reviewing=pull.state == "open",
            pr=pull.number, back=pull_url(pull.repo, number), form=form,
        )  # fmt: skip

    def require_admin(session: Session) -> None:
        if not session.user.is_admin:
            raise HTTPException(403, "only an admin can")

    @app.get("/admin", response_class=HTMLResponse)
    async def admin_page(request: Request) -> Response:
        session = await require(request)
        require_admin(session)
        protections = await statuses.all()
        known, off = await known_repos(), await disabled.all()
        installed_now = set(served()) | set(installed() if installed else [])
        context = {
            "repo_switches": [(r, off.get(r), r in installed_now) for r in known],
            "protections": [(r, protections.get(r)) for r in known if r not in off],
            "foreign": await foreign.recent(),
            "merges": await merges.recent(),
            "users": await users.list(),
            "backups": await backups.recent(),
            "spending": await ledger.days(),
        }
        return await page_for(request, session, "admin.html", context)

    async def settings_context(scope: str, values: dict[str, str] | None = None) -> dict[str, Any]:
        snapshot = (await live.store.snapshot()).pinned(live.pins)
        status = live.status() if live.status else None
        own = snapshot.factory if scope == FACTORY else snapshot.repos.get(scope, RepoSettings())
        offered = list(status or [Backend.CLAUDE, Backend.CODEX])
        groups = model_choices(offered, claude_default=live.claude_default,
                               codex_homes=live.codex_homes,
                               used=await live.store.models_used())  # fmt: skip
        known = {c.value for _, choices in groups for c in choices}
        issues = check(snapshot.factory, snapshot.repos, status)
        labels = {f"r.{r.value}": r.value.replace("_", " ") for r in AgentRole}
        return {
            "scope": scope, "snapshot": snapshot, "status": status, "groups": groups,
            "values": values if values is not None else settings_values(own, known),
            "roles": ACTIVE_ROLES, "max_routes": MAX_ROUTES,
            "budgets": {f"r.{r.value}": b for r, b in DEFAULT_BUDGETS.items()},
            "prefix_labels": {**labels, "fallback": "fallback"},
            "pins": {n: PINNABLE[n] for n in live.pins},
            "numbers": SETTINGS_NUMBERS, "repos": await known_repos(),
            "warnings": [i.message for i in issues if i.level == "warning"],
            "history": await live.store.history(),
        }  # fmt: skip

    def settings_scope(scope: str, known: list[str]) -> str:
        if scope and scope not in known:
            raise HTTPException(404, f"the factory doesn't serve {scope}")
        return scope

    @app.get("/settings", response_class=HTMLResponse)
    async def settings_page(request: Request, scope: str = "") -> Response:
        """Factory settings (5.6): models and routing per role, the fallback, limits."""
        session = await require(request)
        require_admin(session)
        scope = settings_scope(scope, await known_repos())
        context = await settings_context(scope)
        context |= {"saved": request.query_params.get("saved"),
                    "unchanged": "unchanged" in request.query_params}  # fmt: skip
        return await page_for(request, session, "settings.html", context)

    @app.post("/settings")
    async def save_settings(request: Request) -> Response:
        session = await require(request)
        form = {k: v for k, v in (await request.form()).items() if isinstance(v, str)}
        check_csrf(request, session.csrf_token, form.get("csrf_token", ""))
        require_admin(session)
        scope = settings_scope(form.get("scope", ""), await known_repos())
        current = await live.store.snapshot()
        errors: list[str] = []
        try:
            settings = parse(scope, settings_data(form, scope, current, live.pins))
        except SettingsFormError as exc:
            errors = [str(exc)]
        except ValidationError as exc:
            errors = [settings_error(e) for e in exc.errors()]
        else:
            factory, repos = current.factory, dict(current.repos)
            if isinstance(settings, FactorySettings):
                factory = settings
            else:
                repos[scope] = settings
            status = live.status() if live.status else None
            errors = [i.message for i in check(factory, repos, status) if i.level == "error"]
            before = (
                current.factory if scope == FACTORY else current.repos.get(scope, RepoSettings())
            )
            if not errors and before == settings:
                return RedirectResponse(settings_url(scope, "unchanged=1"), status_code=303)
            if not errors:
                note = form.get("note", "").strip()[:200]
                version = await live.store.save(
                    scope, settings, author=session.user.username, note=note
                )
                log.info("settings version %s saved by %s", version, session.user.username)
                return RedirectResponse(settings_url(scope, f"saved={version}"), status_code=303)
        context = await settings_context(scope, values=form) | {"errors": errors}
        response = await page_for(request, session, "settings.html", context)
        response.status_code = 400
        return response

    @app.post("/settings/versions/{version}/restore")
    async def restore_settings(
        request: Request, version: int, csrf_token: Annotated[str, Form()] = ""
    ) -> Response:
        """An old version back in force, saved as a new version (history stays as it was)."""
        session = await require(request)
        check_csrf(request, session.csrf_token, csrf_token)
        require_admin(session)
        found = await live.store.get(version)
        if found is None:
            raise HTTPException(404, f"no settings version {version}")
        scope, settings = found
        current = await live.store.snapshot()
        before = current.factory if scope == FACTORY else current.repos.get(scope, RepoSettings())
        if before == settings:
            return RedirectResponse(settings_url(scope, "unchanged=1"), status_code=303)
        saved = await live.store.save(scope, settings, author=session.user.username,
                                      note=f"restored version {version}")  # fmt: skip
        log.info("settings version %s restored by %s as %s", version,
                 session.user.username, saved)  # fmt: skip
        return RedirectResponse(settings_url(scope, f"saved={saved}"), status_code=303)

    # ---- the policy editor (5.7) ----------------------------------------------------------

    def policy_url(repo: str, extra: str = "") -> str:
        return f"/admin/policy?repo={quote(repo, safe='/')}" + (f"&{extra}" if extra else "")

    async def policy_repos() -> list[str]:
        off = await disabled.names()
        return [r for r in await known_repos() if r not in off]

    async def policy_context(repo: str) -> dict[str, Any]:
        """The editor's starting point: the open policy PR's files if there is one (a new
        proposal updates it), else main's."""
        current = await open_policy_pull(pulls, repo)
        ref = current.head_ref if current else "main"
        context: dict[str, Any] = {
            "repo": repo, "repos": await policy_repos(), "open_pr": current, "ref": ref,
            "limits": policy_editor.LIMITS, "members": policy_editor.MEMBER_LISTS,
            "last_job": await queue.latest("policy.propose", repo),
            "policy_path": POLICY_PATH, "config_path": policy_editor.CONFIG_PATH,
        }  # fmt: skip
        if read_file is None:
            return context | {"unavailable": "The editor reads the files from GitHub: it works "
                              "while `sf serve` runs the UI."}  # fmt: skip
        try:
            policy_raw = await read_file(repo, POLICY_PATH, ref)
            config_raw = await read_file(repo, policy_editor.CONFIG_PATH, ref)
        except Exception as exc:
            log.warning("couldn't read %s's policy: %s", repo, exc)
            return context | {"unavailable": f"GitHub didn't give the files: {exc}"}
        policy_text, config_text, notes = policy_editor.starting_texts(policy_raw, config_raw)
        context |= {"original_policy": policy_text, "original_config": config_text,
                    "policy_text": policy_text, "config_text": config_text, "notes": notes,
                    "base_policy": base_hash(policy_raw),
                    "base_config": base_hash(config_raw)}  # fmt: skip
        try:
            context["form"] = policy_editor.form_values(policy_text, config_text)
        except (ValueError, yaml.YAMLError) as exc:
            context["form"] = None
            context["form_error"] = str(exc).splitlines()[0][:300]
        return context

    def chosen_repo(wanted: str | None, repos: list[str]) -> str | None:
        return wanted if wanted in repos else (repos[0] if repos else None)

    @app.get("/admin/policy", response_class=HTMLResponse)
    async def policy_page(request: Request) -> Response:
        session = await require(request)
        require_admin(session)
        repo = chosen_repo(request.query_params.get("repo"), await policy_repos())
        if repo is None:
            return await page_for(request, session, "policy.html", {"repos": []})
        context = await policy_context(repo)
        context["queued"] = request.query_params.get("queued") == "1"
        return await page_for(request, session, "policy.html", context)

    async def proposed(form: dict[str, str]) -> tuple[str, str, list[str]]:
        """The files the form or the YAML tab asks for, and what stops them."""
        original_p = form.get("original_policy", "").replace("\r\n", "\n")
        original_c = form.get("original_config", "").replace("\r\n", "\n")
        if form.get("mode") == "yaml":
            new_p = form.get("policy_text", "").replace("\r\n", "\n")
            new_c = form.get("config_text", "").replace("\r\n", "\n")
            new_p, new_c = (t if t.endswith("\n") or not t else t + "\n" for t in (new_p, new_c))
        else:
            try:
                new_p, new_c = policy_editor.edit(original_p, original_c, form)
            except (ValueError, yaml.YAMLError) as exc:
                return original_p, original_c, [str(exc)]
        users = [u.username for u in await UserStore(pool).list() if not u.disabled]
        teams = [t.name for t in await TeamStore(pool).list()]
        return new_p, new_c, policy_editor.check(new_p, new_c, users=users, teams=teams)

    @app.post("/admin/policy/preview", response_class=HTMLResponse)
    async def policy_preview(request: Request) -> Response:
        """What the edit changes, checked, before anything goes to GitHub."""
        session = await require(request)
        form = {k: v for k, v in (await request.form()).items() if isinstance(v, str)}
        check_csrf(request, session.csrf_token, form.get("csrf_token", ""))
        require_admin(session)
        repo = form.get("repo", "")
        if repo not in await policy_repos():
            raise HTTPException(404, "no such repo, or SF is off for it")
        context = await policy_context(repo)
        if "original_policy" not in context:
            return await page_for(request, session, "policy.html", context)
        new_p, new_c, problems = await proposed(form)
        original_p = form.get("original_policy", "").replace("\r\n", "\n")
        original_c = form.get("original_config", "").replace("\r\n", "\n")
        if form.get("mode") != "yaml":
            context["form"] = {k: form.get(k, "") for k in (context.get("form") or {})}
        context |= {
            # What the page started from, so the proposal is checked against it.
            "original_policy": original_p, "original_config": original_c,
            "base_policy": form.get("base_policy", ""), "base_config": form.get("base_config", ""),
            "policy_text": new_p, "config_text": new_c, "mode": form.get("mode", "form"),
            "problems": problems,
            "preview": {
                "policy": policy_editor.changes(original_p, new_p),
                "config": policy_editor.changes(original_c, new_c),
                "policy_diff": policy_editor.diff_rows(
                    policy_editor.diff(original_p, new_p, POLICY_PATH)),
                "config_diff": policy_editor.diff_rows(
                    policy_editor.diff(original_c, new_c,
                                       policy_editor.CONFIG_PATH)),
            },
        }  # fmt: skip
        return await page_for(request, session, "policy.html", context)

    @app.post("/admin/policy/propose")
    async def policy_propose(request: Request) -> Response:
        """Open (or update) the repo's policy PR with the previewed files."""
        session = await require(request)
        form = {k: v for k, v in (await request.form()).items() if isinstance(v, str)}
        check_csrf(request, session.csrf_token, form.get("csrf_token", ""))
        require_admin(session)
        repo = form.get("repo", "")
        if repo not in await policy_repos():
            raise HTTPException(404, "no such repo, or SF is off for it")
        new_p, new_c, problems = await proposed(form | {"mode": "yaml"})
        if problems:
            raise HTTPException(400, "the files don't pass the checks: " + "; ".join(problems))
        original_p = form.get("original_policy", "").replace("\r\n", "\n")
        original_c = form.get("original_config", "").replace("\r\n", "\n")
        files = {path: text for path, text, was in ((POLICY_PATH, new_p, original_p),
                 (policy_editor.CONFIG_PATH, new_c, original_c)) if text != was}  # fmt: skip
        if not files:
            return RedirectResponse(policy_url(repo), status_code=303)
        base = {POLICY_PATH: form.get("base_policy", ""),
                policy_editor.CONFIG_PATH: form.get("base_config", "")}  # fmt: skip
        payload = {"repo": repo, "by": session.user.username, "files": files,
                   "base": {p: base[p] for p in files},
                   "note": form.get("note", "")[:2000]}  # fmt: skip
        key = "policy.propose:" + content_hash(repr(sorted(payload.items())))
        await queue.enqueue("policy.propose", payload, key=key, max_attempts=3)
        log.info("policy change for %s proposed by %s", repo, session.user.username)
        return RedirectResponse(policy_url(repo, "queued=1"), status_code=303)

    @app.post("/admin/repos/switch")
    async def switch_repo(
        request: Request,
        repo: Annotated[str, Form()] = "",
        on: Annotated[str, Form()] = "",
        csrf_token: Annotated[str, Form()] = "",
    ) -> Response:
        """An admin turns SF off for a repo (no polling, its jobs wait) or on again."""
        session = await require(request)
        check_csrf(request, session.csrf_token, csrf_token)
        require_admin(session)
        if repo not in await known_repos():
            raise HTTPException(404, "no such repo")
        if on == "1":
            if await disabled.enable(repo):
                log.warning("SF turned on for %s by %s", repo, session.user.username)
        elif await disabled.disable(repo, by=session.user.username):
            log.warning("SF turned off for %s by %s", repo, session.user.username)
        return RedirectResponse("/admin#repos-h", status_code=303)

    @app.post("/admin/foreign/{sha}/acknowledge")
    async def acknowledge(
        request: Request, sha: str, csrf_token: Annotated[str, Form()] = ""
    ) -> Response:
        """An admin accepts a foreign commit (or reverted it first): merging may go on."""
        session = await require(request)
        check_csrf(request, session.csrf_token, csrf_token)
        require_admin(session)
        pending = [f for f in await foreign.unacknowledged() if f.sha == sha]
        if not pending:
            raise HTTPException(404, "no unacknowledged foreign commit with that SHA")
        await foreign.acknowledge(pending[0].repo, sha, by=session.user.username)
        log.warning("foreign commit %s acknowledged by %s", sha[:7], session.user.username)
        return RedirectResponse("/admin", status_code=303)

    return app


SETTINGS_NUMBERS = (
    ("max_parallel_tasks", "Coder runs at once", "across every repo"),
    ("workers", "Workers", "jobs worked on at once"),
    ("digest_hour", "Daily digest at", "local hour, 0 to 23"),
)


class SettingsFormError(ValueError):
    """The settings form can't be read as settings: say what to fix."""


def settings_url(scope: str, query: str) -> str:
    return f"/settings?{f'scope={quote(scope, safe="")}&' if scope else ''}{query}"


def settings_values(settings: FactorySettings | RepoSettings, known: set[str]) -> dict[str, str]:
    """The form's fields for these settings: `r.<role>.<i>.route|model|budget`,
    `fallback.<i>.…` and the numbers. A route is `backend:model` when the page offers that
    model, else `backend:*` with the model typed in."""
    values: dict[str, str] = {}

    def put(prefix: str, routes: list[Any]) -> None:
        for i, r in enumerate(routes):
            route = f"{r.backend.value}:{r.model or ''}"
            if route not in known:
                route = f"{r.backend.value}:{OTHER}"
                values[f"{prefix}.{i}.model"] = r.model or ""
            values[f"{prefix}.{i}.route"] = route
            values[f"{prefix}.{i}.budget"] = "" if r.budget_usd is None else f"{r.budget_usd:g}"

    for role, routes in settings.roles.items():
        put(f"r.{role.value}", routes)
    if isinstance(settings, FactorySettings):
        put("fallback", settings.fallback)
        for name in PINNABLE:
            values[name] = str(getattr(settings, name))
    return values


def settings_data(
    form: dict[str, str], scope: str, current: Snapshot, pins: dict[str, int]
) -> dict[str, Any]:
    """The settings the form describes. A pinned number keeps its saved value, and so do
    the routes of roles the page doesn't show (not run yet: triage, the critics)."""

    def routes(prefix: str) -> list[dict[str, Any]]:
        found = []
        for i in range(MAX_ROUTES):
            backend, _, model = form.get(f"{prefix}.{i}.route", "").strip().partition(":")
            if not backend:
                continue
            if model == OTHER:
                model = form.get(f"{prefix}.{i}.model", "").strip()
                if not model:
                    role = prefix.removeprefix("r.").replace("_", " ")
                    raise SettingsFormError(f"{role}, route {i + 1}: type the model's name")
            budget = form.get(f"{prefix}.{i}.budget", "").strip().lstrip("$")
            found.append({"backend": backend, "model": model or None,
                          "budget_usd": budget or None})  # fmt: skip
        return found

    saved = current.factory if scope == FACTORY else current.repos.get(scope, RepoSettings())
    data: dict[str, Any] = {"roles": {
        r.value: routes(f"r.{r.value}") if r in ACTIVE_ROLES
        else [x.model_dump(mode="json") for x in saved.roles.get(r, [])]
        for r in AgentRole
    }}  # fmt: skip
    if scope == FACTORY:
        data["fallback"] = routes("fallback")
        for name in PINNABLE:
            saved = getattr(current.factory, name)
            data[name] = saved if name in pins else form.get(name, "").strip() or saved
    return data


def settings_error(error: Any) -> str:
    """`roles.coder.1.budget_usd: …` → `coder, route 2, budget: …`."""
    parts: list[str] = []
    for part in error["loc"]:
        if part == "roles":
            continue
        if isinstance(part, int):
            parts.append(f"route {part + 1}")
        else:
            parts.append(str(part).replace("_usd", "").replace("_", " "))
    msg = str(error["msg"]).removeprefix("Value error, ")
    return f"{', '.join(parts)}: {msg}" if parts else msg


class _Server(uvicorn.Server):
    """`sf serve` handles SIGINT and SIGTERM itself and stops through an asyncio.Event."""

    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield


def bind(host: str, port: int) -> socket.socket:
    """Binds the listening socket up front, so a port in use is an ordinary OSError."""
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind((host, port))
    except OSError:
        sock.close()
        raise
    sock.set_inheritable(True)
    return sock


async def run_web(
    app: FastAPI,
    sock: socket.socket,
    *,
    stop: asyncio.Event,
    sessions: SessionStore | None = None,
    changes: Changes | None = None,
) -> None:
    """Serves the UI on an already bound socket until `stop` is set. Purges expired sessions
    every hour when given the session store. Closing `changes` ends the live streams, which
    would otherwise keep the server from stopping."""
    server = _Server(uvicorn.Config(app, log_level="warning", lifespan="off", proxy_headers=False))

    async def stopper() -> None:
        await stop.wait()
        if changes is not None:
            changes.close()
        server.should_exit = True

    async def purger() -> None:
        assert sessions is not None
        while not stop.is_set():
            with contextlib.suppress(Exception):
                if n := await sessions.purge_expired():
                    log.info("purged %d expired sessions", n)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=3600)

    host, port = sock.getsockname()[:2]
    log.info("factory UI on http://%s:%d", f"[{host}]" if ":" in host else host, port)
    helpers = [asyncio.create_task(stopper(), name="web-stop")]
    if sessions is not None:
        helpers.append(asyncio.create_task(purger(), name="web-purge"))
    try:
        await server.serve(sockets=[sock])
    finally:
        for task in helpers:
            task.cancel()
        sock.close()
