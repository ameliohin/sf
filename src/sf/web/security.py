"""Request security for the factory UI: CSRF, login throttling, safe redirects, headers."""

from __future__ import annotations

import hmac
import secrets
import time
from collections import deque
from collections.abc import Awaitable, Callable
from urllib.parse import urlsplit

from fastapi import HTTPException, Request
from starlette.responses import Response

CSRF_COOKIE = "sf_csrf"  # before login only; afterwards the token lives in the session
CSRF_FIELD = "csrf_token"
CSRF_HEADER = "x-csrf-token"  # HTMX requests send it from <body hx-headers>

CSP = (
    "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self';"
    " frame-ancestors 'none'; base-uri 'none'; form-action 'self'; object-src 'none'"
)


def new_csrf_token() -> str:
    return secrets.token_urlsafe(32)


def check_csrf(request: Request, expected: str | None, provided: str | None) -> None:
    """Rejects a state-changing request whose CSRF token doesn't match, or that comes from
    another origin. `expected` is the session's token, or the pre-login cookie."""
    origin = request.headers.get("origin")
    if origin and origin != "null" and urlsplit(origin).netloc != request.headers.get("host"):
        raise HTTPException(403, "cross-origin request refused")
    provided = provided or request.headers.get(CSRF_HEADER)
    if not expected or not provided or not hmac.compare_digest(expected, provided):
        raise HTTPException(403, "the form expired: reload the page and try again")


def safe_next(target: str | None, default: str = "/") -> str:
    """A local path to go to after login. Anything that could leave the site is refused."""
    if not target or not target.startswith("/") or target.startswith(("//", "/\\")):
        return default
    parts = urlsplit(target)
    if parts.scheme or parts.netloc:
        return default
    return target


class LoginThrottle:
    """Refuses logins after too many recent failures for one username or one address.

    In memory: a restart clears it, which is fine for slowing down guessing.
    """

    def __init__(
        self,
        *,
        per_user: int = 5,
        per_ip: int = 20,
        window_s: float = 15 * 60,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.limits = {"user": per_user, "ip": per_ip}
        self.window_s = window_s
        self.clock = clock
        self._failures: dict[tuple[str, str], deque[float]] = {}

    def _keys(self, username: str, ip: str) -> list[tuple[str, str]]:
        return [("user", username.strip().lower()), ("ip", ip)]

    def _recent(self, key: tuple[str, str]) -> deque[float]:
        times = self._failures.get(key)
        if times is None:
            return deque()
        cutoff = self.clock() - self.window_s
        while times and times[0] <= cutoff:
            times.popleft()
        if not times:
            del self._failures[key]
        return times

    def blocked(self, username: str, ip: str) -> bool:
        return any(len(self._recent(k)) >= self.limits[k[0]] for k in self._keys(username, ip))

    def failure(self, username: str, ip: str) -> None:
        now = self.clock()
        for key in self._keys(username, ip):
            self._recent(key)
            self._failures.setdefault(key, deque()).append(now)

    def success(self, username: str) -> None:
        self._failures.pop(("user", username.strip().lower()), None)


async def security_headers(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    response = await call_next(request)
    response.headers.setdefault("Content-Security-Policy", CSP)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    if not request.url.path.startswith("/static/"):
        response.headers.setdefault("Cache-Control", "no-store")  # pages show private data
    return response
