"""Transcripts made readable (roadmap 5.3).

Claude writes `stream-json` (system, assistant and user messages, then a result); Codex
writes `exec --json` events (items started and completed, turns). Both become one list of
steps: what the agent said, its reasoning when the backend shows it, the commands it ran
with their output, the files it read and edited, and its final answer.

What an agent printed can hold a secret (a token in a file it read, an env dump), so
every text is passed through `redact` before it is shown. Long texts are cut; a step
longer than a screen is folded in the page.
"""

from __future__ import annotations

import difflib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

StepKind = Literal[
    "start", "message", "thinking", "command", "read", "edit", "search", "tool", "output",
    "result", "error",
]  # fmt: skip

MAX_BYTES = 32 * 1024 * 1024  # a transcript past this is read only this far
MAX_TEXT = 40_000  # characters of one step's text
MAX_STEPS = 3000
WORKDIR = "/work/"  # the sandbox's working copy: paths are shown relative to it

_SECRETS = [
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(-----END [A-Z ]*PRIVATE KEY-----|\Z)",
               re.S),
    re.compile(r"\b(gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})"),
    re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{20,}"),
    re.compile(r"\bsk-(proj-)?[A-Za-z0-9_\-]{20,}"),
    re.compile(r"\b(AKIA|ASIA)[A-Z0-9]{16}\b"),
    re.compile(r"\bxox[abpr]-[A-Za-z0-9\-]{10,}"),
    re.compile(r"\b\d{8,10}:AA[A-Za-z0-9_\-]{30,}"),  # Telegram bot tokens
    re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}"),  # JWT
]  # fmt: skip
_ASSIGNED = re.compile(
    r"(?i)\b([A-Z0-9_]*(?:TOKEN|SECRET|PASSWORD|PASSWD|API_KEY|APIKEY|PRIVATE_KEY|"
    r"ACCESS_KEY|CREDENTIALS?))(\s*[=:]\s*)(['\"]?)([^\s'\"]{6,})"
)
_BEARER = re.compile(r"(?i)\b(bearer|token)\s+([A-Za-z0-9_\-.=]{20,})")
HIDDEN = "[hidden]"


def redact(text: str) -> str:
    """Mask what looks like a secret: known token formats, `NAME_TOKEN=value`, bearer
    headers, private keys."""
    if not text:
        return text
    for pattern in _SECRETS:
        text = pattern.sub(HIDDEN, text)
    text = _ASSIGNED.sub(lambda m: f"{m[1]}{m[2]}{m[3]}{HIDDEN}", text)
    return _BEARER.sub(lambda m: f"{m[1]} {HIDDEN}", text)


@dataclass
class Step:
    kind: StepKind
    title: str
    text: str = ""
    """The body: what was said, a command's output, a file's content."""
    detail: str = ""
    """The input in full: the whole command, the tool's arguments."""
    diff: list[tuple[str, str]] = field(default_factory=list)
    """An edit as (`add`|`del`|`ctx`|`hunk`, line) pairs."""
    failed: bool = False
    running: bool = False
    """Started and not finished (a live run, or one cut off)."""

    @property
    def lines(self) -> int:
        return self.text.count("\n") + 1 if self.text else 0


