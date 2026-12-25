"""Codex adapter: `codex exec` in the sandbox (ARCHITECTURE.md §9.1).

- The container is the isolation. Codex's own sandbox needs user namespaces, which
  the container doesn't grant, so it runs with approvals and its sandbox off. Read-only
  roles get the workspace mounted read-only instead, and SF checks the diff after
  every run as it does for Claude.
- `--ignore-user-config` and `--ignore-rules`: no config.toml, MCP servers or exec rules
  from the login directory or the target repo. A repo's hooks need persisted trust,
  which a fresh run never has.
- `--json` streams events (saved as the transcript); the answer is the last agent
  message, shaped by `--output-schema` and validated with Pydantic.
- Credentials: `CODEX_API_KEY` from the environment, else a login directory of the
  factory's own (`CODEX_HOME=~/.config/sf/codex codex login`), mounted as CODEX_HOME.
  It must not be the person's own `~/.codex`: refresh tokens rotate, and two users
  of one login log each other out.
- Codex reports tokens but no price; on a subscription the cost is recorded as 0.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import time
import uuid
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from sf.agents.base import (
    AgentError,
    AgentRequest,
    AgentResult,
    AgentUnavailable,
    ToolPolicy,
    Usage,
)
from sf.agents.claude import SYSTEM_PROMPT
from sf.models.config import AgentRole, Backend
from sf.sandbox import Mount, Sandbox
from sf.workspace import GitError, changed_files

CODEX_HOME = Path("/codex")  # where the login directory is mounted in the sandbox
RUN_DIR = Path("/sf-run")  # the run's own files (the output schema), read-only
UNAVAILABLE = (
    "401", "403", "429", "unauthorized", "authentication", "usage limit", "quota",
    "not logged in",
)  # fmt: skip


@dataclass
class CodexAuth:
    env: dict[str, str] = field(default_factory=dict[str, str])
    mounts: list[Mount] = field(default_factory=list[Mount])


def codex_auth(home: Path) -> CodexAuth:
    """Credentials for Codex in the sandbox. Only checks that the login exists: the
    file itself is read by Codex inside the sandbox, never by SF."""
    if key := os.environ.get("CODEX_API_KEY") or os.environ.get("OPENAI_API_KEY"):
        return CodexAuth(env={"CODEX_API_KEY": key})
    if (home / "auth.json").is_file():
        return CodexAuth(
            env={"CODEX_HOME": str(CODEX_HOME)},
            mounts=[Mount(home, CODEX_HOME, read_only=False)],  # Codex refreshes its token
        )
    raise AgentUnavailable(
        f"no Codex credentials for the sandbox: run `CODEX_HOME={home} codex login` "
        "(a login of the factory's own, not your ~/.codex), or set CODEX_API_KEY"
    )


def strict_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """A Pydantic JSON schema in the strict form OpenAI's structured outputs require:
    every object closed and every property listed as required (fields with defaults
    are then always written out, which validates the same), no `default` keywords."""
    out = deepcopy(schema)

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            node.pop("default", None)
            if node.get("type") == "object" or "properties" in node:
                props = node.setdefault("properties", {})
                node["required"] = list(props)
                node["additionalProperties"] = False
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(out)
    return out


class CodexBackend:
    name = Backend.CODEX

    def __init__(
        self,
        sandbox: Sandbox,
        *,
        runs_dir: Path,
        model: str | None = None,
        models: dict[AgentRole, str] | None = None,
        auth: Callable[[], CodexAuth] | None = None,
        binary: str = "codex",
    ) -> None:
        self.sandbox = sandbox
        self.runs_dir = runs_dir
        self.model = model
        self.models = models or {}
        self.auth = auth
        self.binary = binary

    def default_model(self, role: AgentRole) -> str | None:
        """None: Codex's own default."""
        return self.models.get(role, self.model)

    def argv(self, request: AgentRequest, *, schema: Path | None) -> list[str]:
        argv = [
            self.binary, "exec", "--json", "--ephemeral", "--skip-git-repo-check",
            "--ignore-user-config", "--ignore-rules", "--color", "never",
            "--dangerously-bypass-approvals-and-sandbox",
        ]  # fmt: skip
        if model := request.model or self.default_model(request.role):
            argv += ["--model", model]
        if schema is not None:
            argv += ["--output-schema", str(schema)]
        return [*argv, "-"]  # the prompt comes on stdin

    async def run(self, request: AgentRequest) -> AgentResult:
        if not self.sandbox.isolated:
            raise AgentError("Codex runs without its own sandbox: it needs the Docker sandbox")
        auth = self.auth() if self.auth else CodexAuth()
        run_id = f"{request.role.value}-codex-{uuid.uuid4().hex[:10]}"
        live = self.runs_dir / f"{run_id}.jsonl"
        if request.started is not None:
            await request.started(live)
        tmp = Path(tempfile.mkdtemp(prefix="sf-codex-"))
        started = time.monotonic()
        try:
            schema = None
            if request.output_schema is not None:
                (tmp / "schema.json").write_text(
                    json.dumps(strict_schema(request.output_schema.model_json_schema()))
                )
                schema = RUN_DIR / "schema.json"
            prompt = SYSTEM_PROMPT.format(role=request.role.value) + "\n\n" + request.prompt
            result = await self.sandbox.exec(
                self.argv(request, schema=schema),
                workdir=request.workdir,
                stdin=prompt.encode(),
                env=auth.env,
                mounts=[*request.mounts, *auth.mounts, Mount(tmp, RUN_DIR)],
                timeout_s=request.timeout_s,
                stdout_path=live,
                read_only=request.tools == ToolPolicy.READ_ONLY,
            )
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        duration = time.monotonic() - started
        transcript = self._save(run_id, result.stdout, result.stderr)
        if result.timed_out:
            raise AgentError(
                f"run {run_id} timed out after {request.timeout_s}s", transcript=transcript
            )
        events = _events(result.stdout)
        usage = _usage(events).model_copy(update={"duration_s": duration})
        failed = next((e for e in reversed(events) if e.get("type") == "turn.failed"), None)
        if failed is not None or not any(e.get("type") == "turn.completed" for e in events):
            reason = _failure(events, failed) or (
                f"exit {result.returncode}: "
                + result.stderr.decode(errors="replace").strip()[-500:]
            )
            error = AgentUnavailable if _unavailable(reason) else AgentError
            raise error(f"run {run_id} failed: {reason}", usage=usage, transcript=transcript)

        text = next(
            (e["item"].get("text", "") for e in reversed(events)
             if e.get("type") == "item.completed" and e["item"].get("type") == "agent_message"),
            "",
        )  # fmt: skip
        output: Any = text
        if request.output_schema is not None:
            try:
                output = request.output_schema.model_validate_json(text)
            except ValidationError as exc:
                raise AgentError(
                    f"run {run_id}: invalid structured output: {exc}",
                    usage=usage, transcript=transcript,
                ) from exc  # fmt: skip

        changed = await _changed_files(request.workdir)
        return AgentResult(
            backend=self.name,
            output=output,
            changed_files=changed,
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


def _events(stdout: bytes) -> list[dict[str, Any]]:
    events = []
    for line in stdout.decode(errors="replace").splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict) and "type" in event:
            events.append(event)
    return events


def _failure(events: list[dict[str, Any]], failed: dict[str, Any] | None) -> str:
    if failed is not None:
        return str((failed.get("error") or {}).get("message") or "turn failed")
    errors = [e for e in events if e.get("type") == "error"]
    return str(errors[-1].get("message", "")) if errors else ""


def _unavailable(reason: str) -> bool:
    lowered = reason.lower()
    return any(marker in lowered for marker in UNAVAILABLE)


def _usage(events: list[dict[str, Any]]) -> Usage:
    usage = Usage()
    for e in events:
        if e.get("type") == "turn.completed":
            u = e.get("usage") or {}
            usage.input_tokens += int(u.get("input_tokens") or 0)
            usage.output_tokens += int(u.get("output_tokens") or 0)
    return usage


async def _changed_files(workdir: Path) -> list[str]:
    if not (workdir / ".git").exists():
        return []
    try:
        return await changed_files(workdir)
    except GitError:
        return []
