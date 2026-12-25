"""Smoke checks (roadmap 4.3): the spec's HTTP checks, sent by SF to every environment a
feature deployed to once it is deployed, and part of its verification."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

import httpx
import pytest

from sf.db import Pool
from sf.jobs.queue import JobQueue
from sf.models.config import FactoryConfig
from sf.models.smoke import parse_smoke
from sf.models.spec import parse_spec
from sf.orchestrator.feature import FeatureStore
from sf.orchestrator.notes import NoteStore
from sf.orchestrator.planning import PlanningFlow
from sf.orchestrator.tasks import TaskState, TaskStore
from sf.pipelines.delivery.deploys import EnvDeploy
from sf.pipelines.delivery.smoke import SmokeRunner, SmokeTarget, targets
from sf.pipelines.delivery.verifier import followups, render_report
from sf.pipelines.planning.spec_validation import validate_spec
from tests.test_feature_actions import act, as_user
from tests.test_repos import ui
from tests.test_spec_writer import repo as repo
from tests.test_spec_writer import spec, write
from tests.test_verifier import ACS, REPO, TESTS, Judge, SandboxTests, verifier, verifying

CHECKS = """
```yaml
- id: SC-1
  title: DB status answers
  request: get /db/status
  expect:
    json: {db: ok}
- id: SC-2
  title: Home shows favorites
  request: GET /
  expect:
    contains: Favorites
  envs: [staging]
```
"""


def with_smoke(section: str, acs: str = ACS) -> str:
    return spec(feature=3, acs=acs).replace(
        "## Affected packages", f"## Smoke checks\n{section}\n## Affected packages"
    )


# ---- the spec section -------------------------------------------------------------------


def test_smoke_checks_are_read_from_the_spec() -> None:
    checks, issues = parse_smoke(parse_spec(with_smoke(CHECKS)).sections["smoke checks"])
    assert issues == []
    assert [(c.id, c.method, c.path, c.envs) for c in checks] == [
        ("SC-1", "GET", "/db/status", []), ("SC-2", "GET", "/", ["staging"]),
    ]  # fmt: skip
    assert checks[0].expect.status == 200 and checks[0].expect.json_ == {"db": "ok"}
    indented = "  ```yaml\n  - id: SC-1\n    title: T\n    request: HEAD /\n  ```\n"
    assert [c.request for c in parse_smoke(indented)[0]] == ["HEAD /"]
    assert parse_smoke(None) == ([], []) and parse_smoke("\n") == ([], [])
    assert parse_smoke("```yaml\n```\n") == ([], [])


@pytest.mark.parametrize(
    ("section", "problem"),
    [
        ("- id: SC-1", "one fenced ```yaml list"),
        ("```yaml\nid: SC-1\n```", "a YAML list"),
        ("```yaml\n- id: SC-1\n  title: T\n  request: GET https://evil.example/x\n```",
         "holds no address"),
        ("```yaml\n- id: SC-1\n  title: T\n  request: TRACE /\n```", "the method one of"),
        ("```yaml\n- id: check\n  title: T\n  request: GET /\n```", "must look like SC-1"),
        ("```yaml\n- id: SC-1\n  title: T\n  request: GET /\n  expect: {status: 99}\n```",
         "expect.status"),
        ("```yaml\n- id: SC-1\n  title: T\n  request: GET /\n  retries: 3\n```", "retries"),
        ("```yaml\n- {id: SC-1, title: T, request: GET /}\n"
         "- {id: SC-1, title: U, request: GET /a}\n```", "SC-1 appears more than once"),
        ("```yaml\n- [unclosed\n```", "aren't valid YAML"),
    ],
)  # fmt: skip
def test_a_broken_smoke_section_fails_spec_validation(section: str, problem: str) -> None:
    issues = validate_spec(parse_spec(with_smoke(section)))
    assert any(i.code == "spec.smoke" and problem in i.message for i in issues), issues


def test_environments_in_the_repo_config(monkeypatch: pytest.MonkeyPatch) -> None:
    config = FactoryConfig.from_yaml(
        "environments:\n  staging:\n    url: https://staging.example.com/\n"
        "    headers: {Authorization: 'Bearer ${SF_SMOKE_TOKEN}', X-From: sf}\n"
        "  production: {smoke: false}\n"
    )
    staging = config.environments["staging"]
    assert staging.url == "https://staging.example.com"
    monkeypatch.delenv("SF_SMOKE_TOKEN", raising=False)
    assert staging.resolved_headers() == ({"Authorization": "Bearer ", "X-From": "sf"},
                                          ["SF_SMOKE_TOKEN"])  # fmt: skip
    monkeypatch.setenv("SF_SMOKE_TOKEN", "t0k")
    assert staging.resolved_headers()[0]["Authorization"] == "Bearer t0k"
    with pytest.raises(ValueError, match="only SF_SMOKE_"):
        FactoryConfig.from_yaml("environments:\n  s:\n    headers: {A: '${SF_GITHUB_KEY}'}\n")
    with pytest.raises(ValueError, match="http"):
        FactoryConfig.from_yaml("environments:\n  s: {url: ftp://x}\n")


def test_where_each_environment_is_reached(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SF_SMOKE_MISSING", raising=False)
    deploys = [
        {"staging": EnvDeploy(state="success", env_url="https://old.example"),
         "preview": EnvDeploy(state="success", url="https://github.com/log")},
        {"staging": EnvDeploy(state="success", env_url="https://new.example"),
         "production": EnvDeploy(state="success", env_url="https://prod.example"),
         "qa": EnvDeploy(state="success", env_url="https://qa.example")},
    ]  # fmt: skip
    config = FactoryConfig.from_yaml(
        "environments:\n  production: {smoke: false}\n  qa: {headers: {T: '${SF_SMOKE_MISSING}'}}\n"
    )
    found = {t.env: t for t in targets(deploys, config)}
    assert found["staging"].url == "https://new.example" and not found["staging"].skip
    assert "no address" in found["preview"].skip  # a log URL isn't an address
    assert found["production"].skip == "smoke checks are off for this environment"
    assert found["qa"].skip == "SF_SMOKE_MISSING isn't set in the factory's environment"
    config = FactoryConfig.from_yaml("environments:\n  staging: {url: 'https://cfg.example'}\n")
    assert {t.env: t.url for t in targets(deploys, config)}["staging"] == "https://cfg.example"
    broken = targets(deploys, None, config_error="bad yaml")
    assert all("config.yaml can't be read: bad yaml" in t.skip for t in broken)


# ---- running them ----------------------------------------------------------------------


class Service:
    """A deployed service: answers by path, failing its first `flaky` requests."""

    def __init__(self, routes: dict[str, tuple[int, str]], *, flaky: int = 0,
                 down: bool = False) -> None:  # fmt: skip
        self.routes, self.flaky, self.down = routes, flaky, down
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.down:
            raise httpx.ConnectError("connection refused", request=request)
        if self.flaky:
            self.flaky -= 1
            return httpx.Response(503, text="starting")
        code, body = self.routes.get(request.url.path, (404, "not found"))
        return httpx.Response(code, text=body)


def runner(service: Service, attempts: int = 3) -> SmokeRunner:
    return SmokeRunner(transport=httpx.MockTransport(service), attempts=attempts, wait_s=0)


STAGING = SmokeTarget(env="staging", url="https://staging.example", headers={"T": "x"})
PROD = SmokeTarget(env="production", url="https://prod.example")


async def test_checks_pass_fail_and_are_skipped_per_environment() -> None:
    checks, _ = parse_smoke(CHECKS)
    service = Service({"/db/status": (200, json.dumps({"db": "ok", "ms": 3})),
                       "/": (200, "<h1>Notes</h1> Favorites")})  # fmt: skip
    results = await runner(service).run(checks, [STAGING, PROD])
    assert [(r.id, r.env, r.status) for r in results] == [
        ("SC-1", "production", "passed"), ("SC-1", "staging", "passed"),
        ("SC-2", "staging", "passed"),
    ]  # fmt: skip
    assert results[0].url == "https://prod.example/db/status" and results[0].code == 200
    assert service.requests[1].headers["T"] == "x" and results[1].attempts == 1

    service = Service({"/db/status": (200, json.dumps({"db": "down"})), "/": (500, "boom")})
    results = await runner(service, attempts=1).run(checks, [STAGING])
    assert [(r.status, r.detail) for r in results] == [
        ("failed", '`db` is "down", expected "ok"'), ("failed", "status 500, expected 200"),
    ]  # fmt: skip
    assert results[1].body == "boom"

    results = await runner(Service({})).run(checks, [PROD])
    assert (
        results[1].status == "skipped"
        and results[1].detail == "the feature didn't deploy to staging"
    )
    skipped = SmokeTarget(env="staging", skip="no address")
    assert (await runner(Service({})).run(checks[:1], [skipped]))[0].detail == "no address"
    nowhere = await runner(Service({})).run(checks, [])
    assert {r.status for r in nowhere} == {"skipped"}
    assert nowhere[0].detail == "the feature deployed to no environment"
    assert await runner(Service({})).run([], [STAGING]) == []


async def test_a_check_is_tried_again_while_the_deploy_warms_up() -> None:
    checks, _ = parse_smoke(CHECKS)
    service = Service({"/db/status": (200, '{"db": "ok"}')}, flaky=2)
    (result,) = await runner(service).run(checks[:1], [STAGING])
    assert result.status == "passed" and result.attempts == 3 and len(service.requests) == 3
    (down,) = await runner(Service({}, down=True), attempts=2).run(checks[:1], [STAGING])
    assert down.status == "failed" and down.attempts == 2
    assert down.detail.startswith("no answer: ConnectError") and down.code is None


async def test_what_the_body_must_hold() -> None:
    def check(expect: str) -> Any:
        return parse_smoke(f"```yaml\n- id: SC-1\n  title: T\n  request: GET /x\n"
                           f"  expect: {expect}\n```")[0]  # fmt: skip

    async def detail(expect: str, code: int, body: str) -> str:
        service = Service({"/x": (code, body)})
        return (await runner(service, attempts=1).run(check(expect), [STAGING]))[0].detail

    nested = '{"a": {"b": [1, 2]}, "extra": true}'
    assert await detail("{json: {a: {b: [1, 2]}}}", 200, nested) == ""
    assert await detail("{json: {a: {c: 1}}}", 200, nested) == "`a.c` is missing"
    assert await detail("{json: {a: {b: [1]}}}", 200, nested) == "`a.b` is [1, 2], expected [1]"
    assert await detail("{json: {a: 1}}", 200, "[1]") == "the body isn't an object"
    assert await detail("{json: {a: 1}}", 200, "<html>") == "the body isn't JSON"
    assert await detail("{status: 404}", 404, "") == ""
    assert await detail("{contains: Hello}", 200, "Bye") == "the body doesn't contain 'Hello'"


# ---- in the verification ----------------------------------------------------------------


async def test_a_failing_smoke_check_fails_the_verification(pool: Pool, repo: Path) -> None:
    write(repo, "apps/notes-cli/tests/test_list.py",
          TESTS + "\n# covers: F-3/AC-3\ndef test_help(): pass\n")  # fmt: skip
    v = verifier(pool, repo, SandboxTests(), Judge())
    v.smoke = runner(Service({"/db/status": (200, '{"db": "ok"}'), "/": (200, "no link")}),
                     attempts=1)  # fmt: skip
    result = await v.verify(4, REPO, feature=3, spec_path="s.md", spec_text=with_smoke(CHECKS),
                            smoke_targets=[STAGING])  # fmt: skip
    assert all(r.met for r in result.report) and not result.passed
    assert [(s.id, s.status) for s in result.smoke] == [("SC-1", "passed"), ("SC-2", "failed")]
    assert result.failing_ids() == ["SC-2@staging"]
    report = render_report(result)
    assert "every acceptance criterion is met, but smoke checks fail." in report
    assert (
        "| SC-2 | Home shows favorites | staging | ❌ failed | `GET /` → 200: the body " in report
    )
    assert "smoke check SC-2 (Home shows favorites) in staging" in followups(result)
    stored = await v.store.for_job(4)
    assert stored is not None and stored.smoke == result.smoke

    # A spec without smoke checks, or a check that couldn't run: the tests decide.
    plain = await v.verify(5, REPO, feature=3, spec_path="s.md", spec_text=with_smoke(""),
                           smoke_targets=[STAGING])  # fmt: skip
    assert plain.passed and plain.smoke == [] and "Smoke checks" not in render_report(plain)
    skipped = await v.verify(6, REPO, feature=3, spec_path="s.md", spec_text=with_smoke(CHECKS))
    assert skipped.passed and {s.status for s in skipped.smoke} == {"skipped"}


class Tasks:
    def __init__(self, *data: dict[str, Any], cancelled: dict[str, Any] | None = None) -> None:
        self.data = data
        self.cancelled = cancelled

    async def for_feature(self, repo: str, number: int) -> list[Any]:
        live: list[Any] = [type("T", (), {"data": d, "state": TaskState.MERGED})
                           for d in self.data]  # fmt: skip
        if self.cancelled:
            live.append(type("T", (), {"data": self.cancelled, "state": TaskState.CANCELLED}))
        return live


class Config:
    def __init__(self, text: str | None) -> None:
        self.text = text

    async def file(self, path: str, ref: str) -> tuple[str, str] | None:
        if path == ".factory/config.yaml" and self.text is not None:
            return self.text, "sha"
        return None


async def test_the_environments_come_from_the_feature_s_deploys(pool: Pool) -> None:
    def flow(tasks: Tasks, config: str | None) -> PlanningFlow:
        return PlanningFlow(FeatureStore(pool), cast(Any, None), cast(Any, None),
                            repos=lambda r: cast(Any, Config(config)),
                            tasks=cast(TaskStore, tasks))  # fmt: skip

    feature = cast(Any, type("F", (), {"repo": REPO, "number": 3}))
    deployed = {"deploy": {"staging": {"state": "success", "env_url": "https://s.example"}}}
    old = {"deploy": {"gone": {"state": "success", "env_url": "https://g.example"}}}
    found = await flow(Tasks(deployed, {}, cancelled=old), None)._smoke_targets(feature)
    assert [(t.env, t.url) for t in found] == [("staging", "https://s.example")]
    assert await flow(Tasks({}, {}), "environments: {}")._smoke_targets(feature) == []
    broken = await flow(Tasks(deployed), "environments: [")._smoke_targets(feature)
    assert broken[0].skip.startswith(".factory/config.yaml can't be read")
    wrong = await flow(Tasks(deployed), "environments: {staging: {url: ftp://x}}")._smoke_targets(
        feature
    )
    assert "can't be read" in wrong[0].skip


class Files:
    def __init__(self, files: dict[str, str]) -> None:
        self.files = files

    async def file(self, path: str, ref: str) -> tuple[str, str] | None:
        return (self.files[path], "sha") if path in self.files else None


async def test_a_feature_whose_smoke_check_fails_waits_for_a_person(pool: Pool, repo: Path) -> None:
    write(repo, "apps/notes-cli/tests/test_list.py",
          TESTS + "\n# covers: F-3/AC-3\ndef test_help(): pass\n")  # fmt: skip
    checker = verifier(pool, repo, SandboxTests(), Judge())
    checker.smoke = runner(Service({"/db/status": (503, "down")}), attempts=1)
    files = Files({"specs/3/spec.md": with_smoke(CHECKS)})
    deployed = {"deploy": {"staging": {"state": "success", "env_url": "https://s.example"}}}
    planning = PlanningFlow(FeatureStore(pool), JobQueue(pool), NoteStore(pool),
                            repos=lambda r: cast(Any, files), verifier=checker,
                            tasks=cast(TaskStore, Tasks(deployed)))  # fmt: skip
    await verifying(pool)
    result = await planning.verify(act("feature.verify", 3, repo=REPO))
    assert result["state"] == "blocked_human" and not result["passed"]
    history = await FeatureStore(pool).history(REPO, 3)
    assert history[-1].reason == (
        "verification: smoke check SC-1 fails in staging, smoke check SC-2 fails in staging"
    )
    (note,) = await NoteStore(pool).for_feature(REPO, 3)
    assert "Smoke checks against the deployed environments" in note.body

    async with ui(pool, [REPO]) as client:
        await as_user(pool, client, "alexander", admin=True)
        page = (await client.get("/features/3")).text
        assert "<h3>Smoke checks</h3>" in page and "https://s.example/db/status" in page
        assert "status 503, expected 200" in page and "smoke check SC-1" in page
