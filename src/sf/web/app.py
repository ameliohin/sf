"""The factory UI (ARCHITECTURE.md §8.7): FastAPI with server-rendered Jinja pages.

Roadmap 3.1: accounts, login and sessions, and a read-only list of features. Every
state-changing route takes the CSRF token and checks it with `check_csrf`.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import socket
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import quote

import uvicorn
from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from sf.accounts import Session, SessionStore, UserStore
from sf.db import Pool
from sf.orchestrator.feature import FeatureStore
from sf.web.security import (
    CSRF_COOKIE,
    LoginThrottle,
    check_csrf,
    new_csrf_token,
    safe_next,
    security_headers,
)

log = logging.getLogger(__name__)

HERE = Path(__file__).parent
SESSION_COOKIE = "sf_session"


class LoginRequired(Exception):
    pass


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else ""


def create_app(
    pool: Pool,
    *,
    secure_cookies: bool = False,
    session_ttl: timedelta = timedelta(days=30),
    throttle: LoginThrottle | None = None,
) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    users = UserStore(pool)
    sessions = SessionStore(pool, ttl=session_ttl)
    features = FeatureStore(pool)
    throttle = throttle or LoginThrottle()
    templates = Jinja2Templates(directory=HERE / "templates")
    templates.env.filters["when"] = lambda dt: dt.strftime("%Y-%m-%d %H:%M") if dt else ""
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
            {"session": session, "csrf_token": csrf, **context},
            status_code=status_code,
        )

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
        token = await sessions.create(user, user_agent=request.headers.get("user-agent", ""), ip=ip)
        response = RedirectResponse(safe_next(next), status_code=303)
        response.set_cookie(
            SESSION_COOKIE, token, max_age=int(session_ttl.total_seconds()), httponly=True,
            samesite="lax", secure=secure_cookies, path="/",
        )  # fmt: skip
        response.delete_cookie(CSRF_COOKIE, path="/login")
        log.info("%s logged in from %s", user.username, ip)
        return response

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
        await require(request)
        return page(request, "features.html", {"features": await features.recent()})

    return app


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
) -> None:
    """Serves the UI on an already bound socket until `stop` is set. Purges expired sessions
    every hour when given the session store."""
    server = _Server(uvicorn.Config(app, log_level="warning", lifespan="off", proxy_headers=False))

    async def stopper() -> None:
        await stop.wait()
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
