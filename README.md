# Software Factory

An autonomous software factory for GitHub monorepos. It runs two flows:

- **Planning:** feature issue → spec PR → plan PR → task issues
- **Delivery:** task issue → code PR → review → merge → standard CD

Humans approve through ordinary PR reviews. See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Development

```bash
uv sync
uv run pytest
uv run ruff check && uv run ruff format --check
uv run pyright
docker compose up -d   # Postgres on 127.0.0.1:5433; DB tests skip without it
```

## Running

Settings live in `~/.config/sf/env` (`SF_GITHUB_APP_ID`, `SF_GITHUB_INSTALLATION_ID`,
`SF_GITHUB_PRIVATE_KEY_PATH`, optional `SF_DATABASE_URL`, `SF_POLL_*_INTERVAL_S`, `SF_WORKERS`).

```bash
uv run sf github check   # App credentials and where it is installed
uv run sf db migrate     # create or upgrade the schema
uv run sf -v serve       # poller → event log → router → job queue → workers
uv run sf events         # recent events
uv run sf jobs           # recent jobs
uv run sf poll --once    # poller alone, file-backed, prints events
```

Comment `/sf ping [question]` on an issue (as a repo owner, member or collaborator)
and a read-only Claude agent answers from a fresh checkout.

Agents run in Docker (`docker build -t sf-agent docker/agent`). The sandbox needs
Claude credentials: run `claude setup-token` and save the token to
`~/.config/sf/claude-token` (`chmod 600`), or set `ANTHROPIC_API_KEY`.
`SF_SANDBOX=local` runs agents on the host instead, without isolation (development only).

Roles can run on Codex, e.g. `SF_AGENTS=code_reviewer=codex` so the reviewer isn't the
coder's model. Codex needs a login of the factory's own (not your `~/.codex`: refresh
tokens rotate, and two users of one login log each other out):
`CODEX_HOME=~/.config/sf/codex codex login --device-auth`, or set `CODEX_API_KEY`.
Without credentials the role falls back to Claude (`SF_AGENT_FALLBACK`).

Progress: [docs/ROADMAP.md](docs/ROADMAP.md).
