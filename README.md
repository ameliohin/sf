# Software Factory

An autonomous software factory for GitHub monorepos. It runs two flows:

- **Planning:** feature (in the factory UI) → spec PR → plan PR → tasks
- **Delivery:** task → code PR → review → merge → standard CD
- **Verification:** once every task is delivered, each acceptance criterion's tests
  (marked `# covers: F-<n>/AC-<k>`) run on `main`; the feature is done, or a person
  plans follow-up tasks

Features, tasks, reviews and approvals live in the factory's own UI; GitHub holds only the
code, CI and CD. SF merges every change itself, pinned to the commit its gate approved. See
[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Development

```bash
uv sync
uv run pytest
uv run ruff check && uv run ruff format --check
uv run pyright
docker compose up -d   # Postgres on 127.0.0.1:5433; DB tests skip without it
```

## Running

Server settings live in `~/.config/sf/env` (`SF_GITHUB_APP_ID`, `SF_GITHUB_INSTALLATION_ID`,
`SF_GITHUB_PRIVATE_KEY_PATH`, optional `SF_DATABASE_URL`, `SF_POLL_*_INTERVAL_S`). Which
backend and model run each agent role, budgets per run, the coder limit, workers and the
digest hour are set by admins on the **Settings** page: saved as versions, applied at once
without a restart, optionally per repo. Setting `SF_WORKERS`, `SF_MAX_PARALLEL_TASKS` or
`SF_DIGEST_HOUR` in the environment pins that value (the page shows it read-only).

```bash
uv run sf github check   # App credentials and where it is installed
uv run sf doctor         # is the factory set up to run safely? (App, database, main's ruleset)
uv run sf db migrate     # create or upgrade the schema
uv run sf -v serve       # poller → event log → router → job queue → workers
uv run sf events         # recent events
uv run sf jobs           # recent jobs
uv run sf poll --once    # poller alone, file-backed, prints events
```

One factory serves several repos: by default every repo the App's installation covers,
re-read every 10 minutes, so adding a repo to the installation is enough. To serve only
some, pass `--repo owner/name` (repeatable) or set `SF_REPOS=owner/a,owner/b`. Each repo
has its own poller and `.factory/` policy; accounts, the inbox and the workers are shared,
and the coder limit (Settings) holds across all repos, taking turns between them.
Every agent run is recorded with its tokens and cost, failed runs included. The
Spending page shows where it went: by agent role, feature (planning, delivery,
verification), backend and day, and how much went on repeats (retries, revisions,
rework, re-reviews) and failed runs. A repo can cap a day's spending with `limits.budget_usd_per_day` in its
`.factory/policy.yaml`: once it's used up, no new drafting or coding starts there until
the next day. Claude's cost is its estimate at API prices; Codex reports only tokens.
The App can only be installed on repos of the account that owns it.

### Factory UI

`sf serve` also serves the factory's web UI on <http://127.0.0.1:8780> (`SF_WEB_HOST`,
`SF_WEB_PORT`; `SF_WEB_ENABLED=false` turns it off). With several repos, New feature asks
which one, and the lists filter by repo. `sf web --repo owner/name` runs the
UI alone, without GitHub or agents (features started there wait for `sf serve`). Create
the first account on the factory's machine:

```bash
uv run sf user create <name> --admin --github <login>   # asks for a password (10+ characters)
uv run sf user github <name> [<login>]                  # link (or unlink) a GitHub login
uv run sf user list | passwd | disable | enable
uv run sf team create <team> && uv run sf team add <team> <user>
```

Create a feature with **New feature**, write what you want, and press **Start planning**.
What waits on you shows up in the **Inbox**:
- specs and plans to review: rendered, with the diff between revisions, threads on sections
  and ACs, edit, request changes, approve;
- tasks whose code needs a person: the diff with the reviewer's findings on lines, CI,
  threads, request changes, approve;
- pull requests people opened on GitHub (**Pull requests**): the same code gate, and they
  always need a human approval. Not the author's own, except in solo mode for a role
  nobody else holds;
- questions and stops.

Approvals are pinned to the content (a spec's hash, a commit's SHA): a new revision or a new
push needs a new approval. When the gate passes and CI is green, SF merges. Link your account
to your GitHub login (`sf user github`) so a PR you open counts as yours. Pages update live,
**Notifications** lists what reached you, and a daily digest (8 o'clock by default)
sums up what's waiting. Add a passkey on your account page to log in without a password.
Set `SF_WEB_PUBLIC_URL` to have GitHub's `sf/gate` check link back to the factory.

**Protecting `main`.** `sf doctor` checks for a ruleset on `main`: pull requests required
with 0 approvals, the checks `sf/gate` and your CI required, force pushes and deletion
blocked. Until it's there, SF doesn't merge. A private repo on GitHub Free can't enforce
rulesets: set `main_protection: unprotected` in `.factory/config.yaml`, and SF then detects
commits that bypassed it instead, and stops merging until an admin acknowledges them on the
**Admin** page.

The UI listens on localhost only. Before exposing it, put it behind HTTPS (Tailscale,
Cloudflare Tunnel or a reverse proxy) and set `SF_WEB_SECURE_COOKIES=true`.

### Backups

The database holds the only copy of features, reviews and approvals. `sf serve` dumps it
daily (`SF_BACKUP_HOUR`, default 3; `-1` turns it off) into `SF_BACKUP_DIR` (default
`~/.local/state/sf/backups`, the newest `SF_BACKUP_KEEP`=14 kept), and proves each dump by
restoring it into a scratch database. Put that directory on storage off the machine, or
sync it (rclone, restic). `pg_dump` runs from the host if installed, else from the
`postgres:17` image in Docker (`SF_PG_TOOLS`, `SF_PG_IMAGE`).

```bash
uv run sf backup                 # dump now, verify by a restore, prune
uv run sf backup list | verify [file]
uv run sf restore [file] --yes   # replace the database (stop sf serve first)
```

Agents run in Docker (`docker build -t sf-agent docker/agent`). The sandbox needs
Claude credentials: run `claude setup-token` and save the token to
`~/.config/sf/claude-token` (`chmod 600`), or set `ANTHROPIC_API_KEY`.
`SF_SANDBOX=local` runs agents on the host instead, without isolation (development only).

Roles can run on Codex (Settings: the reviewer on codex, so it isn't the coder's model).
Codex needs a login of the factory's own (not your `~/.codex`: refresh tokens rotate, and
two users of one login log each other out):
`CODEX_HOME=~/.config/sf/codex codex login --device-auth`, or set `CODEX_API_KEY`.
Without credentials the role's next route runs, then the fallback (the Settings page
warns). `SF_AGENTS`, `SF_*_MODEL` and the per-run budget variables only seed the first
version of the settings.

Progress: [docs/ROADMAP.md](docs/ROADMAP.md).
