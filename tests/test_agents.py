from __future__ import annotations

import json
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import pytest
from pydantic import BaseModel

from sf.agents.base import AgentError, AgentRequest, AgentResult, ToolPolicy, Usage
from sf.agents.claude import ClaudeBackend, claude_auth_env
from sf.github.client import GitHubClient
from sf.jobs.queue import Job, JobStatus
from sf.models.config import AgentRole, Backend
from sf.orchestrator.handlers import PingAnswer, make_handlers, strip_greeting
from sf.sandbox import DockerSandbox, LocalSandbox, Mount
from sf.workspace import RepoMirror

# A stand-in for `claude -p`: the prompt (stdin) says what to do.
FAKE_CLAUDE = r"""#!PYTHON
import json, sys, time, pathlib
prompt = sys.stdin.read().strip()
args = sys.argv[1:]
def emit(obj): print(json.dumps(obj), flush=True)
emit({"type": "system", "subtype": "init", "args": args})
if prompt == "hang":
    time.sleep(30)
if prompt == "crash":
    print("boom", file=sys.stderr); sys.exit(3)
if prompt == "edit":
    pathlib.Path("README.md").write_text("changed\n")
    pathlib.Path("new.txt").write_text("new\n")
emit({"type": "assistant", "message": {"content": [{"type": "text", "text": "working"}]}})
result = {
    "type": "result", "subtype": "success", "is_error": False, "result": "plain answer",
    "total_cost_usd": 0.0123, "duration_ms": 1500,
    "usage": {"input_tokens": 10, "cache_creation_input_tokens": 100,
              "cache_read_input_tokens": 1000, "output_tokens": 50},
}
if prompt == "structured":
    result["structured_output"] = {"summary": "a notes app", "packages": ["notes-core"]}
if prompt == "bad-structured":
    result["structured_output"] = {"summary": 42}
if prompt == "api-error":
    result.update(is_error=True, api_error="no_credential", result="Not logged in")
if prompt == "budget":
    result.update(subtype="error_max_budget_usd", is_error=True)
emit(result)
"""


class Overview(BaseModel):
    summary: str
    packages: list[str]


@pytest.fixture
def fake_claude(tmp_path: Path) -> Path:
    path = tmp_path / "fake-claude"
    path.write_text(FAKE_CLAUDE.replace("#!PYTHON", f"#!{sys.executable}"))
    path.chmod(0o755)
    return path


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "origin"
    path.mkdir()
    run = lambda *a: subprocess.run(["git", *a], cwd=path, check=True, capture_output=True)  # noqa: E731
    run("init", "--quiet", "--initial-branch=main")
    run("config", "user.email", "t@example.com")
    run("config", "user.name", "t")
    (path / "README.md").write_text("hello\n")
    (path / "old.txt").write_text("old\n")
    run("add", ".")
    run("commit", "--quiet", "-m", "init")
    return path


def backend(fake: Path, tmp_path: Path, **kw: Any) -> ClaudeBackend:
    return ClaudeBackend(LocalSandbox(), runs_dir=tmp_path / "runs", binary=str(fake), **kw)


def request(prompt: str, workdir: Path, **kw: Any) -> AgentRequest:
    kw.setdefault("tools", ToolPolicy.READ_ONLY)
    return AgentRequest(role=AgentRole.TRIAGE, prompt=prompt, workdir=workdir, **kw)


# ---- claude adapter --------------------------------------------------------------------


def test_argv_limits_tools_and_ignores_repo_settings(tmp_path: Path) -> None:
    b = ClaudeBackend(LocalSandbox(), runs_dir=tmp_path, models={AgentRole.CODER: "opus"})
    argv = b.argv(request("x", tmp_path, output_schema=Overview, budget_usd=1.5))
    opt = lambda flag: argv[argv.index(flag) + 1]  # noqa: E731
    assert opt("--tools") == opt("--allowedTools") == "Read,Glob,Grep"
    assert opt("--permission-mode") == "dontAsk"
    assert opt("--setting-sources") == "" and "--strict-mcp-config" in argv
    assert opt("--model") == "sonnet" and opt("--max-budget-usd") == "1.50"
    assert json.loads(opt("--json-schema"))["required"] == ["summary", "packages"]
    coder = request("x", tmp_path, tools=ToolPolicy.EDIT_AND_SHELL)
    coder = coder.model_copy(update={"role": AgentRole.CODER})
    argv = b.argv(coder)
    assert opt("--tools").endswith("Edit,Write,Bash") and opt("--model") == "opus"


