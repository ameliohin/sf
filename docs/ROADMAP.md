# Roadmap

Built on the phases in [ARCHITECTURE.md §13](ARCHITECTURE.md#13-delivery-plan). Status as of 2026-12-05.

✅ done · 🟡 partly done · ⏳ in progress · ⬜ not started

## Phase 0: Foundation

**Goal:** a GitHub event triggers an agent run in a sandbox, and the result comes back to GitHub.

| # | Deliverable | Status |
|---|---|---|
| 0.1 | Project skeleton: uv, ruff, pyright, pytest, CI, Postgres (docker-compose) | ✅ Plain SQL migrations instead of Alembic; no pre-commit yet |
| 0.2 | Pydantic schemas: spec, `TaskPlan`, `policy.yaml`, `config.yaml` | 🟡 `Findings` (critic and reviewer output) still to do |
| 0.3 | GitHub App auth, event source, event log | ✅ Poller with ETags instead of webhooks (no public IP needed); `sf poll` |
| 0.4 | Job queue and workers | ✅ Postgres `SKIP LOCKED`, leases, retries with backoff, dead jobs; `sf serve` |
| 0.5 | Agent layer v0: `AgentBackend`, Claude adapter, Docker sandbox, transcripts | ✅ Local sandbox tested live; Docker sandbox waits for a `claude setup-token` token |
| 0.6 | End-to-end: `/sf ping` → agent reads the repo → replies | ✅ Real comment on the playground answered in 14 s for $0.002 |
| 0.7 | Playground monorepo | ✅ `0rgMeliohin/sf-playground` (Python/uv, 3 packages), ruleset, CODEOWNERS, auto-merge |

## Phase 1: Planning flow

**Goal:** a feature issue becomes an approved spec PR and an approved plan PR, and the plan turns into task issues.

| # | Deliverable | Status |
|---|---|---|
| 1.1 | `sf doctor` and `sf init`: check repo setup (§6.6), PR adding `.factory/` | ⬜ (`sf github check` exists) |
| 1.2 | Policy and roles: loader, role resolver, solo mode | 🟡 Loader, validation, spec- and plan-gate role resolver and solo mode done; code gate, team-role validation at install to do |
| 1.3 | RepoGraph: uv workspace provider | ✅ uv workspace and top-level-directory fallback, CODEOWNERS, `sf repo graph` |
| 1.4 | Feature state machine, labels, status block, reconciler v0 | 🟡 State machine, store with history, labels, status block, `/sf start`, `/sf cancel`, `/sf retry`, write-access check, reconciler v0 (re-advances active features every 10 min and at startup) done |
| 1.5 | Triage and the `needs_info` loop | ⬜ |
| 1.6 | Spec writer, `sf/validate` for specs, critic loop | 🟡 Spec parsing and validation; spec writer with validation retries (≤3), drafts stored, `blocked_human` with questions and `/sf retry`. `sf/validate` check run on every PR head (annotations, re-run on pushes via the open-PRs probe). To do: critic loop |
| 1.7 | Spec PR, `sf/approvals`, auto-merge, review comments | ✅ Spec PR opened by the App (verified commit), `sf/approvals` (roles from the base branch's policy and CODEOWNERS, solo mode, approvals of the head commit only), auto-merge, changes requested → revision on the same PR with per-comment replies and re-requested review, review-round limit, merge → `decomposing`, close → cancelled |
| 1.8 | Decomposer: `plan.md`, `sf/validate` for plans, plan critic | 🟡 Read-only decomposer agent on the commit that merged the spec, returns tasks; SF renders `plan.md` and validates it (≤3 attempts, round-trip check). Plan PR with the same lifecycle as the spec PR (auto-merge, `sf/approvals` with the plan gate, revisions with replies, round limit). `sf/validate` checks plans against the merged spec on the base branch. To do: plan critic, rebuilding the generated summary after human edits |
| 1.9 | Plan PR → task issues, key↔issue map | ✅ On merge: one issue per task (dependencies first), sub-issue of the feature, native `blocked_by` dependencies plus `Depends on` in the body, `sf:state/ready`/`blocked`, links to spec and plan at their approved commits; `tasks` table and body markers make it idempotent; feature → `in_delivery` with a **Tasks** line in the status block. Changed keys update their issue, cancelled keys close as not planned |
| 1.10 | Evals: 5–10 sample features | ⬜ |

**Exit:** a real feature in the playground goes through both PRs with no manual editing. Dogfooding on the `sf` repo starts here.

## Phase 2: Delivery flow

**Goal:** an `S` task goes from issue to merged PR on its own.

| # | Deliverable | Status |
|---|---|---|
| 2.1 | Task state machine, scheduler, path locks, budgets | 🟡 Task states with optimistic transitions, repo-wide scheduler (parallelism limit, path locks from `touches` globs, feature budget), merged task → dependents `ready`, all merged → feature `verifying`, `/sf retry` on a task. To do: per-task budget caps, `sf:paused` |
| 2.2 | Coder role (edit + shell in the sandbox), affected tests | ✅ Coder runs only in the Docker sandbox; SF reads the change from git, drops build leftovers, rejects files outside `touches`, runs the repo's lint/format checks (`[tool.sf] checks`, else ruff) and the affected tests in the sandbox, feeds problems back (≤3 runs); `spec_problem`/`blocked` stop and ask a human |
| 2.3 | SF owns git: commit, push, PR, allowed-path checks | ✅ Multi-file commits through the Git Data API (verified, no token in git, `Sf-Job` trailer makes retries reuse the commit), branch `sf/task-<n>`, PR `Closes #task · Part of #feature` |
| 2.4 | Reviewer role (Codex), review loop, CI-failure loop | 🟡 Read-only reviewer agent on every head commit (SF posts a `COMMENT` review with findings on diff lines, and `sf/review`); failed CI (annotations + log tail), blocking findings and human "changes requested" go back to the coder in one round, replies on the addressed comments; `max_review_rounds` then stop with `sf:human`, `/sf retry` for more rounds; code gate in `sf/approvals` (reviewer pass, plus `tech_owners` on risky paths or when the reviewer's rounds ran out). Codex adapter (`codex exec` in the Docker sandbox, read-only workspace for read-only roles, strict output schema, the factory's own login) and per-role routing with fallback (`SF_AGENTS=code_reviewer=codex`; a backend that is unavailable passes the run on). To do: routing from the repo's `.factory/config.yaml` |
| 2.5 | Auto-merge and deployment tracking | ✅ Task PRs merge through auto-merge (armed on open, re-armed if GitHub drops it, API merge when the PR is already clean). Deploy targets per package (`[tool.sf] deploy_targets`, GitHub environment names); a merged task's targets are those of the packages its change affects, read at the merge commit. The poller follows the newest deployments (`deployment_finished`); a task is `deployed` once a successful deployment in each target contains its merge commit (status block, comments on failure and on deploy); no targets: merged is final. Feature → `verifying` when every task is delivered |
| 2.6 | Agy adapter | ⬜ |

**Exit:** the factory implements its own `S` tasks.

## Phase 3: Closed loop

| # | Deliverable | Status |
|---|---|---|
| 3.1 | Spec amendment PR → plan PR with task changes, affected tasks paused | ⬜ |
| 3.2 | `/sf replan`, keep/modify/cancel/add applied to issues | ⬜ |
| 3.3 | Verifier, AC coverage markers, follow-up plan PRs | ⬜ |
| 3.4 | `pipeline` tasks, `.factory/cd.md`, opt-in `workflows` permission | ⬜ |
| 3.5 | Combined mode, daily digest, reminders | ⬜ |
| 3.6 | Metrics and cost reporting | ⬜ |

**Exit:** a spec changed during delivery re-plans only the affected tasks.
