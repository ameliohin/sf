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
| 0.6 | End-to-end: `/sf ping` → agent reads the repo → replies | ✅ Real comment on the playground answered in 14 s for $0.002 |
| 0.7 | Playground monorepo | ✅ `0rgMeliohin/sf-playground` (Python/uv, 3 packages), ruleset, CODEOWNERS, auto-merge |

## Phase 1: Planning flow

**Goal:** a feature becomes an approved spec and an approved plan, both committed to the repo, and the plan turns into tasks.

| # | Deliverable | Status |
|---|---|---|
| 1.1 | `sf doctor` and `sf init`: check repo setup (§6.6), PR adding `.factory/` | ♻️ ⬜ (`sf github check` exists) |
| 1.2 | Policy and roles: loader, role resolver, solo mode | ♻️ 🟡 Loader, validation, spec- and plan-gate role resolver and solo mode done; code gate, team-role validation at install to do |
| 1.3 | RepoGraph: uv workspace provider | ✅ uv workspace and top-level-directory fallback, CODEOWNERS, `sf repo graph` |
| 1.4 | Feature state machine, labels, status block, reconciler v0 | ♻️ 🟡 State machine, store with history, labels, status block, `/sf start`, `/sf cancel`, `/sf retry`, write-access check, reconciler v0 (re-advances active features every 10 min and at startup) done |
| 1.5 | Triage and the `needs_info` loop | ⬜ |
| 1.6 | Spec writer, `sf/validate` for specs, critic loop | ♻️ 🟡 Spec parsing and validation; spec writer with validation retries (≤3), drafts stored, `blocked_human` with questions and `/sf retry`. `sf/validate` check run on every PR head (annotations, re-run on pushes via the open-PRs probe). To do: critic loop |
| 1.7 | Spec PR, `sf/approvals`, auto-merge, review comments | ♻️ ✅ Spec PR opened by the App (verified commit), `sf/approvals` (roles from the base branch's policy and CODEOWNERS, solo mode, approvals of the head commit only), auto-merge, changes requested → revision on the same PR with per-comment replies and re-requested review, review-round limit, merge → `decomposing`, close → cancelled |
| 1.8 | Decomposer: `plan.md`, `sf/validate` for plans, plan critic | ♻️ 🟡 Read-only decomposer agent on the commit that merged the spec, returns tasks; SF renders `plan.md` and validates it (≤3 attempts, round-trip check). Plan PR with the same lifecycle as the spec PR (auto-merge, `sf/approvals` with the plan gate, revisions with replies, round limit). `sf/validate` checks plans against the merged spec on the base branch. To do: plan critic, rebuilding the generated summary after human edits |
| 1.9 | Plan PR → task issues, key↔issue map | ♻️ ✅ On merge: one issue per task (dependencies first), sub-issue of the feature, native `blocked_by` dependencies plus `Depends on` in the body, `sf:state/ready`/`blocked`, links to spec and plan at their approved commits; `tasks` table and body markers make it idempotent; feature → `in_delivery` with a **Tasks** line in the status block. Changed keys update their issue, cancelled keys close as not planned |
| 1.10 | Evals: 5–10 sample features | ⬜ |

**Exit:** a real feature in the playground gets an approved spec and plan with no manual editing. Dogfooding on the `sf` repo starts here.

## Phase 2: Delivery flow

**Goal:** an `S` task goes from the factory to a merged change on its own.

| # | Deliverable | Status |
|---|---|---|
| 2.1 | Task state machine, scheduler, path locks, budgets | 🟡 Task states with optimistic transitions, repo-wide scheduler (parallelism limit, path locks from `touches` globs, feature budget), merged task → dependents `ready`, all merged → feature `verifying`, `/sf retry` on a task. To do: per-task budget caps, `sf:paused` |
| 2.2 | Coder role (edit + shell in the sandbox), affected tests | ✅ Coder runs only in the Docker sandbox; SF reads the change from git, drops build leftovers, rejects files outside `touches`, runs the repo's lint/format checks (`[tool.sf] checks`, else ruff) and the affected tests in the sandbox, feeds problems back (≤3 runs); `spec_problem`/`blocked` stop and ask a human |
| 2.3 | SF owns git: commit, push, PR, allowed-path checks | ✅ Multi-file commits through the Git Data API (verified, no token in git, `Sf-Job` trailer makes retries reuse the commit), branch `sf/task-<n>`, PR `Closes #task · Part of #feature` |
| 2.4 | Reviewer role (Codex), review loop, CI-failure loop | ♻️ 🟡 Read-only reviewer agent on every head commit (SF posts a `COMMENT` review with findings on diff lines, and `sf/review`); failed CI (annotations + log tail), blocking findings and human "changes requested" go back to the coder in one round, replies on the addressed comments; `max_review_rounds` then stop with `sf:human`, `/sf retry` for more rounds; code gate in `sf/approvals` (reviewer pass, plus `tech_owners` on risky paths or when the reviewer's rounds ran out). Codex adapter (`codex exec` in the Docker sandbox, read-only workspace for read-only roles, strict output schema, the factory's own login) and per-role routing with fallback (`SF_AGENTS=code_reviewer=codex`; a backend that is unavailable passes the run on). To do: routing from the repo's `.factory/config.yaml` |
| 2.5 | Auto-merge and deployment tracking | ♻️ ✅ Task PRs merge through auto-merge (armed on open, re-armed if GitHub drops it, API merge when the PR is already clean). Deploy targets per package (`[tool.sf] deploy_targets`, GitHub environment names); a merged task's targets are those of the packages its change affects, read at the merge commit. The poller follows the newest deployments (`deployment_finished`); a task is `deployed` once a successful deployment in each target contains its merge commit (status block, comments on failure and on deploy); no targets: merged is final. Feature → `verifying` when every task is delivered |
| 2.6 | Agy adapter | ⬜ |

**Exit:** the factory implements its own `S` tasks.

## Phase 3: Factory UI

**Goal:** humans work only in the factory's UI. GitHub keeps the code, CI and CD.

| # | Deliverable | Status |
|---|---|---|
| 3.1 | Web server and accounts: FastAPI + HTMX in `sf serve`, users and teams, login (password or passkey), sessions, CSRF, the solo admin account | 🟡 UI in `sf serve` and alone as `sf web` (localhost:8780); users and teams with `sf user` / `sf team` (first admin from the CLI only); scrypt passwords, login throttling per user and address; server-side sessions (only the token's hash stored, ended on password change or disable); CSRF bound to the session, origin check; CSP and no-store headers; read-only features list as the home page. To do: passkeys, vendoring HTMX (with the first interactive screen) |
| 3.2 | Work items owned by the factory: features created in the UI, feature numbers, tasks as `F-<n>/T<k>`, branch `sf/task-<n>-t<k>`; retire labels, status blocks, comment commands and task issues; migrate the playground's features and tasks | ⬜ |
| 3.3 | Inbox, board, feature page; buttons for start, pause, resume, cancel, retry, re-plan, spec change; questions and answers (`needs_info`, `blocked_human`) | ⬜ |
| 3.4 | Spec review screen: rendered spec, `sf/validate` and critic findings, diff between revisions, threads anchored to sections and ACs, edit as a new revision, request changes, approve | ⬜ |
| 3.5 | Plan review screen: task dependency graph, AC coverage, task editor, keep/modify/cancel/add table | ⬜ |
| 3.6 | Task screen: diff with the reviewer's findings on lines, CI results, comments, request changes, approve, transcripts | ⬜ |
| 3.7 | Gate and merge path: approvals pinned to content hash or head SHA, gate evaluator (replaces `sf/approvals`), `sf/gate` status, merge pinned to the SHA, specs and plans committed through PRs SF merges at once, policy `owners` instead of CODEOWNERS, human-opened PRs through the gate, merge log of every SHA SF merged | ⬜ |
| 3.8 | GitHub reduced to code: poller watches only PRs, `main`, CI and deployments; App drops the issues permission; `sf doctor` checks the new ruleset (PR required, 0 approvals, `sf/gate` + CI) or accepts opt-in `main_protection: unprotected` for private repos on GitHub Free; reconciler checks every new commit on `main` against the merge log, flags foreign commits and stops merging until an admin acknowledges, and notices when the ruleset disappears | ⬜ |
| 3.9 | Live updates (SSE), notifications, daily digest in the inbox | ⬜ |
| 3.10 | Postgres backups and a tested restore | ⬜ |

**Exit:** a feature goes through planning and delivery without opening GitHub's web UI.

## Phase 4: Closed loop

| # | Deliverable | Status |
|---|---|---|
| 4.1 | Spec amendment → plan revision with task changes, affected tasks paused | ⬜ |
| 4.2 | Re-plan, keep/modify/cancel/add applied to tasks | ⬜ |
| 4.3 | Verifier, AC coverage markers, follow-up plan revisions | ⬜ |
| 4.4 | `pipeline` tasks, `.factory/cd.md`, opt-in `workflows` permission | ⬜ |
| 4.5 | Combined mode, reminders | ⬜ |
| 4.6 | Metrics and cost reporting | ⬜ |

**Exit:** a spec changed during delivery re-plans only the affected tasks.
