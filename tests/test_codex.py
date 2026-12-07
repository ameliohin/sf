from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel, Field

from sf.agents.base import (
    AgentError,
    AgentRequest,
    AgentResult,
    AgentUnavailable,
    ToolPolicy,
    Usage,
)
from sf.agents.codex import (
    CODEX_HOME,
    RUN_DIR,
    CodexAuth,
    CodexBackend,
    codex_auth,
    strict_schema,
)
from sf.agents.router import RoutingBackend, parse_routes
from sf.models.config import AgentRole, Backend
from sf.sandbox import ExecResult, Mount


class Answer(BaseModel):
    verdict: str
    findings: list[str] = Field(default_factory=list[str])
    note: str | None = None


def stream(*events: dict[str, Any]) -> bytes:
    return "\n".join(json.dumps(e) for e in events).encode() + b"\nnot json\n"


OK = stream(
    {"type": "thread.started", "thread_id": "t1"},
    {"type": "turn.started"},
    {"type": "item.completed", "item": {"id": "i0", "type": "command_execution"}},
    {"type": "item.completed", "item": {"id": "i1", "type": "agent_message",
                                        "text": '{"verdict": "ok", "findings": [], "note": null}'}},
    {"type": "turn.completed", "usage": {"input_tokens": 1200, "cached_input_tokens": 800,
                                         "output_tokens": 90}},
)  # fmt: skip


class FakeSandbox:
    isolated = True

    def __init__(self, stdout: bytes, *, returncode: int = 0) -> None:
        self.stdout, self.returncode = stdout, returncode
        self.calls: list[dict[str, Any]] = []

    async def exec(self, argv: list[str], **kw: Any) -> ExecResult:
        schema = next((m.host / "schema.json" for m in kw["mounts"] if m.target == RUN_DIR), None)
        loaded = json.loads(schema.read_text()) if schema else None
        self.calls.append({"argv": argv, **kw, "schema": loaded})
        return ExecResult(self.returncode, self.stdout, b"")


def request(tmp_path: Path, tools: ToolPolicy = ToolPolicy.READ_ONLY) -> AgentRequest:
    return AgentRequest(role=AgentRole.CODE_REVIEWER, prompt="Review it.", workdir=tmp_path,
                        tools=tools, output_schema=Answer)  # fmt: skip


async def test_codex_run_reads_the_answer_from_the_event_stream(tmp_path: Path) -> None:
    sandbox = FakeSandbox(OK)
    home = Mount(tmp_path / "home", CODEX_HOME, read_only=False)
    backend = CodexBackend(
        sandbox, runs_dir=tmp_path / "runs", models={AgentRole.CODE_REVIEWER: "gpt-x"},
        auth=lambda: CodexAuth(env={"CODEX_HOME": str(CODEX_HOME)}, mounts=[home]),
    )  # fmt: skip
    result = await backend.run(request(tmp_path))
    assert result.backend == Backend.CODEX and result.output == Answer(verdict="ok")
    assert (result.usage.input_tokens, result.usage.output_tokens) == (1200, 90)
    assert result.usage.cost_usd == 0.0
    [call] = sandbox.calls
    argv = call["argv"]
    assert argv[:2] == ["codex", "exec"] and argv[-1] == "-"
    for flag in ("--json", "--ephemeral", "--ignore-user-config", "--ignore-rules",
                 "--dangerously-bypass-approvals-and-sandbox"):  # fmt: skip
        assert flag in argv
    assert argv[argv.index("--model") + 1] == "gpt-x"
    assert argv[argv.index("--output-schema") + 1] == str(RUN_DIR / "schema.json")
    assert call["read_only"] is True  # a read-only role can't write the workspace
    assert call["env"] == {"CODEX_HOME": str(CODEX_HOME)} and home in call["mounts"]
    assert call["stdin"].decode().endswith("Review it.")
    assert "code_reviewer agent of Software Factory" in call["stdin"].decode()
    schema = call["schema"]
    assert schema["required"] == ["verdict", "findings", "note"]
    assert schema["additionalProperties"] is False
    assert "default" not in json.dumps(schema)
    assert result.transcript_path and result.transcript_path.read_bytes() == OK


