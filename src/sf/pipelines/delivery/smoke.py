"""Smoke checks against deployed environments (ARCHITECTURE.md §5.6).

Once every task of a feature is deployed, SF itself sends each of the spec's smoke checks
to every environment the feature deployed to and compares the answer with what the check
expects: no agent, no sandbox. A deploy that just finished may still be warming up, so a
check that fails is tried again a few times before it counts as failed.

Where an environment is reached: its `url` in `.factory/config.yaml`, else the URL its
deployment reported to GitHub. With neither, or with `smoke: false`, its checks are
skipped, and the report says why: a skipped check doesn't fail the feature.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Literal

import httpx
from pydantic import BaseModel

from sf.models.config import FactoryConfig
from sf.models.smoke import SmokeCheck
from sf.pipelines.delivery.deploys import EnvDeploy

log = logging.getLogger(__name__)

BODY_LIMIT = 65536  # read at most this much of an answer
EXCERPT = 600  # of a failed answer's body, for the report

SmokeStatus = Literal["passed", "failed", "skipped"]


class SmokeTarget(BaseModel):
    """One environment the feature deployed to, and how to reach it."""

    env: str
    url: str | None = None
    headers: dict[str, str] = {}
    skip: str = ""  # why its checks can't run there


class SmokeResult(BaseModel):
    id: str
    title: str
    env: str
    status: SmokeStatus
    request: str
    url: str = ""
    code: int | None = None
    ms: int | None = None
    attempts: int = 0
    detail: str = ""  # what didn't match, or why it was skipped
    body: str = ""  # the answer's start, when it failed


def targets(deploys: list[dict[str, EnvDeploy]], config: FactoryConfig | None,
            config_error: str = "") -> list[SmokeTarget]:  # fmt: skip
    """The environments the feature's tasks deployed to, with where each is reached:
    the repo's config first, else the newest URL a deployment there reported."""
    found: dict[str, str | None] = {}
    for task in deploys:
        for env, d in task.items():
            if d.env_url or env not in found:
                found[env] = d.env_url or found.get(env)
    out: list[SmokeTarget] = []
    for env in sorted(found):
        settings = config.environments.get(env) if config else None
        url = (settings.url if settings else None) or found[env]
        if config_error:
            out.append(
                SmokeTarget(env=env, skip=f".factory/config.yaml can't be read: {config_error}")
            )
        elif settings and not settings.smoke:
            out.append(SmokeTarget(env=env, skip="smoke checks are off for this environment"))
        elif not url:
            why = (f"no address: set `environments.{env}.url` in .factory/config.yaml, or have "
                   "the deploy report one")  # fmt: skip
            out.append(SmokeTarget(env=env, skip=why))
        else:
            headers, missing = settings.resolved_headers() if settings else ({}, [])
            skip = (f"{', '.join(missing)} isn't set in the factory's environment"
                    if missing else "")  # fmt: skip
            out.append(SmokeTarget(env=env, url=url, headers=headers, skip=skip))
    return out


def _subset(expected: Any, actual: Any, where: str = "") -> str | None:
    """Where `actual` differs from `expected`: every key of an expected object must be
    there with a matching value; lists and plain values must be equal."""
    if isinstance(expected, dict):
        if not isinstance(actual, dict):
            return f"{where or 'the body'} isn't an object"
        for key, value in expected.items():  # pyright: ignore[reportUnknownVariableType]
            at = f"{where}.{key}" if where else str(key)  # pyright: ignore[reportUnknownArgumentType]
            if key not in actual:
                return f"`{at}` is missing"
            if problem := _subset(value, actual[key], at):
                return problem
        return None
    if expected != actual:
        got, wanted = json.dumps(actual)[:120], json.dumps(expected)
        return f"`{where or 'the body'}` is {got}, expected {wanted}"
    return None


class SmokeRunner:
    def __init__(
        self,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout_s: float = 10,
        attempts: int = 3,
        wait_s: float = 10,
    ) -> None:
        self.transport = transport
        self.timeout_s = timeout_s
        self.attempts = attempts
        self.wait_s = wait_s

    async def run(self, checks: list[SmokeCheck], where: list[SmokeTarget]) -> list[SmokeResult]:
        if not checks:
            return []
        if not where:
            return [SmokeResult(id=c.id, title=c.title, env="—", status="skipped",
                                request=c.request,
                                detail="the feature deployed to no environment")
                    for c in checks]  # fmt: skip
        out: list[SmokeResult] = []
        by_env = {t.env: t for t in where}
        async with httpx.AsyncClient(transport=self.transport, timeout=self.timeout_s,
                                     follow_redirects=False) as client:  # fmt: skip
            for check in checks:
                for env in check.envs or sorted(by_env):
                    target = by_env.get(env)
                    if target is None:
                        why = f"the feature didn't deploy to {env}"
                        out.append(SmokeResult(id=check.id, title=check.title, env=env,
                                               status="skipped", request=check.request,
                                               detail=why))  # fmt: skip
                    elif target.skip or not target.url:
                        out.append(SmokeResult(id=check.id, title=check.title, env=env,
                                               status="skipped", request=check.request,
                                               detail=target.skip or "no address"))  # fmt: skip
                    else:
                        out.append(await self._check(client, check, target))
        log.info("smoke checks: %s", ", ".join(f"{r.id}@{r.env} {r.status}" for r in out))
        return out

    async def _check(self, client: httpx.AsyncClient, check: SmokeCheck,
                     target: SmokeTarget) -> SmokeResult:  # fmt: skip
        assert target.url is not None
        url = target.url + check.path
        result = SmokeResult(id=check.id, title=check.title, env=target.env, status="failed",
                             request=check.request, url=url)  # fmt: skip
        for attempt in range(1, self.attempts + 1):
            if attempt > 1:
                await asyncio.sleep(self.wait_s)
            result = await self._once(client, check, target, url, attempt)
            if result.status == "passed":
                break
        return result

    async def _once(self, client: httpx.AsyncClient, check: SmokeCheck, target: SmokeTarget,
                    url: str, attempt: int) -> SmokeResult:  # fmt: skip
        base = {"id": check.id, "title": check.title, "env": target.env, "request": check.request,
                "url": url, "attempts": attempt}  # fmt: skip
        started = time.monotonic()
        try:
            async with client.stream(
                check.method, url, headers={**target.headers, **check.headers},
                json=check.body if check.body is not None else None,
            ) as response:  # fmt: skip
                raw = b""
                async for chunk in response.aiter_bytes():
                    raw += chunk
                    if len(raw) >= BODY_LIMIT:
                        break
        except httpx.HTTPError as exc:
            return SmokeResult(**base, status="failed",
                               detail=f"no answer: {type(exc).__name__}: {exc}"[:300])  # fmt: skip
        ms = int((time.monotonic() - started) * 1000)
        text = raw[:BODY_LIMIT].decode("utf-8", errors="replace")
        problem = self._compare(check, response.status_code, text)
        return SmokeResult(**base, status="failed" if problem else "passed",
                           code=response.status_code, ms=ms, detail=problem or "",
                           body=text[:EXCERPT] if problem else "")  # fmt: skip

    @staticmethod
    def _compare(check: SmokeCheck, code: int, text: str) -> str | None:
        expect = check.expect
        if code != expect.status:
            return f"status {code}, expected {expect.status}"
        if expect.json_ is not None:
            try:
                body = json.loads(text)
            except ValueError:
                return "the body isn't JSON"
            if problem := _subset(expect.json_, body):
                return problem
        if expect.contains is not None and expect.contains not in text:
            return f"the body doesn't contain {expect.contains!r}"
        return None
