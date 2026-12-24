# Roadmap

Built on the phases in [ARCHITECTURE.md §13](ARCHITECTURE.md#13-delivery-plan). Status as of 2026-12-23.

✅ done · 🟡 partly done · ⏳ in progress · ⬜ not started · ♻️ built on GitHub issues or reviews, reworked in Phase 3

**Decision 2026-12-23:** GitHub is only for code (repo, branches, CI, CD). Features, tasks, reviews and approvals move into the factory's own web UI (ARCHITECTURE v0.5). Phase 3 does that move. It comes next, before the remaining Phase 1 and 2 items that would add more GitHub-facing work (1.5 triage questions, the critic loops).

## Phase 0: Foundation

**Goal:** an event triggers an agent run in a sandbox, and the result comes back.

| # | Deliverable | Status |
|---|---|---|
| 0.1 | Project skeleton: uv, ruff, pyright, pytest, CI, Postgres (docker-compose) | ✅ Plain SQL migrations instead of Alembic; no pre-commit yet |
| 0.2 | Pydantic schemas: spec, `TaskPlan`, `policy.yaml`, `config.yaml` | 🟡 `Findings` (critic and reviewer output) still to do |
| 0.3 | GitHub App auth, event source, event log | ♻️ ✅ Poller with ETags instead of webhooks (no public IP needed); `sf poll`. Webhook receiver: 6.1 |
| 0.4 | Job queue and workers | ✅ Postgres `SKIP LOCKED`, leases, retries with backoff, dead jobs; `sf serve` |
| 0.5 | Agent layer v0: `AgentBackend`, Claude adapter, Docker sandbox, transcripts | ✅ Local sandbox tested live; Docker sandbox waits for a `claude setup-token` token |
| 0.6 | End-to-end: `/sf ping` → agent reads the repo → replies | ✅ Real comment on the playground answered in 14 s for $0.002. Removed in 3.8 with the other comment commands |
| 0.7 | Playground monorepo | ✅ First `0rgMeliohin/sf-playground` (Python/uv, 3 packages), ruleset, CODEOWNERS, auto-merge; retired. Since 2026-12-23 `0rgMeliohin/sf-sandbox`: the same code without history, private on GitHub Free (`main_protection: unprotected`), the App installed on it alone |

## Phase 1: Planning flow

**Goal:** a feature becomes an approved spec and an approved plan, both committed to the repo, and the plan turns into tasks.

| # | Deliverable | Status |
|---|---|---|
| 1.1 | `sf doctor` and `sf init`: check repo setup (§6.6), PR adding `.factory/` | ♻️ 🟡 `sf doctor` done (3.8, every repo since 3.11): the App's permissions, migrations, the ruleset or unprotected mode, foreign commits, factory admins, owners. To do: `sf init` (6.4) |
| 1.2 | Policy and roles: loader, role resolver, solo mode | ♻️ 🟡 Loader, validation, role resolver for every gate (spec, plan, code; 3.7) against factory users and teams, solo mode with self-approval when nobody else holds the role. To do: `sf doctor` checks only that `factory_admins` resolve to an active user; check every role the same way |
| 1.3 | RepoGraph: uv workspace provider | ✅ uv workspace and top-level-directory fallback, CODEOWNERS, `sf repo graph` |
| 1.4 | Feature state machine, labels, status block, reconciler v0 | ♻️ ✅ State machine and store with history; reconciler v0 (re-advances active features every 10 min and at startup, over every repo since 3.11). Labels, status blocks and `/sf` commands were replaced by the feature page and its buttons in 3.2–3.3 |
| 1.5 | Triage and the `needs_info` loop | ⬜ |
| 1.6 | Spec writer, `sf/validate` for specs, critic loop | ♻️ 🟡 Spec parsing and validation; spec writer with validation retries (≤3), drafts stored, `blocked_human` with questions and `/sf retry`. `sf/validate` check run on every PR head (annotations, re-run on pushes via the open-PRs probe). To do: critic loop |
| 1.7 | Spec PR, `sf/approvals`, auto-merge, review comments | ♻️ ✅ Spec PR opened by the App (verified commit), `sf/approvals` (roles from the base branch's policy and CODEOWNERS, solo mode, approvals of the head commit only), auto-merge, changes requested → revision on the same PR with per-comment replies and re-requested review, review-round limit, merge → `decomposing`, close → cancelled. Since 3.7: approvals in the factory and the `sf/gate` check replace `sf/approvals`; SF merges, no auto-merge |
| 1.8 | Decomposer: `plan.md`, `sf/validate` for plans, plan critic | ♻️ 🟡 Read-only decomposer agent on the commit that merged the spec, returns tasks; SF renders `plan.md` and validates it (≤3 attempts, round-trip check). Plan PR with the same lifecycle as the spec PR (auto-merge, `sf/approvals` with the plan gate, revisions with replies, round limit). `sf/validate` checks plans against the merged spec on the base branch. To do: plan critic, rebuilding the generated summary after human edits |
| 1.9 | Plan PR → task issues, key↔issue map | ♻️ ✅ On merge: one issue per task (dependencies first), sub-issue of the feature, native `blocked_by` dependencies plus `Depends on` in the body, `sf:state/ready`/`blocked`, links to spec and plan at their approved commits; `tasks` table and body markers make it idempotent; feature → `in_delivery` with a **Tasks** line in the status block. Changed keys update their issue, cancelled keys close as not planned. Since 3.2: no task issues; tasks live in the factory as `F-<n>/T<k>` |
| 1.10 | Evals: 5–10 sample features | ⬜ |

**Exit:** a real feature in the playground gets an approved spec and plan with no manual editing. Dogfooding on the `sf` repo starts here.

## Phase 2: Delivery flow

**Goal:** an `S` task goes from the factory to a merged change on its own.

| # | Deliverable | Status |
|---|---|---|
| 2.1 | Task state machine, scheduler, path locks, budgets | 🟡 Task states with optimistic transitions; one scheduler for every repo (parallel limit with fair turns, path locks from `touches` globs within a repo); merged task → dependents `ready`, all merged → feature `verifying`; Retry and Pause/Resume in the UI (3.3). Budgets: per agent run, per feature, per repo per day (3.11). To do: a per-task cap |
| 2.2 | Coder role (edit + shell in the sandbox), affected tests | ✅ Coder runs only in the Docker sandbox; SF reads the change from git, drops build leftovers, rejects files outside `touches`, runs the repo's lint/format checks (`[tool.sf] checks`, else ruff) and the affected tests in the sandbox, feeds problems back (≤3 runs); `spec_problem`/`blocked` stop and ask a human |
| 2.3 | SF owns git: commit, push, PR, allowed-path checks | ✅ Multi-file commits through the Git Data API (verified, no token in git, `Sf-Job` trailer makes retries reuse the commit), branch `sf/task-<n>`, PR `Closes #task · Part of #feature` |
| 2.4 | Reviewer role (Codex), review loop, CI-failure loop | ♻️ 🟡 Read-only reviewer agent on every head commit (SF posts a `COMMENT` review with findings on diff lines, and `sf/review`); failed CI (annotations + log tail), blocking findings and human "changes requested" go back to the coder in one round, replies on the addressed comments; `max_review_rounds` then stop with `sf:human`, `/sf retry` for more rounds; code gate in `sf/approvals` (reviewer pass, plus `tech_owners` on risky paths or when the reviewer's rounds ran out). Codex adapter (`codex exec` in the Docker sandbox, read-only workspace for read-only roles, strict output schema, the factory's own login) and per-role routing with fallback (`SF_AGENTS=code_reviewer=codex`; a backend that is unavailable passes the run on). Since 3.6–3.7: findings and decisions on the factory's task screen, not GitHub reviews. Routing, models and budgets per role: factory settings (5.6) |
| 2.5 | Auto-merge and deployment tracking | ♻️ ✅ Task PRs merge through auto-merge (armed on open, re-armed if GitHub drops it, API merge when the PR is already clean). Deploy targets per package (`[tool.sf] deploy_targets`, GitHub environment names); a merged task's targets are those of the packages its change affects, read at the merge commit. The poller follows the newest deployments (`deployment_finished`); a task is `deployed` once a successful deployment in each target contains its merge commit (status block, comments on failure and on deploy); no targets: merged is final. Feature → `verifying` when every task is delivered. Since 3.7: SF merges pinned to the approved SHA, no auto-merge |
| 2.6 | Agy adapter | ⬜ |

**Exit:** the factory implements its own `S` tasks.

## Phase 3: Factory UI

**Goal:** humans work only in the factory's UI. GitHub keeps the code, CI and CD.

| # | Deliverable | Status |
|---|---|---|
| 3.1 | Web server and accounts: FastAPI + HTMX in `sf serve`, users and teams, login (password or passkey), sessions, CSRF, the solo admin account | ✅ UI in `sf serve` and alone as `sf web` (localhost:8780); users and teams with `sf user` / `sf team` (first admin from the CLI only); scrypt passwords, login throttling per user and address; server-side sessions (only the token's hash stored, ended on password change or disable); CSRF bound to the session, origin check; CSP and no-store headers; read-only features list as the home page. Passkeys (WebAuthn, discoverable: the browser offers the account) added on the account page, with a "Log in with a passkey" button; challenges kept five minutes and used once |
| 3.2 | Work items owned by the factory: features created in the UI, feature numbers, tasks as `F-<n>/T<k>`, branch `sf/task-<n>-t<k>`; retire labels, status blocks, comment commands and task issues; migrate the playground's features and tasks | ✅ features are drafts created in the UI (title and Markdown description), numbered `F-<n>` from one sequence, started, retried and cancelled with buttons (jobs keyed by the state's entry time: a double click makes one job); the feature page shows state, owner, spec and plan PRs, tasks with Retry, and the factory's messages (notes) instead of issue comments; tasks live only in the factory (`F-<n>/T<k>`, branch `sf/task-<n>-t<k>`); labels, status blocks, `/sf start\|cancel\|retry`, task issues and the issues client are gone; until 3.7 the feature owner's PR approval counts through a linked GitHub login (`sf user github`). Started fresh: the playground's GitHub-based features and tasks were dropped, not migrated |
| 3.3 | Inbox, board, feature page; buttons for start, pause, resume, cancel, retry, re-plan, spec change; questions and answers (`needs_info`, `blocked_human`) | ✅ inbox as the home page (questions, stops, reviews, stuck tasks, paused features and drafts of the features you own; admins also see features with no active owner), board by phase (blocked features stay in the column they stopped in), feature list; pause stops new steps and resume picks them up; re-plan and spec change ask for a reason that goes to the decomposer or the writer; answers and comments are notes by people, and agents read them as discussion; change the owner; only the owner or an admin acts on a feature; HTMX vendored (no CDN, no `eval`) |
| 3.4 | Spec review screen: rendered spec, `sf/validate` and critic findings, diff between revisions, threads anchored to sections and ACs, edit as a new revision, request changes, approve | ✅ the spec rendered with anchors on sections and ACs, `sf/validate` problems, the diff between any two revisions, threads anchored to a section or AC (resolve, reopen), edit as a new revision (validated like the writer's output), request changes (with open threads, back to the writer), approve; decisions pinned to the revision's content hash, so a newer revision needs a new approval |
| 3.5 | Plan review screen: task dependency graph, AC coverage, task editor, keep/modify/cancel/add table | ✅ the plan rendered, task dependency graph (SVG), AC coverage table, keep/modify/cancel/add against the previous revision, plan edits as a new revision, the same threads and decisions as the spec |
| 3.6 | Task screen: diff with the reviewer's findings on lines, CI results, comments, request changes, approve, transcripts | ✅ the head commit's diff with the reviewer's findings and people's threads on lines, CI results, the gate's verdict, request changes (to the coder), approve pinned to the head SHA. Transcripts not shown yet (5.3) |
| 3.7 | Gate and merge path: approvals pinned to content hash or head SHA, gate evaluator (replaces `sf/approvals`), `sf/gate` status, merge pinned to the SHA, specs and plans committed through PRs SF merges at once, policy `owners` instead of CODEOWNERS, human-opened PRs through the gate, merge log of every SHA SF merged | ✅ approvals (append-only, pinned to a content hash or head SHA) and threads in the factory DB; a pure gate evaluator (solo mode or one person per requirement) replaces `sf/approvals`; `sf/gate` check run on every head; SF merges pinned to the approved SHA and logs every merge; specs and plans go through `sf/spec-<n>` / `sf/plan-<n>` PRs SF merges at once (file hash re-checked at the head); policy `owners` (CODEOWNERS only as a fallback); PRs people open get their own screen and always need a human; GitHub reviews and auto-merge are gone |
| 3.8 | GitHub reduced to code: poller watches only PRs, `main`, CI and deployments; App drops the issues permission; `sf doctor` checks the new ruleset (PR required, 0 approvals, `sf/gate` + CI) or accepts opt-in `main_protection: unprotected` for private repos on GitHub Free; reconciler checks every new commit on `main` against the merge log, flags foreign commits and stops merging until an admin acknowledges, and notices when the ruleset disappears | ✅ the poller watches only pull requests, `main`, CI and deployments (comments, reviews and issues no longer polled); every push to `main` is checked against the merge log, and a commit SF didn't merge is a foreign commit that stops merging until an admin acknowledges it (Admin page, admins' inbox); the ruleset is re-read every 10 minutes and an incomplete one stops merging too; `sf doctor` checks the App's permissions, pending migrations, the ruleset (or `main_protection: unprotected`), foreign commits, factory admins and owners. `sf serve` keeps running when main isn't protected (it only stops merging); the App needs `checks: write` for `sf/gate` |
| 3.9 | Live updates (SSE), notifications, daily digest in the inbox | ✅ database triggers `NOTIFY` every change the UI shows; `sf serve` listens on one connection and streams it to open pages over SSE, which refresh in place (or offer a reload while you type); notifications record each item that enters your inbox (badge, Notifications page); a daily digest per person (`SF_DIGEST_HOUR`) lists what's waiting, oldest first, and flags what waited past 72 h. Email and chat channels not yet (5.4) |
| 3.10 | Postgres backups and a tested restore | ✅ `sf serve` dumps the database daily (`pg_dump -Fc`, from the host or the `postgres:17` image), checks the dump by restoring it into a scratch database and reading it back, keeps the newest 14 with checksums; failures and stale backups reach the admins' inbox; `sf backup [list\|verify]` and `sf restore --yes`. Off-machine copies are up to the setup (mount or sync `SF_BACKUP_DIR`); built in with 6.7 |
| 3.11 | Several repos in one factory: `sf serve` watches every repo the App's installation covers (a poller and a working copy each, one shared worker pool); the UI picks the repo for a new feature and shows and filters by repo on the board, feature list, pull requests, inbox and admin page; the coder limit stays global with fair turns between repos; per-repo daily budgets; `sf doctor` checks every repo, and a repo's guard (foreign commits, ruleset) stops merging only in that repo. A feature stays in one repo | ✅ `sf serve` serves every repo the installation covers, re-read every 10 minutes (or `--repo`, repeatable, or `SF_REPOS`): one poller per repo, restarted if it crashes and stopped when the repo leaves; working copies made on first use; one reconciler pass over all repos. One scheduler for all repos (`SF_MAX_PARALLEL_TASKS` across them): the repo with the fewest busy tasks goes first, ties to the one that waited longest; path locks within a repo. UI: repo picker on New feature (none with one repo), repo tags and `?repo=` filters on the inbox, board, features and pull requests, PR pages at `/pulls/<owner>/<name>/<n>` (old `/pulls/<n>` links redirect when unambiguous), protection per repo and repo columns on the admin page. `sf doctor` checks every repo; guards were already per repo. Cost ledger: one row per agent run (failed runs included, their cost charged to the feature and task too), per day and repo on the admin page; `limits.budget_usd_per_day` holds a repo's new drafts and tasks until the next day, with a notice on every page |

**Exit:** a feature goes through planning and delivery without opening GitHub's web UI.
✅ Met on 2026-12-23 with 3.1–3.10, on the new private playground `0rgMeliohin/sf-sandbox`
(GitHub Free, `main_protection: unprotected`): F-14 "Delete a note", from a title alone. The
spec writer found deletion already in the code and specified it with the missing tests; spec
and plan approved in the factory and committed by SF; three task PRs reviewed by the agent,
merged by SF on green CI and deployed to `staging`; no foreign commits. About 17 minutes,
$0.28 of planning and review. The feature stayed in `verifying` until the verifier (4.3) existed.
3.11 (multi-repo) comes before dogfooding on the `sf` repo, which then moves into the org.

## Phase 4: Closed loop

| # | Deliverable | Status |
|---|---|---|
| 4.1 | Spec amendment → plan revision with task changes, affected tasks paused | ✅ (lean) Change the spec (3.3) drafts a new spec version from the committed one and the reason; once it is approved and committed, the decomposer re-plans with each task's state and the ACs the change added, changed or removed (read from the spec the current plan was made from). Validation requires an undelivered task for every added or changed AC (`plan.spec_change`: merged tasks built the old version) and lets merged tasks keep ACs that were removed. The plan screen shows what the spec change asks for. Opens only while no task is in flight (4.2), so no task is paused. Not built, by choice: pausing only the affected tasks while others carry on |
| 4.2 | Re-plan, keep/modify/cancel/add applied to tasks | ✅ (lean) Re-plan in delivery (3.3) gives the decomposer the current plan, the reason and each task's live state with the rules by state (§5.5); validation rejects a revision that cancels or changes a merged or deployed task (`plan.shipped`), and the agent retries. Applying a revision keeps every task's progress, never cancels shipped work, starts a follow-up at once when its dependencies were delivered earlier, and closes the PRs of cancelled tasks. The plan screen shows keep/modify/cancel/add (3.5). Re-plan and Change the spec open only while no task is in flight, so no task is paused or restarted by a plan; a stuck task can be **split** (a re-plan that must cancel it). Not built, by choice: modifying a task in flight (pause and restart); a larger change in flight is a new feature |
| 4.3 | Verifier, AC coverage markers, follow-up plan revisions | 🟡 The coder marks tests with `# covers: F-<n>/AC-<k>` and the reviewer insists on them. Once every task is delivered, SF runs each AC's marked tests on `main` in the sandbox, and the verifier agent judges ACs no test covers. All met: `done`. Otherwise SF plans follow-ups itself (the plan still goes to its gate), up to `limits.max_followup_rounds` (2) and within the feature budget; then `blocked_human` with the AC table on the feature page: Retry verifies again, Plan follow-ups starts a plan revision with the failing ACs as its reason. To do: post-deploy smoke checks; runners other than pytest |
| 4.4 | `pipeline` tasks, `.factory/cd.md`, opt-in `workflows` permission | ⬜ |
| 4.5 | ~~Combined mode~~, reminders | ⬜ Combined mode dropped: drafting the plan before the spec is approved pays for plans that are thrown away, to save one click (ARCHITECTURE §4.2). To do: reminders when an approval waits past `remind_after` (only the daily digest exists) |
| 4.6 | Metrics and cost reporting | 🟡 The cost ledger (3.11) records every agent run with tokens and cost. The Spending page (any signed-in user, per repo, 7/30/90 days or everything) reports totals, repeats and failed runs; by role (first runs vs repeats), by feature (planning, delivery, verification), by backend and by day; and the average cost of finished features. To do: the product metrics of §11 (lead time, approval wait, review rounds, first-pass rates) |

A coder's spec problem (4.1): the feature's other tasks hold, **Change the spec** opens with
every waiting task's problem as one reason, and the plan from the new spec starts those tasks
again (ARCHITECTURE §4.3).

**Exit:** a spec change or re-plan during delivery keeps shipped work and changes only tasks
that aren't in flight (it waits until none is, by choice: 4.1, 4.2), and a delivered feature is
verified against its ACs and planned follow-ups close the gaps on their own.

## Phase 5: Interface and improvements

**Goal:** the factory is pleasant to work in every day: what's going on is visible at a glance,
and nothing needs a trip to the logs or GitHub.

| # | Deliverable | Status |
|---|---|---|
| 5.1 | Board: each feature's tasks as lines coloured by state, from the plan in review to deployed; the name cut to the card's width, the full name on hover; a legend | ✅ Tasks of a plan still in review show as `planned` (dashed); cancelled tasks hidden; colours for light and dark themes |
| 5.2 | Static files with fingerprinted URLs, so a new release never shows a stale stylesheet | ✅ `/static/<file>?v=<hash>` from the file's content |
| 5.3 | Agent transcripts on the task, spec and plan screens (3.6) | ⬜ |
| 5.4 | Notification channels besides the inbox: email, Telegram or Slack (3.9, ARCHITECTURE §14 q1) | ⬜ |
| 5.5 | Dependencies between features in different repos (a feature waits until another repo's feature is delivered) | ⬜ |
| 5.6 | Factory settings in the DB, edited by admins in the UI: models and routing per role (an ordered list of `backend · model · budget per run`, the first runs and the rest are fallbacks; global, with per-repo overrides), fallback order, parallel limit, workers, digest hour. Every change a version with author and time, applied without a restart (`NOTIFY`); a setting set in the environment is pinned and shown read-only. Each entry checked on save (backend available, credentials present). The ledger records the model, and the Spending page compares models by role. Replaces `SF_CLAUDE_MODEL`, `SF_CODEX_MODEL`, `SF_REVIEWER_MODEL`, `SF_AGENTS`, `SF_AGENT_FALLBACK`, the per-run budgets in the environment, and the never-read `agents:` in `.factory/config.yaml` (2.4) | ✅ Admins edit them on the Settings page (Admin and Settings links): each active role gets up to three routes, the fallback, the coder limit, workers and the digest hour, plus overrides per repo. Every save is a version (`settings_versions`) with author, note and the changes listed; `sf serve` applies it at once through `NOTIFY` (the router reads the routes per run, the worker pool resizes, a higher coder limit schedules at once). `SF_WORKERS`, `SF_MAX_PARALLEL_TASKS`, `SF_DIGEST_HOUR` and `--workers` pin their value. The first version is seeded from the old variables, which are then ignored. Saving checks model names and budgets, and warns about a backend without login or a reviewer on its author's backend. Each route picks its model from a drop-down grouped by backend: Claude's aliases (newest of a family) and fixed versions, Codex's models from its own list, models used before, or Other (typed in). Restore puts an old version back in force as a new one. The ledger records the model each run actually used (the version Claude reports for an alias); Spending has a by role and model table. `.factory/config.yaml` keeps only `main_protection` |
| 5.7 | Policy editor in the UI: a form for `.factory/policy.yaml` and `.factory/config.yaml` that saves as a PR through the gate (approved like a spec, with the change shown first). Governance stays in the repo, versioned with the code | ⬜ |
| 5.8 | Superseded criteria: a newer feature's AC that contradicts an earlier feature's wins, and SF flags it instead of stopping (ARCHITECTURE §5.7) | ✅ The review agent rates each one: a contained one is only flagged; one that can break an existing feature (or isn't rated) makes the code gate ask a person before SF merges. The spec's `## Supersedes` section (validated) lists them, and the plan adds the old ACs' tests (found by `covers:` markers) to the tasks that build the new ones. The coder updates an old test it runs into and reports it. SF lets it change a file outside the task's paths only if that file's marker named the superseded AC. Shown on the PR, the task and feature screens and in a note; the review agent checks each one |

**Exit:** a day's work in the factory, by the owner and by a second person, needs no logs, no
terminal and no GitHub page.

## Phase 6: One factory per client

**Goal:** sf runs for clients as a managed service: each client gets a factory of their own (a
cell), isolated from the others, and the operator runs the fleet (ARCHITECTURE §15).

| # | Deliverable | Status |
|---|---|---|
| 6.1 | Webhook receiver: signature check, `event_source: both` with polling as the safety net (0.3) | ⬜ The setting exists; no endpoint receives webhooks yet |
| 6.2 | A deployable cell: an image of sf itself, a compose bundle of sf, Postgres and Caddy (TLS) on one VM, `/healthz` with the version | ⬜ Today only the agent image and a development Postgres |
| 6.3 | `sf setup`: the client creates their own GitHub App from a manifest link (`sf-<client>`, webhook URL pointing at their cell); the cell stores the App ID and key it gets back | ⬜ |
| 6.4 | `sf init <repo>`: add the repo to the installation with a person's token (never stored), open a PR adding `.factory/policy.yaml` and `config.yaml`, run `sf doctor` on it (1.1) | ⬜ |
| 6.5 | Sandbox hardening: network egress only to the model APIs, GitHub and package registries; an optional gVisor runtime; no caches shared between jobs | ⬜ Sandboxes use the `bridge` network today |
| 6.6 | Agents on API keys only: the client's own keys by default, or the operator's per-client provider workspace with a spend limit; `sf doctor` refuses subscription logins in a cell | 🟡 Both adapters already prefer `ANTHROPIC_API_KEY` / `CODEX_API_KEY` |
| 6.7 | Off-machine backups: encrypted copies in object storage, one location per client, restore tested from there (3.10) | ⬜ |
| 6.8 | `sf fleet`: one folder of settings per client; deploy, upgrade (canary cell first, then one by one), status (health, version, spend per cell), backup | ⬜ |
| 6.9 | Operator access and offboarding: an operator account in each cell, agreed in the contract; export the client's data, the client removes the App, the VM is destroyed, backups deleted after the agreed retention | ⬜ |

**Exit:** a second organization, not the operator's, runs features in its own cell from
`sf setup` to verified, on its own API keys, and the operator upgrades both cells with one
command.