async def test_codex_failures(tmp_path: Path) -> None:
    def failing(message: str) -> FakeSandbox:
        failed = {"type": "turn.failed", "error": {"message": message}}
        return FakeSandbox(stream({"type": "error", "message": "x"}, failed))

    runs = tmp_path / "runs"
    with pytest.raises(AgentUnavailable, match="401 Unauthorized"):
        await CodexBackend(failing("unexpected status 401 Unauthorized"), runs_dir=runs).run(
            request(tmp_path)
        )
    with pytest.raises(AgentUnavailable, match="usage limit"):
        await CodexBackend(failing("You've hit your usage limit"), runs_dir=runs).run(
            request(tmp_path)
        )
    with pytest.raises(AgentError, match="context window") as info:
        await CodexBackend(failing("context window exceeded"), runs_dir=runs).run(request(tmp_path))
    assert not isinstance(info.value, AgentUnavailable)
    crashed = FakeSandbox(b"", returncode=1)
    with pytest.raises(AgentError, match="exit 1"):
        await CodexBackend(crashed, runs_dir=runs).run(request(tmp_path))
    bad = FakeSandbox(OK.replace(b'\\"verdict\\": \\"ok\\", ', b""))
    with pytest.raises(AgentError, match="invalid structured output"):
        await CodexBackend(bad, runs_dir=runs).run(request(tmp_path))
    sandbox = FakeSandbox(OK)
    sandbox.isolated = False
    with pytest.raises(AgentError, match="Docker sandbox"):
        await CodexBackend(sandbox, runs_dir=runs).run(request(tmp_path))


async def test_coder_role_gets_a_writable_workspace(tmp_path: Path) -> None:
    sandbox = FakeSandbox(OK)
    await CodexBackend(sandbox, runs_dir=tmp_path / "runs").run(
        request(tmp_path, ToolPolicy.EDIT_AND_SHELL)
    )
    assert sandbox.calls[0]["read_only"] is False
    assert "--model" not in sandbox.calls[0]["argv"]  # Codex's default model


def test_codex_auth(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CODEX_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    with pytest.raises(AgentUnavailable, match="codex login"):
        codex_auth(tmp_path)
    (tmp_path / "auth.json").write_text("{}")
    auth = codex_auth(tmp_path)
    assert auth.env == {"CODEX_HOME": str(CODEX_HOME)}
    assert auth.mounts == [Mount(tmp_path, CODEX_HOME, read_only=False)]
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    assert codex_auth(tmp_path).env == {"CODEX_API_KEY": "sk-test"}


def test_strict_schema_nested() -> None:
    class Inner(BaseModel):
        a: int = 1

    class Outer(BaseModel):
        items: list[Inner] = []

    schema = strict_schema(Outer.model_json_schema())
    inner = schema["$defs"]["Inner"]
    assert inner["required"] == ["a"] and inner["additionalProperties"] is False
    assert schema["required"] == ["items"]


class StubBackend:
    def __init__(self, name: Backend, error: Exception | None = None) -> None:
        self.name, self.error = name, error
        self.calls = 0

    async def run(self, request: AgentRequest) -> AgentResult:
        self.calls += 1
        if self.error:
            raise self.error
        return AgentResult(backend=self.name, output="ok", changed_files=[], usage=Usage())


async def test_routing_falls_back_only_when_a_backend_is_unavailable(tmp_path: Path) -> None:
    assert parse_routes(" code_reviewer=codex , plan_critic=codex+claude") == {
        AgentRole.CODE_REVIEWER: [Backend.CODEX],
        AgentRole.PLAN_CRITIC: [Backend.CODEX, Backend.CLAUDE],
    }
    with pytest.raises(ValueError):
        parse_routes("code_reviewer")
    claude = StubBackend(Backend.CLAUDE)
    codex = StubBackend(Backend.CODEX, AgentUnavailable("over quota"))
    router = RoutingBackend(
        {Backend.CLAUDE: claude, Backend.CODEX: codex}, sandbox=FakeSandbox(OK),
        routes=parse_routes("code_reviewer=codex"),
    )  # fmt: skip
    assert router.order(AgentRole.CODE_REVIEWER) == [Backend.CODEX, Backend.CLAUDE]
    assert router.order(AgentRole.CODER) == [Backend.CLAUDE]
    result = await router.run(request(tmp_path))
    assert result.backend == Backend.CLAUDE and (codex.calls, claude.calls) == (1, 1)

    codex.error = AgentError("the run crashed")  # the run's own failure: no fallback
    with pytest.raises(AgentError, match="crashed"):
        await router.run(request(tmp_path))
    assert claude.calls == 1

    only_codex = RoutingBackend({Backend.CODEX: codex}, sandbox=FakeSandbox(OK),
                                routes={}, fallback=[Backend.CLAUDE])  # fmt: skip
    with pytest.raises(AgentUnavailable, match="no backend"):
        await only_codex.run(request(tmp_path))