@dataclass
class Transcript:
    steps: list[Step]
    format: Literal["claude", "codex", "unknown"]
    truncated: bool = False
    """Past MAX_BYTES or MAX_STEPS: the rest isn't shown."""
    finished: bool = False
    """The transcript holds the run's end (a result, a completed or failed turn)."""

    @property
    def counts(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for s in self.steps:
            out[s.kind] = out.get(s.kind, 0) + 1
        return out


def read(path: Path) -> Transcript:
    with path.open("rb") as f:
        data = f.read(MAX_BYTES + 1)
    truncated = len(data) > MAX_BYTES
    events = []
    for line in data[:MAX_BYTES].decode(errors="replace").splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue  # the last line of a run still being written may be partial
        if isinstance(event, dict):
            events.append(event)
    t = parse(events)
    t.truncated = t.truncated or truncated
    return t


def parse(events: list[dict[str, Any]]) -> Transcript:
    if any(e.get("type") in ("thread.started", "turn.started") or "item" in e
           for e in events[:5]):  # fmt: skip
        return _codex(events)
    if any(e.get("type") in ("system", "assistant", "user", "result") for e in events[:5]):
        return _claude(events)
    return Transcript([], "unknown")


# ---- helpers ------------------------------------------------------------------------


def _cut(text: str, limit: int = MAX_TEXT) -> str:
    text = redact(text)
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n… {len(text) - limit:,} more characters not shown"


def _rel(path: Any) -> str:
    p = str(path or "")
    return p[len(WORKDIR) :] if p.startswith(WORKDIR) else p


def _first_line(text: str, limit: int = 160) -> str:
    line = (text or "").strip().splitlines()[0] if (text or "").strip() else ""
    return redact(line if len(line) <= limit else line[: limit - 1] + "…")


def _diff(old: str, new: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    lines = difflib.unified_diff(redact(old).splitlines(), redact(new).splitlines(),
                                 lineterm="", n=2)  # fmt: skip
    for i, line in enumerate(lines):
        if i < 2:  # the ---/+++ header
            continue
        if line.startswith("@@"):
            out.append(("hunk", line))
        elif line.startswith("+"):
            out.append(("add", line[1:]))
        elif line.startswith("-"):
            out.append(("del", line[1:]))
        else:
            out.append(("ctx", line[1:]))
        if len(out) >= 2000:
            out.append(("hunk", "… the rest of the edit not shown"))
            break
    return out


def _pretty(value: Any) -> str:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return value
    return json.dumps(value, indent=2, ensure_ascii=False)


def _tool_text(content: Any) -> str:
    """A tool result's content: a string, or a list of text (and image) blocks."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                parts.append(str(block.get("text", "")))
            elif isinstance(block, dict):
                parts.append(f"[{block.get('type', 'content')}]")
        return "\n".join(parts)
    return "" if content is None else str(content)


# ---- Claude ---------------------------------------------------------------------------


def _claude_tool(name: str, args: dict[str, Any]) -> Step:
    path = _rel(args.get("file_path") or args.get("path") or "")
    if name == "Bash":
        command = str(args.get("command", ""))
        return Step("command", "$ " + _first_line(command), detail=_cut(command))
    if name == "Read":
        where = ""
        if args.get("offset") or args.get("limit"):
            where = f" (from line {args.get('offset') or 1}"
            where += f", {args['limit']} lines)" if args.get("limit") else ")"
        return Step("read", f"Read {path}{where}")
    if name == "Edit":
        old, new = str(args.get("old_string", "")), str(args.get("new_string", ""))
        every = " (every occurrence)" if args.get("replace_all") else ""
        return Step("edit", f"Edit {path}{every}", diff=_diff(old, new))
    if name == "Write":
        return Step("edit", f"Write {path}", diff=_diff("", str(args.get("content", ""))))
    if name in ("Glob", "Grep"):
        where = f" in {path}" if path else ""
        extra = f" ({args['glob']})" if args.get("glob") else ""
        return Step("search", f"{name} {args.get('pattern', '')}{extra}{where}")
    if name == "StructuredOutput":
        return Step("output", "Final answer", text=_cut(_pretty(args)))
    return Step("tool", name, detail=_cut(_pretty(args)))


def _claude(events: list[dict[str, Any]]) -> Transcript:
    steps: list[Step] = []
    tools: dict[str, Step] = {}
    finished = truncated = False
    for e in events:
        if len(steps) >= MAX_STEPS:
            truncated = True
            break
        kind = e.get("type")
        if kind == "system" and e.get("subtype") == "init":
            tools_list = ", ".join(t for t in e.get("tools") or [] if t != "StructuredOutput")
            steps.append(Step("start", f"Started on {e.get('model', 'Claude')}",
                              text=f"Tools: {tools_list}" if tools_list else ""))  # fmt: skip
        elif kind == "assistant":
            for block in (e.get("message") or {}).get("content") or []:
                btype = block.get("type")
                if btype == "text" and str(block.get("text", "")).strip():
                    steps.append(Step("message", "Agent", text=_cut(block["text"])))
                elif btype == "thinking" and str(block.get("thinking", "")).strip():
                    steps.append(Step("thinking", "Thinking", text=_cut(block["thinking"])))
                elif btype == "tool_use":
                    step = _claude_tool(str(block.get("name", "tool")), block.get("input") or {})
                    step.running = step.kind != "output"
                    tools[str(block.get("id"))] = step
                    steps.append(step)
        elif kind == "user":
            content = (e.get("message") or {}).get("content")
            for block in content if isinstance(content, list) else []:
                if block.get("type") != "tool_result":
                    continue
                step = tools.get(str(block.get("tool_use_id")))
                if step is None:
                    continue
                step.running = False
                step.failed = bool(block.get("is_error"))
                if step.kind in ("command", "search", "tool") or step.failed:
                    step.text = _cut(_tool_text(block.get("content")))
                elif step.kind == "read":
                    text = _tool_text(block.get("content"))
                    step.text = _cut(text)
        elif kind == "result":
            finished = True
            ok = not e.get("is_error") and e.get("subtype") == "success"
            turns = e.get("num_turns")
            cost = e.get("total_cost_usd")
            summary = f"{turns} turns" if turns else ""
            if cost:
                summary += f", ${float(cost):.2f}"
            if ok:
                if e.get("structured_output") is None and str(e.get("result", "")).strip():
                    steps.append(Step("output", "Final answer", text=_cut(str(e["result"]))))
                steps.append(Step("result", f"Finished{': ' + summary if summary else ''}"))
            else:
                reason = e.get("api_error") or e.get("result") or e.get("subtype") or "failed"
                steps.append(Step("error", f"Failed ({e.get('subtype', 'error')})",
                                  text=_cut(str(reason)), failed=True))  # fmt: skip
    return Transcript(steps, "claude", truncated=truncated, finished=finished)


# ---- Codex ----------------------------------------------------------------------------

_SHELL = re.compile(r"^/bin/(?:ba)?sh -lc '(.*)'$", re.S)
_SHELL_DQ = re.compile(r'^/bin/(?:ba)?sh -lc "(.*)"$', re.S)


def _unwrap(command: str) -> str:
    """`/bin/bash -lc '…'` (or with double quotes) → what the agent typed."""
    if m := _SHELL.match(command.strip()):
        return m[1].replace("'\\''", "'")
    if m := _SHELL_DQ.match(command.strip()):
        return re.sub(r'\\([\\"$`])', r"\1", m[1])
    return command


def _codex_item(item: dict[str, Any], step: Step | None, done: bool) -> Step | None:
    itype = item.get("type")
    if itype == "agent_message":
        text = str(item.get("text", ""))
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, dict):
            return Step("output", "Final answer", text=_cut(_pretty(parsed)))
        return Step("message", "Agent", text=_cut(text)) if text.strip() else None
    if itype == "reasoning":
        text = str(item.get("text", ""))
        return Step("thinking", "Thinking", text=_cut(text)) if text.strip() else None
    if itype == "command_execution":
        command = _unwrap(str(item.get("command", "")))
        out = step or Step("command", "$ " + _first_line(command), detail=_cut(command))
        out.text = _cut(str(item.get("aggregated_output") or ""))
        code = item.get("exit_code")
        out.failed = done and (code not in (0, None) or item.get("status") == "failed")
        if done and code not in (0, None):
            out.title = f"{out.title}  (exit {code})"
        return out
    if itype == "file_change":
        changes = item.get("changes") or []
        names = ", ".join(f"{_rel(c.get('path'))} ({c.get('kind', 'change')})"
                          for c in changes if isinstance(c, dict))  # fmt: skip
        return Step("edit", f"Changed {names or 'files'}", failed=item.get("status") == "failed")
    if itype == "mcp_tool_call":
        return Step("tool", f"{item.get('server', '')} {item.get('tool', 'tool')}".strip(),
                    detail=_cut(_pretty(item.get("arguments") or {})))  # fmt: skip
    if itype == "web_search":
        return Step("search", f"Web search {item.get('query', '')}")
    if itype == "todo_list":
        todo = "\n".join(f"[{'x' if t.get('completed') else ' '}] {t.get('text', '')}"
                         for t in item.get("items") or [] if isinstance(t, dict))  # fmt: skip
        return Step("tool", "Plan", text=_cut(todo))
    if itype == "error":
        return Step("error", "Error", text=_cut(str(item.get("message", ""))), failed=True)
    return None  # tool_call wrappers and anything new: their parts carry the content


def _codex(events: list[dict[str, Any]]) -> Transcript:
    steps: list[Step] = []
    by_id: dict[str, Step] = {}
    finished = truncated = False
    started = False
    for e in events:
        if len(steps) >= MAX_STEPS:
            truncated = True
            break
        kind = e.get("type")
        if kind == "thread.started" and not started:
            started = True
            steps.append(Step("start", "Started on Codex"))
        elif kind in ("item.started", "item.updated", "item.completed"):
            item = e.get("item") or {}
            iid = str(item.get("id", ""))
            done = kind == "item.completed"
            known = by_id.get(iid)
            step = _codex_item(item, known, done)
            if step is None:
                continue
            step.running = not done
            if known is None:
                steps.append(step)
                by_id[iid] = step
            elif step is not known:
                steps[steps.index(known)] = step
                by_id[iid] = step
        elif kind == "turn.completed":
            finished = True
            u = e.get("usage") or {}
            steps.append(
                Step(
                    "result",
                    f"Finished: {int(u.get('input_tokens') or 0):,} "
                    f"tokens in, {int(u.get('output_tokens') or 0):,} out",
                )
            )
        elif kind == "turn.failed":
            finished = True
            message = (e.get("error") or {}).get("message") or "turn failed"
            steps.append(Step("error", "Failed", text=_cut(str(message)), failed=True))
        elif kind == "error":
            steps.append(Step("error", "Error", text=_cut(str(e.get("message", ""))),
                              failed=True))  # fmt: skip
    return Transcript(steps, "codex", truncated=truncated, finished=finished)
