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
| 0.3 | GitHub App auth, event source, event log | ♻️ ✅ Poller with ETags instead of webhooks (no public IP needed); `sf poll` |
| 0.4 | Job queue and workers | ✅ Postgres `SKIP LOCKED`, leases, retries with backoff, dead jobs; `sf serve` |
| 0.5 | Agent layer v0: `AgentBackend`, Claude adapter, Docker sandbox, transcripts | ✅ Local sandbox tested live; Docker sandbox waits for a `claude setup-token` token |
| 0.6 | End-to-end: `/sf ping` → agent reads the repo → replies | ✅ Real comment on the playground answered in 14 s for $0.002. Removed in 3.8 with the other comment commands |
| 0.7 | Playground monorepo | ✅ First `0rgMeliohin/sf-playground` (Python/uv, 3 packages), ruleset, CODEOWNERS, auto-merge; retired. Since 2026-12-23 `0rgMeliohin/sf-sandbox`: the same code without history, private on GitHub Free (`main_protection: unprotected`), the App installed on it alone |

## Phase 1: Planning flow

**Goal:** a feature becomes an approved spec and an approved plan, both committed to the repo, and the plan turns into tasks.

| # | Deliverable | Status |
|---|---|---|
| 1.1 | `sf doctor` and `sf init`: check repo setup (§6.6), PR adding `.factory/` | ♻️ 🟡 `sf doctor` done (3.8, every repo since 3.11): the App's permissions, migrations, the ruleset or unprotected mode, foreign commits, factory admins, owners. To do: `sf init` |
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
| 2.4 | Reviewer role (Codex), review loop, CI-failure loop | ♻️ 🟡 Read-only reviewer agent on every head commit (SF posts a `COMMENT` review with findings on diff lines, and `sf/review`); failed CI (annotations + log tail), blocking findings and human "changes requested" go back to the coder in one round, replies on the addressed comments; `max_review_rounds` then stop with `sf:human`, `/sf retry` for more rounds; code gate in `sf/approvals` (reviewer pass, plus `tech_owners` on risky paths or when the reviewer's rounds ran out). Codex adapter (`codex exec` in the Docker sandbox, read-only workspace for read-only roles, strict output schema, the factory's own login) and per-role routing with fallback (`SF_AGENTS=code_reviewer=codex`; a backend that is unavailable passes the run on). Since 3.6–3.7: findings and decisions on the factory's task screen, not GitHub reviews. To do: routing from the repo's `.factory/config.yaml` |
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
| 3.6 | Task screen: diff with the reviewer's findings on lines, CI results, comments, request changes, approve, transcripts | ✅ the head commit's diff with the reviewer's findings and people's threads on lines, CI results, the gate's verdict, request changes (to the coder), approve pinned to the head SHA. Transcripts not shown yet |
| 3.7 | Gate and merge path: approvals pinned to content hash or head SHA, gate evaluator (replaces `sf/approvals`), `sf/gate` status, merge pinned to the SHA, specs and plans committed through PRs SF merges at once, policy `owners` instead of CODEOWNERS, human-opened PRs through the gate, merge log of every SHA SF merged | ✅ approvals (append-only, pinned to a content hash or head SHA) and threads in the factory DB; a pure gate evaluator (solo mode or one person per requirement) replaces `sf/approvals`; `sf/gate` check run on every head; SF merges pinned to the approved SHA and logs every merge; specs and plans go through `sf/spec-<n>` / `sf/plan-<n>` PRs SF merges at once (file hash re-checked at the head); policy `owners` (CODEOWNERS only as a fallback); PRs people open get their own screen and always need a human; GitHub reviews and auto-merge are gone |
| 3.8 | GitHub reduced to code: poller watches only PRs, `main`, CI and deployments; App drops the issues permission; `sf doctor` checks the new ruleset (PR required, 0 approvals, `sf/gate` + CI) or accepts opt-in `main_protection: unprotected` for private repos on GitHub Free; reconciler checks every new commit on `main` against the merge log, flags foreign commits and stops merging until an admin acknowledges, and notices when the ruleset disappears | ✅ the poller watches only pull requests, `main`, CI and deployments (comments, reviews and issues no longer polled); every push to `main` is checked against the merge log, and a commit SF didn't merge is a foreign commit that stops merging until an admin acknowledges it (Admin page, admins' inbox); the ruleset is re-read every 10 minutes and an incomplete one stops merging too; `sf doctor` checks the App's permissions, pending migrations, the ruleset (or `main_protection: unprotected`), foreign commits, factory admins and owners. `sf serve` keeps running when main isn't protected (it only stops merging); the App needs `checks: write` for `sf/gate` |
| 3.9 | Live updates (SSE), notifications, daily digest in the inbox | ✅ database triggers `NOTIFY` every change the UI shows; `sf serve` listens on one connection and streams it to open pages over SSE, which refresh in place (or offer a reload while you type); notifications record each item that enters your inbox (badge, Notifications page); a daily digest per person (`SF_DIGEST_HOUR`) lists what's waiting, oldest first, and flags what waited past 72 h. Email and chat channels not yet |
| 3.10 | Postgres backups and a tested restore | ✅ `sf serve` dumps the database daily (`pg_dump -Fc`, from the host or the `postgres:17` image), checks the dump by restoring it into a scratch database and reading it back, keeps the newest 14 with checksums; failures and stale backups reach the admins' inbox; `sf backup [list\|verify]` and `sf restore --yes`. Off-machine copies are up to the setup (mount or sync `SF_BACKUP_DIR`) |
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
| 4.1 | Spec amendment → plan revision with task changes, affected tasks paused | ⬜ |
| 4.2 | Re-plan, keep/modify/cancel/add applied to tasks | 🟡 Re-plan in delivery (3.3) gives the decomposer the current plan and the reason; applying a revision keeps every task's progress, cancels dropped tasks but never a merged or deployed one, and starts a new task at once when its dependencies were delivered earlier (a follow-up). The plan screen shows keep/modify/cancel/add (3.5). To do: tell the decomposer each task's live state, reject plans that break the rules by state (§5.5), pause and restart a modified task in flight, follow-ups planned without a person after a failed verification |
| 4.3 | Verifier, AC coverage markers, follow-up plan revisions | 🟡 The coder marks tests with `# covers: F-<n>/AC-<k>` and the reviewer insists on them. Once every task is delivered, SF runs each AC's marked tests on `main` in the sandbox, and the verifier agent judges ACs no test covers. All met: `done`. Otherwise `blocked_human` with the AC table on the feature page: Retry verifies again, Plan follow-ups starts a plan revision with the failing ACs as its reason. To do: follow-ups planned without a person once re-planning applies keep/modify/cancel/add (4.2); post-deploy smoke checks; runners other than pytest |
| 4.4 | `pipeline` tasks, `.factory/cd.md`, opt-in `workflows` permission | ⬜ |
| 4.5 | Combined mode, reminders | ⬜ |
| 4.6 | Metrics and cost reporting | ⬜ The cost ledger (3.11) records every agent run with tokens and cost; to do: the product metrics (§11) and reports over them |

**Exit:** a spec changed during delivery re-plans only the affected tasks.
