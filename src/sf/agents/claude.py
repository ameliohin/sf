"""Claude Code adapter: `claude -p` in a sandbox (ARCHITECTURE.md §9.2).

- Tools are limited per `ToolPolicy` with `--tools` (what exists) and
  `--allowedTools` (what is pre-approved); `--permission-mode dontAsk` denies the rest.
- `--setting-sources ""` and `--strict-mcp-config`: the target repo's
  `.claude/settings.json` (hooks!) and MCP servers are never loaded.
- `--output-format stream-json` gives the whole transcript, which is saved; its last
  line is the result with cost, usage and `structured_output` (from `--json-schema`).
- Changed files come from git after the run, never from the agent.
"""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from sf.agents.base import AgentError, AgentRequest, AgentResult, ToolPolicy, Usage
from sf.models.config import AgentRole, Backend
from sf.sandbox import Sandbox
from sf.workspace import GitError, changed_files

_READ = ["Read", "Glob", "Grep"]
TOOLS: dict[ToolPolicy, list[str]] = {
    ToolPolicy.READ_ONLY: _READ,
    ToolPolicy.EDIT: [*_READ, "Edit", "Write"],
    ToolPolicy.EDIT_AND_SHELL: [*_READ, "Edit", "Write", "Bash"],
}

SYSTEM_PROMPT = (
    "You are the {role} agent of Software Factory, running unattended in a sandbox. "
    "Nobody can answer questions during the run: decide, and state assumptions in your "
    "output. Work only inside the current directory. Never run git commands that change "
    "history or remotes; Software Factory commits and pushes for you."
)


def claude_auth_env(token_path: Path) -> dict[str, str]:
    """Credentials for Claude inside the sandbox: an API key from the environment, or a
    subscription token from `claude setup-token` saved at `token_path`."""
    if key := os.environ.get("ANTHROPIC_API_KEY"):
        return {"ANTHROPIC_API_KEY": key}
    if token_path.exists():
        token = token_path.read_text(encoding="utf-8").strip()
        if token:
            return {"CLAUDE_CODE_OAUTH_TOKEN": token}
    raise AgentError(
        f"no Claude credentials for the sandbox: run `claude setup-token` and save the "
        f"token to {token_path} (chmod 600), or set ANTHROPIC_API_KEY"
    )


class ClaudeBackend:
    name = Backend.CLAUDE

    def __init__(
        self,
        sandbox: Sandbox,
        *,
        runs_dir: Path,
        model: str = "sonnet",
        models: dict[AgentRole, str] | None = None,
        auth_env: Callable[[], dict[str, str]] | None = None,
        binary: str = "claude",
    ) -> None:
        self.sandbox = sandbox
        self.runs_dir = runs_dir
        self.model = model
        self.models = models or {}
        self.auth_env = auth_env
        self.binary = binary

    def default_model(self, role: AgentRole) -> str:
        return self.models.get(role, self.model)

    def argv(self, request: AgentRequest) -> list[str]:
        tools = ",".join(TOOLS[request.tools])
        argv = [
            self.binary, "-p",
            "--output-format", "stream-json", "--verbose",
            "--model", request.model or self.default_model(request.role),
            "--tools", tools, "--allowedTools", tools, "--permission-mode", "dontAsk",
            "--setting-sources", "", "--strict-mcp-config", "--no-session-persistence",
            "--max-budget-usd", f"{request.budget_usd:.2f}",
            "--append-system-prompt", SYSTEM_PROMPT.format(role=request.role.value),
        ]  # fmt: skip
        if request.output_schema is not None:
            argv += ["--json-schema", json.dumps(request.output_schema.model_json_schema())]
        return argv

    async def run(self, request: AgentRequest) -> AgentResult:
        if request.tools == ToolPolicy.EDIT_AND_SHELL and not self.sandbox.isolated:
            raise AgentError("shell access needs an isolated sandbox (use the Docker sandbox)")
        env = self.auth_env() if (self.sandbox.isolated and self.auth_env) else {}
        run_id = f"{request.role.value}-{uuid.uuid4().hex[:10]}"
        live = self.runs_dir / f"{run_id}.jsonl"
        if request.started is not None:
            await request.started(live)
        result = await self.sandbox.exec(
            self.argv(request),
            workdir=request.workdir,
            stdin=request.prompt.encode(),
            env=env,
            mounts=request.mounts,
            timeout_s=request.timeout_s,
            stdout_path=live,
        )
        transcript = self._save(run_id, result.stdout, result.stderr)
        if result.timed_out:
            raise AgentError(
                f"run {run_id} timed out after {request.timeout_s}s", transcript=transcript
            )
        final = _final_result(result.stdout)
        if final is None:
            stderr = result.stderr.decode(errors="replace").strip()[-500:]
            raise AgentError(
                f"run {run_id} ended without a result (exit {result.returncode}): {stderr}",
                transcript=transcript,
            )
        usage = _usage(final).model_copy(update={"model": _model(result.stdout, final)})
        if final.get("is_error") or final.get("subtype") != "success":
            reason = final.get("api_error") or final.get("result") or final.get("subtype")
            raise AgentError(
                f"run {run_id} failed ({final.get('subtype')}): {reason}",
                usage=usage, transcript=transcript,
            )  # fmt: skip

        output: Any = final.get("result", "")
        if request.output_schema is not None:
            try:
                output = request.output_schema.model_validate(final.get("structured_output"))
            except ValidationError as exc:
                raise AgentError(
                    f"run {run_id}: invalid structured output: {exc}",
                    usage=usage, transcript=transcript,
                ) from exc  # fmt: skip

        return AgentResult(
            backend=self.name,
            output=output,
            changed_files=await _changed_files(request.workdir),
            usage=usage,
            transcript_path=transcript,
        )

    def _save(self, run_id: str, stdout: bytes, stderr: bytes) -> Path:
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        path = self.runs_dir / f"{run_id}.jsonl"
        path.write_bytes(stdout)
        if stderr.strip():
            path.with_suffix(".stderr").write_bytes(stderr)
        return path


def _final_result(stdout: bytes) -> dict[str, Any] | None:
    for line in reversed(stdout.decode(errors="replace").splitlines()):
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(message, dict) and message.get("type") == "result":
            return message
    return None


def _model(stdout: bytes, final: dict[str, Any]) -> str | None:
    """The model the run used: the one its init message names (an alias resolved to the
    version), else the one that cost most."""
    for line in stdout.decode(errors="replace").splitlines()[:20]:
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(message, dict) or message.get("subtype") != "init":
            continue
        if message.get("type") == "system" and isinstance(message.get("model"), str):
            return message["model"]
    usage = final.get("modelUsage")
    if isinstance(usage, dict) and usage:
        return max(usage, key=lambda m: float((usage[m] or {}).get("costUSD") or 0))
    return None


def _usage(final: dict[str, Any]) -> Usage:
    u = final.get("usage") or {}
    return Usage(
        input_tokens=sum(
            int(u.get(k) or 0)
            for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
        ),
        output_tokens=int(u.get("output_tokens") or 0),
        cost_usd=float(final.get("total_cost_usd") or 0.0),
        duration_s=float(final.get("duration_ms") or 0) / 1000,
    )


async def _changed_files(workdir: Path) -> list[str]:
    if not (workdir / ".git").exists():
        return []
    try:
        return await changed_files(workdir)
    except GitError:
        return []
