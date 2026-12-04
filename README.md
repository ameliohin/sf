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
docker compose up -d   # Postgres, needed from the orchestrator milestone on
```
