from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel

from sf.agents.base import AgentError, AgentRequest, ToolPolicy
from sf.agents.claude import ClaudeBackend, claude_auth_env
from sf.models.config import AgentRole
from sf.sandbox import CACHE_TARGET, DockerSandbox, LocalSandbox, Mount
from sf.workspace import RepoMirror

# A stand-in for `claude -p`: the prompt (stdin) says what to do.
FAKE_CLAUDE = r"""#!PYTHON
import json, sys, time, pathlib
prompt = sys.stdin.read().strip()
args = sys.argv[1:]
def emit(obj): print(json.dumps(obj), flush=True)
asked = args[args.index("--model") + 1] if "--model" in args else "sonnet"
emit({"type": "system", "subtype": "init", "args": args,
      "model": {"opus": "claude-opus-5-5", "sonnet": "claude-sonnet-5-5"}.get(asked, asked)})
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
    assert result.usage.model == "claude-sonnet-5-5"  # the version the alias ran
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
        assert ws.mounts() == [Mount(mirror.path, mirror.path, read_only=True),
                               Mount(mirror.cache, CACHE_TARGET, read_only=False)]  # fmt: skip
        assert mirror.cache.is_dir()
    assert not ws.path.exists()

    (repo / "README.md").write_text("v2\n")
    subprocess.run(["git", "commit", "-qam", "v2"], cwd=repo, check=True)
    async with mirror.checkout("main") as ws:  # fetches the new commit
        assert (ws.path / "README.md").read_text() == "v2\n"


@pytest.mark.parametrize(("prompt", "cost"), [("budget", 0.0123), ("bad-structured", 0.0123),
                                               ("crash", None)])  # fmt: skip
async def test_a_failed_run_carries_what_it_spent(
    fake_claude: Path, tmp_path: Path, prompt: str, cost: float | None
) -> None:
    with pytest.raises(AgentError) as caught:
        await backend(fake_claude, tmp_path).run(request(prompt, tmp_path, output_schema=Overview))
    spent = caught.value.usage
    assert (spent.cost_usd if spent else None) == (pytest.approx(cost) if cost else None)
    assert caught.value.transcript is not None  # the transcript is kept for every run


def test_the_model_that_ran_without_an_init_message() -> None:
    from sf.agents.claude import _model

    final = {"modelUsage": {"claude-haiku-5-5": {"costUSD": 0.01},
                            "claude-opus-5-5": {"costUSD": 0.4}}}  # fmt: skip
    assert _model(b"not json\n", final) == "claude-opus-5-5"
    assert _model(b"", {}) is None