async def test_structured_output_usage_and_transcript(fake_claude: Path, tmp_path: Path) -> None:
    result = await backend(fake_claude, tmp_path).run(
        request("structured", tmp_path, output_schema=Overview)
    )
    assert result.output == Overview(summary="a notes app", packages=["notes-core"])
    assert result.usage.input_tokens == 1110 and result.usage.output_tokens == 50
    assert result.usage.cost_usd == pytest.approx(0.0123) and result.usage.duration_s == 1.5
    assert result.transcript_path and result.transcript_path.parent == tmp_path / "runs"
    lines = result.transcript_path.read_text().splitlines()
    assert json.loads(lines[0])["type"] == "system" and json.loads(lines[-1])["type"] == "result"


async def test_plain_text_and_changed_files_come_from_git(
    fake_claude: Path, tmp_path: Path, repo: Path
) -> None:
    result = await backend(fake_claude, tmp_path).run(request("edit", repo, tools=ToolPolicy.EDIT))
    assert result.output == "plain answer"
    assert result.changed_files == ["README.md", "new.txt"]


@pytest.mark.parametrize(
    ("prompt", "message"),
    [
        ("api-error", "no_credential"),
        ("budget", "error_max_budget_usd"),
        ("crash", "without a result (exit 3): boom"),
        ("bad-structured", "invalid structured output"),
    ],
)
async def test_failures_raise_agent_error(
    fake_claude: Path, tmp_path: Path, prompt: str, message: str
) -> None:
    with pytest.raises(AgentError, match=message.replace("(", r"\(").replace(")", r"\)")):
        await backend(fake_claude, tmp_path).run(request(prompt, tmp_path, output_schema=Overview))


async def test_timeout(fake_claude: Path, tmp_path: Path) -> None:
    with pytest.raises(AgentError, match="timed out"):
        await backend(fake_claude, tmp_path).run(request("hang", tmp_path, timeout_s=1))


async def test_shell_needs_an_isolated_sandbox(fake_claude: Path, tmp_path: Path) -> None:
    with pytest.raises(AgentError, match="isolated sandbox"):
        await backend(fake_claude, tmp_path).run(
            request("x", tmp_path, tools=ToolPolicy.EDIT_AND_SHELL)
        )


def test_auth_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    token = tmp_path / "claude-token"
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    with pytest.raises(AgentError, match="claude setup-token"):
        claude_auth_env(token)
    token.write_text("tok-123\n")
    assert claude_auth_env(token) == {"CLAUDE_CODE_OAUTH_TOKEN": "tok-123"}
    monkeypatch.setenv("ANTHROPIC_API_KEY", "key-1")
    assert claude_auth_env(token) == {"ANTHROPIC_API_KEY": "key-1"}


# ---- docker sandbox --------------------------------------------------------------------


def test_docker_command_is_locked_down_and_holds_no_secret_values(tmp_path: Path) -> None:
    cmd = DockerSandbox().command(
        ["claude", "-p"],
        workdir=tmp_path,
        env_names=["CLAUDE_CODE_OAUTH_TOKEN"],
        mounts=[Mount(Path("/m.git"), Path("/m.git"))],
        name="sf-run-1",
    )
    line = " ".join(cmd)
    for flag in ("--rm", "--cap-drop ALL", "no-new-privileges", "--pids-limit 512", "--memory 4g"):
        assert flag in line
    assert f"{tmp_path}:/work:rw" in line and "/m.git:/m.git:ro" in line
    assert "-e CLAUDE_CODE_OAUTH_TOKEN sf-agent:latest claude -p" in line  # name only, no value


