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

Comment `/sf ping` on an issue (as a repo owner, member or collaborator) and the
factory replies.
