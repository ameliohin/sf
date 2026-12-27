"""Agent transcripts on the screens (roadmap 5.3)."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path

import httpx

from sf.accounts import UserStore
from sf.agents.base import AgentRequest, AgentResult, ToolPolicy, Usage
from sf.agents.ledger import Ledger
from sf.agents.router import RoutingBackend
from sf.agents.runs import RunStore, purge_transcripts, transcript_file
from sf.agents.transcript import parse, read, redact
from sf.db import Pool
from sf.models.config import AgentRole, Backend
from sf.orchestrator.tasks import TaskState, TaskStore
from sf.sandbox import LocalSandbox
from sf.web import create_app
from tests.db_fixtures import new_feature
from tests.test_web import PASSWORD, log_in

REPO = "o/r"

CLAUDE = [
    {"type": "system", "subtype": "init", "model": "claude-sonnet-5-5",
     "tools": ["Bash", "Read", "Edit", "StructuredOutput"]},
    {"type": "assistant", "message": {"content": [
        {"type": "thinking", "thinking": "", "signature": "x"},
        {"type": "text", "text": "Let me look at the app."},
        {"type": "tool_use", "id": "t1", "name": "Read",
         "input": {"file_path": "/work/app.py", "offset": 10, "limit": 5}},
        {"type": "tool_use", "id": "t2", "name": "Bash",
         "input": {"command": "env | grep TOKEN"}},
    ]}},
    {"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": "t1", "content": "def app(): ..."},
        {"type": "tool_result", "tool_use_id": "t2", "is_error": True,
         "content": [{"type": "text", "text": "GITHUB_TOKEN=ghp_abcdefghijklmnopqrstuvwxyz0123"}]},
    ]}},
    {"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": "t3", "name": "Edit",
         "input": {"file_path": "/work/app.py", "old_string": "a = 1\n", "new_string": "a = 2\n"}},
        {"type": "tool_use", "id": "t4", "name": "StructuredOutput",
         "input": {"status": "done", "summary": "Changed a."}},
    ]}},
    {"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": "t3", "content": "ok"}]}},
    {"type": "result", "subtype": "success", "is_error": False, "num_turns": 3,
     "total_cost_usd": 0.12, "structured_output": {"status": "done"}},
]  # fmt: skip

CODEX = [
    {"type": "thread.started", "thread_id": "x"},
    {"type": "turn.started"},
    {"type": "item.completed", "item": {"id": "i0", "type": "agent_message",
                                        "text": "I'll check the tests."}},
    {"type": "item.started", "item": {"id": "i1", "type": "command_execution",
                                      "command": "/bin/bash -lc 'pytest -q'",
                                      "aggregated_output": "", "status": "in_progress"}},
    {"type": "item.completed", "item": {"id": "i1", "type": "command_execution",
                                        "command": "/bin/bash -lc 'pytest -q'",
                                        "aggregated_output": "1 failed", "exit_code": 1,
                                        "status": "completed"}},
    {"type": "item.completed", "item": {"id": "i2", "type": "agent_message",
                                        "text": "{\"verdict\": \"approve\"}"}},
    {"type": "turn.completed", "usage": {"input_tokens": 1200, "output_tokens": 30}},
]  # fmt: skip


def test_a_claude_transcript_reads_as_steps() -> None:
    t = parse(CLAUDE)
    assert t.format == "claude" and t.finished
    assert [(s.kind, s.title) for s in t.steps] == [
        ("start", "Started on claude-sonnet-5-5"),
        ("message", "Agent"),  # the empty (hidden) thinking is left out
        ("read", "Read app.py (from line 10, 5 lines)"),
        ("command", "$ env | grep TOKEN"),
        ("edit", "Edit app.py"),
        ("output", "Final answer"),
        ("result", "Finished: 3 turns, $0.12"),
    ]
    read_step, command, edit = t.steps[2], t.steps[3], t.steps[4]
    assert read_step.text == "def app(): ..." and not read_step.running
    assert command.failed and "ghp_" not in command.text and "[hidden]" in command.text
    assert edit.diff == [("hunk", "@@ -1 +1 @@"), ("del", "a = 1"), ("add", "a = 2")]
    assert json.loads(t.steps[5].text) == {"status": "done", "summary": "Changed a."}


def test_a_codex_transcript_reads_as_steps() -> None:
    t = parse(CODEX)
    assert t.format == "codex" and t.finished
    assert [(s.kind, s.title) for s in t.steps] == [
        ("start", "Started on Codex"),
        ("message", "Agent"),
        ("command", "$ pytest -q  (exit 1)"),  # the shell wrapper taken off
        ("output", "Final answer"),
        ("result", "Finished: 1,200 tokens in, 30 out"),
    ]
    assert t.steps[2].failed and t.steps[2].text == "1 failed"


def test_a_run_still_going_shows_what_runs_now() -> None:
    t = parse(CODEX[:4])  # the command started, not finished
    assert not t.finished and t.steps[-1].running and t.steps[-1].kind == "command"
    claude = parse(CLAUDE[:2])
    assert not claude.finished and claude.steps[-1].running  # Bash without its result


def test_partial_last_line_and_size_cap(tmp_path: Path) -> None:
    path = tmp_path / "coder-0123456789.jsonl"
    lines = [json.dumps(e) for e in CLAUDE[:3]]
    path.write_text("\n".join(lines) + '\n{"type": "assist')  # cut mid-line while writing
    t = read(path)
    assert [s.kind for s in t.steps][-1] == "command" and not t.truncated


def test_secrets_are_hidden() -> None:
    text = "\n".join([
        "export ANTHROPIC_API_KEY=sk-ant-api03-abcdefghijklmnopqrstuvwxyz",
        "Authorization: Bearer abcdefghijklmnopqrstuvwxyz0123",
        "DB_PASSWORD: 'hunter2hunter2'",
        "-----BEGIN RSA PRIVATE KEY-----\nMIIabc\n-----END RSA PRIVATE KEY-----",
        "bot 123456789:AAabcdefghijklmnopqrstuvwxyz0123456789",
        "harmless words and a sha 1a2b3c4d5e6f",
    ])  # fmt: skip
    out = redact(text)
    for secret in ("sk-ant", "abcdefghijklmnopqrstuvwxyz0123", "hunter2", "MIIabc", ":AAabc"):
        assert secret not in out
    assert out.endswith("harmless words and a sha 1a2b3c4d5e6f")


def test_old_transcripts_are_purged(tmp_path: Path) -> None:
    old, new = tmp_path / "coder-aaaaaaaaaa.jsonl", tmp_path / "coder-bbbbbbbbbb.jsonl"
    for p in (old, new, old.with_suffix(".stderr")):
        p.write_text("{}")
    past = time.time() - 91 * 86400
    os.utime(old, (past, past))
    os.utime(old.with_suffix(".stderr"), (past, past))
    assert purge_transcripts(tmp_path, days=90) == 1
    assert sorted(p.name for p in tmp_path.iterdir()) == [new.name]


async def test_the_sandbox_writes_the_output_as_it_comes(tmp_path: Path) -> None:
    out = tmp_path / "runs" / "live.jsonl"
    script = "import sys, time\nprint('one', flush=True)\ntime.sleep(0.5)\nprint('two')"
    run = asyncio.create_task(LocalSandbox().exec([sys.executable, "-c", script],
                                                  workdir=tmp_path, stdout_path=out))  # fmt: skip
    for _ in range(40):
        await asyncio.sleep(0.05)
        if out.exists() and out.read_text() == "one\n":
            break
    assert out.read_text() == "one\n" and not run.done()  # seen before the process ended
    result = await run
    assert result.stdout == b"one\ntwo\n" and out.read_bytes() == result.stdout


class Writing:
    """A backend that writes its transcript while the test looks at the running row."""

    name = Backend.CLAUDE

    def __init__(self, runs_dir: Path, pool: Pool) -> None:
        self.runs_dir, self.pool = runs_dir, pool
        self.seen: list[object] = []

    async def run(self, request: AgentRequest) -> AgentResult:
        path = self.runs_dir / "coder-0123456789.jsonl"
        assert request.started is not None
        await request.started(path)
        path.write_text(json.dumps(CLAUDE[0]) + "\n")
        self.seen.append(await RunStore(self.pool).find("coder-0123456789"))
        return AgentResult(
            backend=Backend.CLAUDE,
            output="done",
            changed_files=[],
            usage=Usage(cost_usd=0.5, duration_s=75),
            transcript_path=path,
        )


async def setup_run(pool: Pool, tmp_path: Path) -> Writing:
    await new_feature(pool, 1)
    await TaskStore(pool).record(REPO, 1, "T1", title="T1", state=TaskState.READY,
                                 plan_revision=1)  # fmt: skip
    backend = Writing(tmp_path, pool)
    router = RoutingBackend({Backend.CLAUDE: backend}, sandbox=LocalSandbox(),  # type: ignore[dict-item]
                            ledger=Ledger(pool), runs=RunStore(pool))  # fmt: skip
    await router.run(
        AgentRequest(
            role=AgentRole.CODER,
            prompt="p",
            workdir=tmp_path,
            repo=REPO,
            tools=ToolPolicy.EDIT_AND_SHELL,
            feature=1,
            task="T1",
        )
    )
    return backend


async def test_a_run_is_listed_while_it_runs_then_in_the_ledger(pool: Pool, tmp_path: Path) -> None:
    backend = await setup_run(pool, tmp_path)
    [running] = backend.seen
    assert running is not None and running.running and running.role == "coder"  # type: ignore[attr-defined]
    runs = RunStore(pool)
    [done] = await runs.for_feature(REPO, 1, task="T1")
    assert not done.running and done.ok and done.run == "coder-0123456789"
    assert done.url == "/runs/coder-0123456789"
    assert transcript_file(done, tmp_path) is not None
    assert transcript_file(done, tmp_path / "elsewhere") is None  # only inside the runs dir
    assert await runs.for_feature(REPO, 1, task="T2") == []
    assert len(await runs.for_feature(REPO, 1, roles=("coder",))) == 1
    assert await runs.for_feature(REPO, 1, roles=("spec_writer",)) == []


async def test_the_screens_show_runs_and_transcripts(pool: Pool, tmp_path: Path) -> None:
    await setup_run(pool, tmp_path)
    path = tmp_path / "coder-0123456789.jsonl"
    path.write_text("\n".join(json.dumps(e) for e in CLAUDE))
    await UserStore(pool).create("alexander", PASSWORD)
    app = create_app(pool, repos=[REPO], runs_dir=tmp_path)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        await log_in(client)
        task = (await client.get("/features/1/tasks/T1")).text  # in its timeline (7.5)
        assert 'id="timeline"' in task and 'href="/runs/coder-0123456789">transcript' in task
        assert "1 min 15 s" in task and "Coder ran (claude" in task
        feature = (await client.get("/features/1")).text
        assert 'href="/runs/coder-0123456789"' in feature
        page = await client.get("/runs/coder-0123456789")
        assert page.status_code == 200
        assert "Edit app.py" in page.text and "Let me look at the app." in page.text
        assert "ghp_abcdef" not in page.text and "[hidden]" in page.text
        assert "hx-trigger" not in page.text  # finished: no reloading
        raw = await client.get("/runs/coder-0123456789/raw")
        assert raw.status_code == 200 and "ghp_abcdef" not in raw.text
        assert (await client.get("/runs/coder-9999999999")).status_code == 404
        assert (await client.get("/runs/..%2Fetc")).status_code == 404
        path.unlink()
        gone = await client.get("/runs/coder-0123456789")
        assert "transcripts are kept 90 days" in gone.text


async def test_a_running_run_reloads_its_steps(pool: Pool, tmp_path: Path) -> None:
    await new_feature(pool, 1)
    runs = RunStore(pool)
    request = AgentRequest(role=AgentRole.SPEC_WRITER, prompt="p", workdir=tmp_path, repo=REPO,
                           tools=ToolPolicy.EDIT, feature=1)  # fmt: skip
    running = await runs.start(request, "claude", "opus")
    path = tmp_path / "spec_writer-0123456789.jsonl"
    path.write_text(json.dumps(CLAUDE[0]) + "\n")
    await runs.attach(running, path)
    await UserStore(pool).create("alexander", PASSWORD)
    app = create_app(pool, repos=[REPO], runs_dir=tmp_path)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://t") as client:  # fmt: skip
        await log_in(client)
        page = (await client.get("/runs/spec_writer-0123456789")).text
        assert 'hx-get="/runs/spec_writer-0123456789/steps"' in page and "running" in page
        assert 'href="/features/1/spec"' in page  # the crumbs lead to the spec
        steps = (await client.get("/runs/spec_writer-0123456789/steps")).text
        assert "Started on claude-sonnet-5-5" in steps
        feature = (await client.get("/features/1")).text
        assert "run-live" in feature
    assert await runs.clear() == 1