# ---- workspace -------------------------------------------------------------------------


async def test_mirror_checkout_and_changed_files(tmp_path: Path, repo: Path) -> None:
    mirror = RepoMirror(tmp_path / "state", "o/r", remote_url=str(repo))
    async with mirror.checkout("main") as ws:
        assert (ws.path / "README.md").read_text() == "hello\n"
        assert len(ws.sha) == 40
        (ws.path / "README.md").write_text("edited\n")
        (ws.path / "old.txt").rename(ws.path / "renamed.txt")
        (ws.path / "dir").mkdir()
        (ws.path / "dir" / "new.txt").write_text("x\n")
        assert await ws.changed_files() == ["README.md", "dir/new.txt", "old.txt", "renamed.txt"]
        assert ws.mounts() == [Mount(mirror.path, mirror.path, read_only=True)]
    assert not ws.path.exists()

    (repo / "README.md").write_text("v2\n")
    subprocess.run(["git", "commit", "-qam", "v2"], cwd=repo, check=True)
    async with mirror.checkout("main") as ws:  # fetches the new commit
        assert (ws.path / "README.md").read_text() == "v2\n"


# ---- ping handler ----------------------------------------------------------------------


class FakeAgent:
    name = Backend.CLAUDE

    def __init__(self) -> None:
        self.requests: list[AgentRequest] = []

    async def run(self, request: AgentRequest) -> AgentResult:
        self.requests.append(request)
        assert (request.workdir / "README.md").exists()  # a real checkout
        return AgentResult(
            backend=self.name,
            output=PingAnswer(answer="It's a repo with a README."),
            changed_files=[],
            usage=Usage(cost_usd=0.004, duration_s=3),
        )


class FakeComments:
    def __init__(self) -> None:
        self.comments: list[dict[str, Any]] = []

    async def get_all(self, url: str, *, params: Any = None) -> list[dict[str, Any]]:
        return self.comments

    async def post(self, url: str, json: Any) -> Any:
        comment = {"id": len(self.comments) + 1, **json}
        self.comments.append(comment)
        return comment


async def test_ping_handler_answers_once(tmp_path: Path, repo: Path) -> None:
    gh, agent = FakeComments(), FakeAgent()
    mirror = RepoMirror(tmp_path / "state", "o/r", remote_url=str(repo))
    handlers = make_handlers(cast(GitHubClient, gh), mirrors={"o/r": mirror}, agent=agent)
    job = Job(
        id=7, kind="ping", key="k", status=JobStatus.RUNNING, priority=0, attempts=1,
        max_attempts=3, run_after=datetime.now(UTC), locked_by="w", locked_until=None,
        last_error=None, result=None, created_at=datetime.now(UTC), finished_at=None,
        payload={"repo": "o/r", "number": 2, "actor": "ameliohin", "args": "What is in README?"},
    )  # fmt: skip
    result = await handlers["ping"](job)
    assert result == {"comment_id": 1, "cost_usd": 0.004, "transcript": "None"}
    body = gh.comments[0]["body"]
    assert body.startswith("@ameliohin pong 🏓\n\nIt's a repo with a README.")
    assert "<!-- sf:artifact ping job=7 -->" in body and "$0.004" in body
    [req] = agent.requests
    assert req.tools == ToolPolicy.READ_ONLY and "What is in README?" in req.prompt
    assert req.mounts == [Mount(mirror.path, mirror.path, read_only=True)]

    retry = job.model_copy(update={"attempts": 2})
    assert await handlers["ping"](retry) == {"comment_id": 1, "reused": True}
    assert len(agent.requests) == 1 and len(gh.comments) == 1  # no second run, no second reply


def test_strip_greeting() -> None:
    assert strip_greeting("@maintainer Software Factory works.") == "Software Factory works."
    assert strip_greeting("Hi @ameliohin, here it is") == "here it is"
    assert strip_greeting("Use `@app.get` in app.py") == "Use `@app.get` in app.py"
