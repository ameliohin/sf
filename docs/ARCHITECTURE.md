# Software Factory: Architecture

Status: draft v0.5 · 2026-12-23

Changes in v0.5 (decided 2026-12-23):
- **GitHub is only for code:** repository, branches, CI and the repo's own CD. Features, tasks, reviews, comments and approvals move into the factory.
- **The factory's own web UI** (FastAPI + HTMX) replaces GitHub issues, PR reviews and comments as the human interface (§3).
- **Approvals happen in the factory UI** and are enforced by the factory's gate. They are no longer GitHub reviews (§6). GitHub's ruleset now only makes sure every change to `main` passed CI and the factory's `sf/gate` check.
- GitHub Issues, labels, status blocks and `/sf` comment commands are retired. CODEOWNERS and auto-merge are no longer used.
- The factory database is now the source of truth for work items and can no longer be rebuilt from GitHub, so backups are required (§8.6).
- New unprotected mode for private repos on GitHub Free, which can't enforce rulesets. SF detects foreign commits on `main` and stops merging until an admin acknowledges them (§6.6, §8.4).

Settled while building Phase 3 (2026-12-23):
- `sf/gate` is a check run, so the App needs Checks **write** (§8.1).
- A missing or incomplete ruleset doesn't stop `sf serve`: SF keeps planning and reviewing, but doesn't merge until it's fixed. `sf doctor` reports it as a failure (§6.6).
- Live updates come from Postgres `NOTIFY` triggers. Notifications record what entered someone's inbox, and the daily digest is a notification too (§8.7).
- Backups are verified by a restore into a scratch database every day (§8.6).
- One SF instance serves every repo its GitHub App installation covers (§8.6). A feature belongs to one repo.
- Every agent run goes into a cost ledger, failed runs included; a repo can have a daily budget. Going over a budget makes work wait instead of blocking it (§11).
- Verification runs an AC's marked tests on `main` and has the agent judge ACs without tests; a failure waits for a person, who verifies again or plans follow-up tasks (§5.6).

Changes in v0.4:
- New §8.5: event sources. Webhooks, polling or both, including exactly what the poller requests.
- New §8.6: hosting. The factory doesn't need a public IP.

Changes in v0.3:
- New §6.2: roles and decision ownership.
- Gates in the policy now refer to roles, not people.
- New solo mode, for a single human who fills every role, with a path to adding people later.

Changes in v0.2:
- The plan is now a file in the repo (`plan.md`) and is approved in its own review, after the spec.
- One approval mechanism for everything.
- New `planning.mode` option.

## 1. Purpose

The Software Factory (SF) is an autonomous system that writes software in a monorepo hosted on GitHub. Humans work with it only through **its own web UI**. GitHub only hosts the code and runs CI.

Most coding agents start from a ready-made task. SF also does the work that comes before tasks exist. It runs **two separate flows**:

| Flow | Input | Output |
|---|---|---|
| **Planning** | Feature (created in the factory UI) | Approved spec and approved plan committed to the repo, plus tasks in the factory |
| **Delivery** | Task (in the factory) | Merged change, deployed by the repo's standard CD |

The two flows are connected by a feedback loop. If delivery finds that a spec is wrong, it raises a *spec change request*. Planning then amends the spec, gets it approved again, and re-plans the affected tasks.

### Goals

- Turn a feature description into a reviewed spec and a set of tasks that can be merged one at a time, with traceability from each task back to the spec.
- Use one approval mechanism everywhere: **a human approves in the factory UI**, and the approval covers exactly the content they saw.
- Let a per-repo policy decide *who* must approve, through roles rather than named people. Start with one human and add people later without a redesign. Reviewers don't need GitHub accounts.
- Give review a UI built for it: specs rendered with their acceptance criteria, plans as dependency graphs, code with the reviewer agent's findings and CI next to the diff.
- Treat model backends as replaceable: Claude, Codex and Agy sit behind one wrapper.
- Deploy only through standard CD, never with ad-hoc deploy scripts.

### Non-goals (v1)

- Using GitHub issues, PR reviews or comments as an interface.
- Running a deploy itself. SF stops at merge and watches the CD that follows.
- Code hosts other than GitHub. GitHub access is limited to code operations (§8.1), which keeps a later `Forge` interface small: GitLab is planned behind one (roadmap Phase 8).

## 2. Core concepts

| Concept | Lives in | Identifier |
|---|---|---|
| **Feature** | Factory database | Number, shown as `F-123` |
| **Spec** | Drafts and revisions in the database. The approved version in `specs/<feature#>-<slug>/spec.md` | Feature number + `version` |
| **Acceptance criterion (AC)** | A heading inside the spec | `AC-<n>`, anchor `#ac-<n>` |
| **Plan** | Drafts in the database. The approved revision in `specs/<feature#>-<slug>/plan.md` | Feature number + `revision` |
| **Task** | Factory database, created from the approved plan | `T<n>` within its feature, shown as `F-123/T2` |
| **Review** | Factory database: comments, change requests and approvals on one revision of a spec, plan or code change | Review ID |
| **Run** | One agent invocation | Run ID in the database |

**Sources of truth:**
- The **repo** holds the approved specs and plans: *what* to build and *how* it is split. Both are frozen once committed.
- The **factory database** holds everything else people and agents work on: features, tasks, drafts, comments, reviews, approvals, runs, the job queue and the audit log. It is the only copy, so it is backed up (§8.6).
- **GitHub** holds code, branches, pull requests (used to carry changes into `main`), CI results and deployments.

IDs never change and are never reused:
- Feature numbers, AC IDs and task keys stay stable across versions and revisions.
- A removed AC or task is marked as removed and keeps its number.

## 3. Factory UI and data model

### 3.1 Screens

| Screen | Shows | Actions |
|---|---|---|
| **Inbox** | Everything waiting on you: reviews, questions, blocked work. The daily digest lives here too | Open the item |
| **Board** | Features by state: triage, spec, plan, delivery, verifying, done. Cost and blocked items at a glance. Each tile lists the feature's tasks as lines coloured by state (planned while the plan is in review, then waiting, ready, coding, in review, needs you, merged, deployed), the full title and state on hover | New feature, start |
| **Feature** | Description, state, timeline of transitions, spec and plan links, tasks, cost against budget | Start, pause, resume, cancel, re-plan, raise a spec change, retry, change the owner, raise the risk |
| **Spec review** | The rendered spec, critic findings, `sf/validate` results, a diff from the previous revision, threaded comments anchored to sections and ACs, approval status per role | Comment, edit (creates a new revision), request changes, approve |
| **Plan review** | Tasks as a dependency graph, AC coverage, sizes and `touches` paths, the keep/modify/cancel/add table for amendments | Comment on a task, edit tasks, request changes, approve |
| **Task** | State, attempts, the coder's notes, the diff with the reviewer agent's findings on lines, CI results, deploy status, transcripts | Comment on lines, request changes, approve (when the policy wants a human), retry, pause, cancel |
| **Runs** | Every agent run: role, backend, model, cost, duration, and its transcript as readable steps (what the agent said and thought, commands with output, files read and edited, the final answer), live while it runs. Listed on the task, spec, plan and feature screens | Download the transcript |
| **Spending** | The cost ledger by role, feature, model, backend and day (§11) | — |
| **Settings** | Admins: the backend, model and budget per run of each agent role (with per-repo overrides), the fallback, the coder limit, workers, the digest hour; warnings (a backend without login, a reviewer on the coder's backend); every version with author and changes (§9.1) | Save |

The UI updates live (§8.7).

### 3.2 Linking

Everything is tied to the **feature number**, which exists before any spec, plan or task.

```
Feature F-123 "Bulk export"
 ├─ spec  v1 → specs/123-bulk-export/spec.md   committed @ a1b2c3d
 ├─ plan  r1 → specs/123-bulk-export/plan.md   committed @ d4e5f6a
 └─ tasks
     ├─ F-123/T1  implements spec.md@a1b2c3d#ac-1 · plan.md@d4e5f6a#t1 · PR #137, branch sf/task-123-t1
     ├─ F-123/T2  ...
     └─ ...
```

- **Path:** `specs/<feature#>-<slug>/`. SF finds the folder by its number prefix, so renaming the slug is harmless.
- **Tasks** point to the spec and the plan at their **approved commits**. Amending either one never quietly changes what an existing task means.
- **Branches:** `sf/spec-<n>`, `sf/plan-<n>` (amendments add `-v2`, `-r2`) and `sf/task-<n>-t<k>`.
- **Pull requests** opened by SF link to the factory page of the feature or task. A hidden marker (`<!-- sf:artifact … -->`) lets SF find its own PRs again.

### 3.3 Human interaction

- **Approvals** happen only through the Approve button on a review screen (§6). A comment never approves anything.
- **Comments** are threads anchored to a spec section or AC, a plan task, or a diff line. Requesting changes sends every open thread to the agent, which revises the artifact and replies in each thread saying what changed.
- **Questions** from SF (triage's `needs_info`, a `blocked_human` stop) appear in the inbox. The answer is a reply in the UI.
- **Editing:** a human can edit a draft spec or plan directly. The edit becomes a new revision by that person. Agents always start from the latest revision.
- **Actions** (start, re-plan, spec change, retry, pause, resume, cancel) are buttons. Each is checked against the person's roles (§6.2).

### 3.4 Accounts

- SF has its own users and teams. Reviewers don't need a GitHub account.
- Solo mode starts with a single admin account. Login uses a password or a passkey (WebAuthn, discoverable credentials added on the account page). OIDC can be added later for teams.
- Sessions use secure cookies with CSRF protection. Every action is recorded in the audit log with the person who did it.

## 4. State machines

### 4.1 Feature (planning flow, `planning.mode: separate`)

```mermaid
stateDiagram-v2
    [*] --> draft
    draft --> triage: started
    triage --> needs_info: unclear
    needs_info --> triage: human answered
    triage --> spec_drafting
    spec_drafting --> spec_review
    spec_review --> spec_drafting: critics found issues (≤ N rounds)
    spec_review --> spec_approval: reviewers notified
    spec_approval --> spec_drafting: changes requested
    spec_approval --> decomposing: approved and committed
    decomposing --> plan_review
    plan_review --> decomposing: validation or critics failed (≤ N rounds)
    plan_review --> plan_approval: reviewers notified
    plan_approval --> decomposing: changes requested
    plan_approval --> in_delivery: approved and committed, tasks created
    in_delivery --> spec_drafting: spec change request
    in_delivery --> decomposing: re-plan
    in_delivery --> verifying: all tasks deployed
    verifying --> decomposing: ACs failing, follow-up tasks needed
    verifying --> done
    done --> [*]
```

Every state can also move to `blocked_human` (retries used up, budget exceeded, or an error) or to `cancelled`.

**What each state does:**

- **draft:** The feature exists in the UI but SF doesn't act on it yet.
- **triage:** The agent checks whether the feature is clear enough to spec. If not, it asks numbered questions and moves to `needs_info`.
- **spec_drafting:**
  - The agent builds an impact map (§7) and writes `spec.md` using the template (§5.1). The draft is stored as a new revision.
  - After changes are requested, the writer starts from the latest revision, including any human edits, plus every open comment thread.
- **spec_review:** Deterministic checks and the spec critic (§5.2). Blocking findings go back to the writer, up to `limits.max_critic_rounds` times. The UI calls this state "spec critic"; people review in `spec_approval`.
- **spec_approval:** SF notifies the roles the policy names (§6.4) and waits. When the gate passes, SF commits the spec (§6.1).
- **decomposing:** The decomposer works from the **committed** spec and returns a plan (§5.3).
- **plan_review:** Deterministic validation (`sf/validate`) and the plan critic, with the same loop ("plan critic" in the UI).
- **plan_approval:** Same as spec approval, with plan reviewers. Once the plan is committed, SF creates or updates the tasks (§5.4).
- **in_delivery:** Tasks run the delivery flow.
- **verifying:** See §5.6.

### 4.2 Combined mode: dropped

Combined mode would have reviewed the spec and the plan of a small, low-risk feature together, with one approval and one commit. **It was dropped (v0.6):** the plan would be drafted before the spec is approved, so every feature that failed the conditions, and every spec sent back for changes, would pay for a plan that is thrown away and drafted again. That is real spend to save one click. Spec and plan are always approved separately. `planning.mode` and `planning.combined_if` are still accepted in `policy.yaml`, so existing files load, but nothing reads them.

### 4.3 Task (delivery flow)

```mermaid
stateDiagram-v2
    [*] --> blocked: has open dependencies
    [*] --> ready
    blocked --> ready: dependencies done
    ready --> in_progress: scheduler picks it (path locks free)
    in_progress --> in_review: change pushed, PR opened
    in_progress --> spec_change_requested: agent reports spec problem
    in_review --> in_progress: review or CI requested changes (≤ N attempts)
    in_review --> merged: gate passed, CI green, SF merged
    merged --> deployed: CD deployment succeeded
    deployed --> [*]
    spec_change_requested --> ready: new spec and plan approved, task kept or modified
```

A task cancelled by re-planning moves to `cancelled` and its PR, if any, is closed.

**What each state does:**

- **in_progress:**
  1. SF creates branch `sf/task-<n>-t<k>` from the latest `main`.
  2. The coder agent implements the task and its tests in a sandbox (§9.3).
  3. SF runs the repo's checks and the affected tests (§7).
  4. SF commits, pushes and opens a PR that links to the task page.
- **in_review:**
  - The reviewer agent, on a different backend, reviews each head commit. Its findings appear on the diff lines in the task screen. CI runs on GitHub.
    - Each finding is a thread that lives across rounds. The next review gets the open ones (with ids) and the coder's summary of its fix, and says of each whether it is fixed or still open. SF resolves a fixed thread ("Fixed in `abc1234`: …") and replies in an open one ("Still open on `abc1234`: …"); a new finding at the place of an open one becomes a reply, not a near-copy. A blocking finding the review leaves unanswered stays open and keeps the verdict at request changes.
  - Humans review in the task screen if the policy requires it (§6.4).
  - Failed CI, blocking findings and human change requests send the task back to `in_progress`, all in one round.
    - CI feedback is the failed checks' annotations and the end of their job logs.
    - Once the fix is pushed, SF answers each addressed comment thread.
  - After `limits.max_review_rounds` rounds SF stops sending the task back and asks a human in the inbox, naming the findings that stayed open and after how many fixes (`data.stuck_on`).
  - When the coder stops because what it needs is outside the task's paths, the task's owner can **Allow more files** on the task screen (filled in with the files the coder named): they are kept on the task (`data.allowed_extra`), added to the plan's paths for the coder and the code reviewer, said in a note, and the task is retried.
    - The human can approve the change (which stands in for the reviewer agent), push a fix to the branch, or press Retry for more rounds.
  - When the gate passes and CI is green, SF merges (§6.1).
- **merged:**
  - SF watches the GitHub Deployments API (GitHub Actions reports there when a job names an `environment`).
  - A task's `deploy_targets` are the environments of the packages its change affects (`[tool.sf] deploy_targets` in each package's manifest), read at the merge commit.
  - A task is `deployed` when every target has a successful deployment of a commit that contains the task's merge commit. A later deploy carries earlier merges too.
  - A failed deployment is reported on the task once. The task stays `merged` until a later deployment succeeds.
  - If no CD applies to the task, `merged` counts as final.
- **spec_change_requested:**
  - Raised by the coder agent through structured output (`{"status": "spec_problem", "notes": …}`), only for the feature's own spec: an earlier feature's AC is superseded instead (§5.7). The task records the problem and the spec commit it stopped on.
  - While any task of the feature waits here, its other ready tasks don't start: they'd build on a spec that's about to change. Tasks already in flight go on, and may report problems of their own.
  - **Change the spec** on the feature page opens with every waiting task's problem as its reason, so one spec change settles them all. The task screen shows the problem and links there. **Retry** instead sends the task back to `ready` when the spec is right as it is.
  - The feature goes back to `spec_drafting`. Once a plan made from the new spec is applied, each waiting task goes back to `ready` (or `blocked` behind its dependencies), unless the plan cancels it. A re-plan on the same spec leaves it waiting.

## 5. Planning flow in detail

### 5.1 Spec: `spec.md`

```markdown
---
feature: 123
version: 1
status: draft | approved | superseded
risk: low | high
packages: [apps/web, services/export]
---

# Bulk export

## Problem
## Scope
## Non-goals
## Supersedes           <!-- earlier features' ACs this one replaces (§5.7); often empty -->
## Behavior
## Acceptance criteria
### AC-1: Export up to 10k rows as CSV
Given … When … Then …
### AC-2: …
## Contracts            <!-- API, events, DB schema; exact shapes -->
## Smoke checks         <!-- optional: HTTP checks SF sends once deployed (§5.6) -->
## Affected packages    <!-- generated from the impact map -->
## Risks and rollout    <!-- flags, migrations, backward compatibility -->
## Open questions       <!-- must be empty before approval -->
```

**Rules:**
- AC IDs are stable. Removed ACs are struck through, never renumbered.
- `version` goes up with each approved spec.

### 5.2 Spec review

**Deterministic checks (`sf/validate`).** They run on every revision, including human edits, and again just before the commit:
- Front-matter is valid.
- At least one AC exists.
- Every AC has Given/When/Then.
- No open questions remain.
- The packages listed exist in the repo graph.
- AC IDs weren't renumbered.

A failed `sf/validate` blocks approval. A human can't overrule it.

**LLM critics:** completeness, consistency with `docs/adr/*` and existing specs, security and privacy, testability of each AC, and scope creep.

Each critic returns structured findings: `{severity, ref, problem, fix}`, where `ref` is a section, AC or task. Blocking findings send the document back to its writer as review notes (the writer may keep it and say why), up to `limits.max_critic_rounds` times (2); suggestions aren't sent back. Then, or when nothing is blocking, the revision goes to people, and the review screen shows the critique: what is still blocking, the suggestions, the backend it ran on, earlier rounds. One critic per document today (spec, plan) covering all the checks above; a critic runs read-only on the commit the draft was written from.

**Cross-model.** The router runs a critic on another backend than the writer's latest run (the ledger knows it): the critic's own routes on other backends first, else any other backend the factory offers with its default model; the writer's backend only when no other can run. **A critic never stops a feature:** if it fails, the revision goes to people with a note that nobody checked it.

### 5.3 Plan: `plan.md`

The decomposer is a read-only agent. It receives the committed spec (at its SHA), the impact map and the repo graph, and returns a `TaskPlan`:

```python
class PlannedTask(BaseModel):
    key: str                    # "T1"; stable across revisions, never reused
    title: str
    kind: Literal["code", "migration", "contract", "pipeline", "docs"]
    package: str                # main package
    touches: list[str]          # path globs it will modify
    implements: list[str]       # ["AC-1", "AC-3"]
    acceptance: list[str]       # task-level criteria
    tests: list[str]            # tests the task must add or change
    depends_on: list[str]       # task keys
    size: Literal["S", "M", "L"]

class TaskPlan(BaseModel):
    feature: int
    spec_version: int
    spec_sha: str
    revision: int
    tasks: list[PlannedTask]
```

**SF renders `plan.md` from the `TaskPlan` itself**, not the agent. That keeps the format exact:

````markdown
---
feature: 123
spec_version: 1
spec_sha: a1b2c3d
revision: 1
---
# Plan: Bulk export

<!-- sf:generated: summary, rebuilt from the task sections below -->
| Task | Kind | Package | Implements | Depends on | Size |
|------|------|---------|------------|------------|------|
| T1 | contract | services/export | AC-1 | — | S |
| T2 | code | services/export | AC-1, AC-2 | T1 | M |
| T3 | code | apps/web | AC-3 | T1 | M |

```mermaid
graph LR; T1-->T2; T1-->T3
```

AC coverage: AC-1 ✅ T1,T2 · AC-2 ✅ T2 · AC-3 ✅ T3
<!-- /sf:generated -->

## Tasks

### T1: Export job API contract
- kind: contract
- package: services/export
- touches: `services/export/api/**`
- implements: AC-1
- depends_on: —
- size: S

**Acceptance**
- …

**Tests**
- …
````

**Humans may edit the plan in the plan review screen.** The edit is a new revision of the `TaskPlan`. SF re-renders `plan.md`, rebuilds the summary and re-runs validation.

**Validation in code (`sf/validate`), on every revision and before the commit:**

| Check | Rule |
|---|---|
| Parse | Every task section parses into a valid `PlannedTask` |
| Spec pin | `spec_sha` is the committed spec. `spec_version` matches |
| Coverage | Every AC in the spec is implemented by at least one task |
| Traceability | Every task implements at least one AC, or is `kind` `pipeline`/`docs` with a reason |
| Graph | No cycles. Every `depends_on` key exists |
| Size | No `L` tasks unless the policy allows them. At most `max_tasks_per_feature` tasks |
| Ordering | `contract` and `migration` tasks come before the code that uses them |
| Main stays green | User-visible behavior goes behind a feature flag if it spans more than one task |
| CD | Any deployable package without a pipeline gets a `pipeline` task that blocks its deploy (see §10) |
| Stable keys | No key is reused or renumbered from the previous revision |

**Plan critic agent:** feasibility, task boundaries (each task can be merged alone and leaves `main` green), missing work such as migrations, docs or flags, and how realistic the sizes are.

### 5.4 From the committed plan to tasks

Once a plan is committed, SF applies it to the feature's tasks:

| Plan change | Task action |
|---|---|
| New key | Create the task, starting in `blocked` or `ready` |
| Changed key | Update the task. If it is in progress, it goes back to `ready` with a note |
| Removed key | Cancel the task and close its PR, if it has one |
| Unchanged key | Move its links to the new spec and plan commits |

### 5.5 Amendments

There are two triggers, and each goes through the normal gates:

| Trigger | Reviews |
|---|---|
| **Spec change** (delivery finds the spec is wrong, or a human raises one) | A new spec version is reviewed and approved, then a new plan revision |
| **Plan-only change** (re-plan, verification found gaps, or a task proved too big) | A new plan revision only. The spec isn't re-reviewed |

For a new plan revision, the decomposer receives:
- the current plan, with the live state of each task
- the spec diff, if there is one
- the reason for re-planning

It returns a new `TaskPlan`. SF labels each task `keep | modify | cancel | add` and shows that table on the plan review screen, so reviewers see the change to the plan as a diff.

**Constraints by task state:**

| Task state | Allowed operations |
|---|---|
| `merged` / `deployed` | `keep`, or `add` a follow-up task. History is never rewritten |
| `in_progress` / `in_review` | Paused while the amendment is open, then `keep`, `modify` or `cancel` |
| Not started | Any operation |

**What is built (v0.6, the lean version).** An amendment opens only while no task of the feature is in flight (`in_progress` or `in_review`): Re-plan and Change the spec wait, in the UI and in their handlers, until those tasks are merged or stopped. So no task is ever paused or restarted by a plan, and the `in_progress` / `in_review` row above doesn't arise yet. Meanwhile a stuck task can't be retried around the open amendment. The decomposer is given each task's state with the rules above, and plan validation rejects a revision that cancels or changes a merged or deployed task (`plan.shipped`; it goes back to the agent like any other problem). A stuck task (`blocked_human`) can be **split**: a re-plan that must cancel it (`plan.split`) and replace it with smaller tasks, told why it got stuck. Applying a revision closes the PR of each task it cancels. A larger change in flight is a new feature.

After a spec change, the decomposer is also given the ACs the new version added, changed or removed, compared with the spec the current plan was made from (its `spec_sha`). Every added or changed AC needs a task that isn't delivered yet (`plan.spec_change`): a merged task built the old version, so it stays as it is and a follow-up builds the change. A merged task may keep listing an AC that was removed. The plan review screen shows the AC changes with what each changed AC said before.

### 5.6 Feature verification

When all tasks are delivered, SF checks each AC of the approved spec on `main`:

1. **Find its tests.** Tests name the ACs they check in a marker comment on the line above the test function: `# covers: F-14/AC-2` (several: `# covers: F-14/AC-1, F-14/AC-3`). The coder is told to write them, and the reviewer treats a missing marker for an AC the task implements as blocking. A marker belongs to the next test function within a few lines, else to the function around it, else to its whole file.
2. **Run them.** SF runs an AC's tests in the sandbox at `main` (`uv run pytest <node IDs>`). All green: the AC **passed**. Tests that ran and failed (exit code 1): it **failed**. Anything else means the tests **couldn't run**: an install that failed before them (no network), pytest's usage, collection or internal errors (2–5), a timeout, a test command SF can't build. That says nothing about the code, so it never leads to follow-ups: SF verifies again 5 minutes later, twice, and then stops the feature (`blocked_human`) with the output and **Retry**. CI can't be asked instead: it reports jobs, not single tests.
3. **Judge the rest.** The ACs no test covers go to the verifier agent (read only), which reads the code and says for each whether it's met, with evidence. Met: **judged**. Otherwise: **not met**. A judged AC counts as met, but the report says no test backs it.
4. **Smoke checks.** When the feature changes what a deployed service answers, its spec can hold a `## Smoke checks` section: one fenced YAML list, approved with the spec and checked by validation (`spec.smoke`) and the spec critic.

   ```yaml
   - id: SC-1
     title: DB status answers
     request: GET /db/status      # a method and a path, never an address
     expect: {status: 200, json: {db: ok}}   # json: these fields with these values; contains: text
     envs: [staging]              # optional: only there
   ```

   SF sends each check itself (no agent, no sandbox, no cost) to every environment the feature's tasks deployed to, as GitHub reports them. The address comes from `environments.<name>.url` in `.factory/config.yaml`, else from the URL the deployment reported. A header may read `${SF_SMOKE_…}` from the factory's environment, so a token stays out of the repo; `smoke: false` keeps SF away from an environment. A check that fails is tried again twice, 10 s apart, since a deploy may still be warming up; redirects aren't followed. A failed check fails the verification like an AC that isn't met. A check that can't run (no address, a missing variable, smoke off, an environment the feature didn't deploy to) is **skipped** and shown, but doesn't fail it.

The result is an AC table, with the smoke checks under it, on the feature page and a note in the conversation. Every AC passed or judged and no smoke check failed: the feature is **done**. Otherwise SF starts a plan-only revision (§5.5) itself, its reason drafted from the failing ACs; the plan goes to its gate like any other, its new tasks are delivered, and the feature is verified again. It does this at most `limits.max_followup_rounds` times (2 by default) and only with money left in the feature's budget. After that the feature goes to `blocked_human` and a person decides: **Retry** verifies again (after a fix on `main`), and **Plan follow-ups** starts the same revision by hand, its reason prefilled. A retried verifier job reuses its stored result instead of running again.

### 5.7 Superseded criteria

A newer feature wins over older ones. When an AC of the feature being built contradicts an AC of an earlier feature (lower number), the earlier one is **superseded**. That is the point of the change, not a spec problem, so nothing stops for it. SF flags it, and asks a person only when it can break an existing feature.

- **In planning.** The spec writer lists them in the spec's `## Supersedes` section, one bullet each: `- F-16/AC-3 by AC-5: the API paths now also include /health`. People approve them with the spec. Validation (`spec.supersedes`) rejects a malformed line, a feature that isn't older, or a `by` that isn't one of the spec's ACs. The decomposer then finds the tests that cover each superseded AC, by their `covers:` markers in the checkout at the spec's commit, and adds those files to the `touches` of each task that implements the replacing AC.
- **In delivery.** For what planning missed, the coder doesn't return `spec_problem`. It updates the old test to the new behaviour, without weakening or deleting it, and adds the new AC to its marker (`# covers: F-16/AC-3, F-19/AC-5`). It then reports the supersession (`supersedes`: earlier, by, why, files). SF accepts a changed file outside the task's paths only if a reported supersession lists it **and** its version at the base commit had a `covers:` marker that names the superseded AC. Anything else goes back to the coder as before. `spec_problem` is now only for the feature's own spec.
- **Flagged and reviewed.** The supersessions are recorded on the task (`data.supersedes`) and listed in the PR body. A note goes to the feature's conversation. The task and feature screens show a **Supersedes earlier criteria** card. The review agent is given the list and checks that each contradiction is real and that the old test now checks the new behaviour; a fake one, or a test emptied to pass, is blocking.
- **Rated by impact.** The review agent also rates each one by what else depends on the old behaviour, after reading the code that uses it. It is **contained** when only what this feature means to change changes. It is **breaking** when it can break an existing feature or its users: other code, another feature, API or CLI clients, scripts or stored data rely on the old behaviour, or a contract is removed or changed incompatibly. When unsure, the agent says breaking.
  - A contained one is only flagged: the code gate passes on the agent's approval as usual.
  - A breaking one, or one the review didn't rate, adds a reason to the code gate: "A human must review: F-19/AC-5 supersedes F-16/AC-3, which can break an existing feature (…)". The code gate's roles must then approve the head commit before SF merges. A warning note says so.
  - The card tags each one: *contained*, *can break existing features* (with the review's reason), or *not rated yet*. The rating belongs to the reviewed commit, so a new push is rated again.
- **Withdrawn.** A fix round tells the coder which supersessions are recorded. When review finds one isn't real, the coder lists it in `withdrawn` and puts the earlier test back as on `main`; a withdrawal of something not recorded, or one that leaves a file only it allowed changed, is refused. SF drops it from `data.supersedes`, keeps it in `data.withdrawn_supersedes` (when, by which job) and posts a note. The card shows it struck through; the gate stops asking about it.

The earlier feature's spec isn't rewritten: its spec stays the record of what was decided then, and the newer spec's `Supersedes` section and the double marker link the two.

### 5.8 The roadmap

Each repo has a roadmap: the features it plans to build, numbered `M.N` (milestone, feature) with a title and a brief description, grouped into milestones built in order. It is a list, not a source of work: nothing on it becomes a feature request until a person converts a milestone. The **Roadmap** page (before Board in the navigation) shows it, with a chat under it.

- **Changed only through the chat.** A person writes to the roadmap agent (role `roadmap`, read only). It reads the repo at `main`, the roadmap with the state of the features already converted, and the conversation, and answers. When the roadmap should change, its answer carries a **proposal**: every milestone after the converted ones as it should be, each feature by its current number or as `new-k`, with the features it `needs`, and the numbers it removes. The page shows the result marked *new*, *changed*, *moved from …* and *removed*, with **Accept** and **Reject**. Accepting saves the roadmap's next version; a proposal made on an older version is out of date and is refused, and a newer proposal replaces an open one.
- **Rules SF checks** (`sf.roadmap.apply`): a feature needs only features of its own milestone or earlier ones, and the needs form no circle; every feature of a milestone that isn't converted is either kept or listed as removed, so nothing is dropped by omission; titles aren't empty and no milestone is empty. A refused proposal goes back to the agent with the reasons, up to 3 attempts; then the chat says what was wrong.
- **Conversion.** Milestones convert in order, the first not converted only, each once: **Convert to feature requests** makes one draft per feature, owned by the person who converts; **Convert and start** starts those whose needs are delivered and marks the rest to start by themselves when they are (§5.9). Each request keeps its roadmap needs, as the feature requests they became. A request's description is the feature's, with its place on the roadmap and the features it builds on (and the requests they became). The milestone is then **locked**: its features can't be changed, moved or removed, nothing is added to it, and no milestone goes before it; further work goes into a later milestone. A conversion and an accepted change never run at the same time for one repo (an advisory lock), so a double click makes one set of features.
- **History.** Every accepted change and every conversion is a version of the whole roadmap, with its author and a one-line summary (`roadmap_versions`); the conversation is kept with it (`roadmap_messages`). The agent's runs go into the cost ledger under the repo, with no feature.
- **Who.** Anyone signed in, in a repo SF is on for: the same people who can create features.
- **Few needs.** The agent is told that a feature with needs waits for them, so it lists a need only when a feature truly builds on another's code, prefers slices that work on their own, and puts a shared foundation in a small early feature so the ones after it run side by side.

### 5.9 Features that need other features

A feature's spec and plan are written against the code on `main`. A feature that builds on another one, planned before that one is built, gets a spec and plan for code that doesn't exist yet, and its critics rightly block it. So a feature can **need** others (`features.needs`, set from the roadmap on conversion), and it is planned only once they are **delivered**: every task merged, meaning the feature is `verifying` or `done`, or stopped while verifying. It doesn't wait for verification: the code is on `main` by then. Features that need nothing from each other still run at the same time.

- **Start when ready.** A draft with needs not yet delivered offers **Start when ready** and **Start anyway**. The first marks it (`starts_when_ready_by`, the person it will start as); **Convert and start** marks such drafts the same way. A marked draft shows **Start now** and **Don't wait**.
- **Starting by itself.** When a feature reaches `verifying`, SF queues `feature.start_ready` for the repo, and the reconciler queues it every pass: each marked draft whose needs are all delivered gets the usual `feature.start` job, keyed like the button's, so a click at the same time makes one job.
- **Seen.** The feature page lists its needs and their state, and says what a marked draft waits for; the board's tile and the roadmap say "waits for F-n". In the inbox a marked draft is a draft item ("Starts by itself once F-n is delivered"): it waits on SF, not on a person. If a feature it needs is cancelled it can never start by itself, so it becomes a stop for its owner: "Waits for F-n, which was cancelled: start it anyway or cancel it".
- **Not yet:** needs set by hand, needs on features in other repos (roadmap 5.5).

## 6. Approvals and risk policy

### 6.1 One mechanism: approval in the factory UI

| Gate | Reviewed in | Who approves | How it reaches `main` |
|---|---|---|---|
| **Spec** | Spec review screen | Spec roles (§6.4) | SF commits it through a PR it merges at once |
| **Plan** | Plan review screen | Plan roles (§6.4) | Same as the spec |
| **Code** | Task screen | Reviewer agent, plus humans only if the policy matches | SF merges the task PR once CI is green |
| **Deploy** | The repo's CD | Whoever the CD names (e.g. GitHub Environment reviewers) | SF only watches |

**An approval** is an append-only record: who, which roles it counts for, which gate, and exactly what was approved. That is the revision's content hash for specs and plans, and the head commit SHA for code. A new revision or a new push makes earlier approvals stale, so an approval always covers exactly what gets merged.

**The merge path** is the only way SF changes `main`:

1. The **gate evaluator** checks the policy against the approvals for that exact content, plus `sf/validate`.
2. SF posts a passing `sf/gate` commit status on the PR's head SHA.
3. SF merges through the merge API, pinned to that SHA. A push between step 1 and step 3 makes the merge fail, and the gate runs again.

**What GitHub still enforces** (§6.6): every change to `main` goes through a PR, and a PR merges only with a green `sf/gate` and green CI. So no person or agent can push around the factory, and nothing merges with failing CI. A private repo on GitHub Free can't have that ruleset. It runs in unprotected mode, where SF detects foreign commits on `main` instead of GitHub preventing them (§6.6).

**Trade-off (accepted 2026-12-23):** whether the *right people* approved is now decided by the factory, not by GitHub. A bug in the gate evaluator could let an unapproved change through. The safeguards:
- The gate evaluator is a small, separate module with exhaustive tests, and it is a high-risk path in SF's own policy.
- Approvals are append-only and pinned to content. The merge step re-checks them immediately before merging.
- The fixed rules (§6.4) are hard-coded, not configured.
- Every approval and merge is in the audit log.

**Pull requests people open themselves** are shown in the factory as code reviews and go through the same gate with the code policy. They always need a human approval, and the author never approves their own change, except under the solo-mode rule below.

### 6.2 Roles and decision ownership

**Principle:**
- **Humans** decide whether something is worth building, and accept the risk.
- **SF** decides whether something is valid and complete, and enforces who must approve.
- **GitHub** makes sure every change went through CI and through SF's gate.

The policy and the gates refer only to **roles**, never to people. Today every role points to one person. Adding people later means pointing roles at them, with no other changes.

#### Roles

| Role | Owns | Resolved from |
|---|---|---|
| `feature_owner` | Starting, prioritizing and cancelling a feature. Behavior and scope at the spec gate. Unblocking `blocked_human` | The feature's owner field: its creator, unless reassigned |
| `product_approvers` | Optional product sign-off on specs. If the list is empty, the role is not used | Factory users or teams |
| `tech_owners` | Contracts and risks at the spec gate. The plan gate. Risky code changes | The `owners` of the affected packages in the policy (§6.4) |
| `factory_admins` | `.factory/` (policy, config, prompts), budgets, users, overriding factory decisions | Factory users or teams |
| `release_approvers` | Production deploys | Whoever the repo's CD names. Listed in the policy for documentation; the CD enforces it |

#### Who decides at each gate

| Gate | Decision | Decides | Advises | Enforces |
|---|---|---|---|---|
| Start | Is this feature worth building now? | `feature_owner` | — | SF |
| Triage | Is the feature clear enough to spec? | SF (triage agent) | `feature_owner` answers questions | SF |
| 1. Spec | Right behavior and scope? Acceptable contracts and risks? | `feature_owner` + `product_approvers` + `tech_owners` | Spec critics | Gate evaluator |
| 2. Plan | A sensible split and order of the work? | `tech_owners` | Plan critic, `sf/validate` | Gate evaluator |
| 3. Code | Correct and safe to merge? | CI + reviewer agent. `tech_owners` only on risky paths | Reviewer agent | Gate evaluator, CI through the ruleset |
| 4. Deploy | Ship to production now? | `release_approvers` | CD checks | The repo's CD |
| Verify | Is the feature done? | SF (AC coverage). `feature_owner` can reopen it | Verifier agent | SF |

#### Decisions only humans make

| Decision | Who |
|---|---|
| Start, prioritize or cancel a feature | `feature_owner` |
| Raise risk to high | Any user. SF can raise risk, but **only a human can lower it** |
| Accept a spec change raised during delivery | The spec gate's approvers |
| Unblock `blocked_human` (retry, raise the budget, or cancel) | `feature_owner` |
| Overrule a critic agent | The gate's approver. A human approval wins over a non-blocking finding, but **never over a failed `sf/validate`** |
| Change the policy or anything in `.factory/` | `factory_admins` |

#### Decisions SF makes on its own

- Whether a feature is clear enough, and which questions to ask.
- First-pass risk classification. SF can only raise risk.
- Critic loops and retries, within the policy limits.
- Task split, ordering and scheduling, inside the approved plan.
- Whom to notify. SF only applies the policy's role mapping; it never chooses people itself.

#### Solo mode

To begin with, one person fills every role. `solo_mode: true` lets a single approval count for every role that person holds. `forbid_self_approval` stays `false`, because the same person creates features and approves their specs.

**Self-approval.** In solo mode the author of a change may approve it for a role that nobody else holds. This covers a pull request you open yourself on GitHub, which would otherwise wait forever. The gate notes it ("Solo mode: … may approve their own change"), and the merge log records the author as the approver. As soon as a second person holds that role, the author can't approve it any more, so a second pair of eyes comes back without a config change. With `solo_mode: false` the author never approves their own change.

To make up for having one human, solo mode tightens a few rules:
- **Cross-model critics are mandatory.** Spec and plan critics must run on a different backend from the writer.
- **Fewer interruptions:**
  - human code review only on risky paths
  - one daily digest in the inbox listing everything waiting
- **Escalation** goes to the digest, because there is no one else to escalate to.

#### Adding people

| Step | Action |
|---|---|
| 1 | Invite them to the factory. They need no GitHub access unless they will push code |
| 2 | Add them to a team, or point a role or package `owners` entry at them in `policy.yaml` |
| 3 | Set `solo_mode: false` once the gates have separate people for separate roles |
| 4 | The `policy.yaml` change is approved by `factory_admins` like any other change |

When roles point to **teams**, adding a person later is just team membership, with no file change.

SF validates the role mapping at install time and on every policy change. It rejects a mapping where:
- a role points to a user or team that doesn't exist or is disabled, because that gate could never pass, or
- with `solo_mode: false`, a gate needs two roles that only the same single person can fill.

### 6.3 The gate evaluator

Static rules can't express "the owners of the packages this spec touches must approve", because the affected packages change from feature to feature. The gate evaluator does it:

- It runs on every approval, change request, new revision, push and policy change.
- It resolves the gate's roles to people (§6.2). An approval from any member of a role's team counts for that role.
- It passes only when every required role has an approval **of the current content**, and `sf/validate` passes.
- Every review screen shows what is still needed: "Waiting for: feature_owner ✅ you · tech_owners services/export ✅ · tech_owners apps/web ⏳ team-web".
- For code, its result is also posted as the `sf/gate` status on the PR's head commit (§6.1).

### 6.4 Policy (`.factory/policy.yaml`)

The policy lives in the repo, so it is versioned with the code. Changing it is a gated change that needs `factory_admins`.

- **The rule.** A pull request that changes anything under `.factory/` needs a `factory_admins` approval, as the policy on `main` names them (a change never judges itself). If it changes only `.factory/`, that is the only human requirement; with code in it, the code's owners approve too. If the policy's admins match nobody (the template's placeholder in a repo that has no policy yet), the factory's admin users decide, so the change can still pass.
- **The editor** (Admin → Repos → Edit policy, admins only) edits a repo's `policy.yaml` and `config.yaml`. A form covers who approves (the admin, product and release lists, owners), solo mode, self-approval, the limits, the reminders and how `main` is protected; the rest (gates, risk, smoke-check environments) is edited as YAML on the same page. The form changes only the lines whose value changes, so people's comments, blank lines and columns stay, and a commented-out example (`# budget_usd_per_day: 20`) is uncommented in place. Each edit is read back; a layout the form can't follow is refused, with the YAML tab as the way. Before anything leaves the factory, the preview shows what changes in words and as a diff, checked against the schema and the factory's users and teams.
- **The proposal.** SF commits the changed files to a branch `sf/policy-<n>` and opens a pull request, which goes through the gate as a person's PR (§6.1) with the rule above; the proposer counts as its author. One policy PR per repo is open at a time: the editor starts from its files, and a new proposal adds a commit to it. A proposal made from files that changed meanwhile, on `main` or on that branch, is refused.

```yaml
planning:
  mode: separate                  # accepted for old files; combined mode was dropped (§4.2)

roles:                            # §6.2. Factory users and teams. Today everything resolves to one person
  feature_owner:     feature_owner_field
  product_approvers: []                       # empty = not used. Later: ["team:product"]
  tech_owners:       owners_of_affected_packages
  factory_admins:    ["alexander"]            # later: ["team:platform"]
  release_approvers: ["alexander"]            # documentation only; the repo's CD enforces it

owners:                           # package path globs → factory users or teams. Last match wins
  "*":               ["alexander"]
  # "services/export/**": ["team:export"]

solo_mode: true                   # one approval counts for every role the approver holds
                                  # and the author may approve their own change for a role
                                  # nobody else holds

# Role notation in gates:
#   tech_owners      = one approval per affected package
#   tech_owners:any  = one approval from the owners of any affected package
gates:
  spec:
    require:          [feature_owner, product_approvers, tech_owners]
    low_risk_require: [feature_owner, tech_owners:any]
  plan:
    require:          [tech_owners]
    low_risk_require: [tech_owners:any]
  code:
    human_required_if:
      - touches_paths: [".github/workflows/**", "**/migrations/**", "**/auth/**"]
      - diff_lines_gt: 400
    require: [tech_owners]

risk:
  high_if:
    - touches_paths: ["**/migrations/**", "**/auth/**", ".github/workflows/**"]
    - changes_public_api: true
    - packages_count_gt: 2
    - task_count_gt: 8

forbid_self_approval: false       # whether the feature author may approve its spec and plan

limits:
  max_review_rounds: 3
  max_task_attempts: 3
  max_tasks_per_feature: 15
  budget_usd_per_feature: 40
  budget_usd_per_day: 20          # optional: this repo's agent runs per local day
  max_followup_rounds: 2          # follow-up plans a failed verification starts by itself (0: none)
  max_critic_rounds: 2            # revisions a spec or plan critic asks for before people review

reminders:
  remind_after: 24h
  escalate_after: 72h             # to feature_owner, then factory_admins; in solo mode, the digest
```

**Fixed rules that config can't loosen:**
- Specs and plans always need **at least one human approval**.
- Changes to `.github/workflows/**` and `.factory/**` always need human approval.
- Every role points to an existing, active user or team (§6.2).
- No gate ever approves itself after a timeout.

### 6.5 Review lifecycle

- **Requesting review:** SF puts the item in the inbox of every person the gate needs and notifies them (§8.7).
- **Changes requested:** the writer, decomposer or coder agent receives every open thread. It revises the artifact, replies in each thread saying what changed, and the review starts again on the new revision.
- **Human edits** are kept as revisions. Agents always start from the latest one.
- **New revisions** make earlier approvals stale (§6.1).
- **Rejecting the feature:** the Cancel button on the feature or the review screen.
- **Audit:** the factory database records every comment, change request and approval with the person, the content approved and the time.

### 6.6 Required repo setup

SF checks these at install time (`sf doctor`, which fails without them) and again every 10 minutes. While any is missing, SF **doesn't merge**: it keeps planning and reviewing, and the problem shows up on the Admin page and in the admins' inbox. The exception is a repo that explicitly runs in unprotected mode (below):

- **A ruleset on `main`:**
  - require pull requests, with **0** required approvals (approvals live in the factory)
  - require the status checks `sf/gate` and the repo's CI
  - block force pushes and deletions
  - SF's GitHub App is **not** on the bypass list
- **The GitHub App installed** with the permissions in §8.1.
- **A `production` environment with required reviewers**, if the repo deploys and wants a deploy gate. That is the repo's CD choice; SF only watches it.

CODEOWNERS, auto-merge and a GitHub organization are no longer needed.

#### Unprotected mode (private repos on GitHub Free)

GitHub enforces rulesets on private repos only on paid plans (Pro, Team or Enterprise). On GitHub Free, a private repo can't have the ruleset above. A repo can still run SF if it opts in explicitly:

```yaml
# .factory/config.yaml
main_protection: unprotected      # ruleset (default) | unprotected
```

The same file says where smoke checks (§5.6) reach each deploy environment:

```yaml
environments:
  staging:
    url: https://staging.example.com          # else the URL the deployment reports
    headers: {Authorization: "Bearer ${SF_SMOKE_STAGING_TOKEN}"}
  production:
    smoke: false
```

- `sf doctor` then accepts a missing or unenforced ruleset. It reports the repo as unprotected, and every review screen shows that too.
- SF's own merge path (§6.1) is unchanged: it never merges without the gate.
- **The guarantee changes from preventing to detecting.** GitHub no longer stops a direct push to `main`. Instead, the reconciler checks every new commit on `main` against SF's merge log (§8.4). Any commit SF didn't merge itself, after a passing `sf/gate` on the same SHA, is a **foreign commit**:
  - it goes to the inbox of the `factory_admins`, with the commit, the author and the files changed;
  - SF stops merging into that repo until an admin acknowledges it (accepts the commit, or reverts it and then acknowledges);
  - the acknowledgement is recorded in the audit log.
- Recommended only while the repo has a single human, or for a playground. Once other people get write access, or the code matters, switch to a plan that enforces the ruleset and set `main_protection: ruleset`.

If `main_protection: ruleset` is set and the ruleset is later removed or stops being enforced (a plan downgrade, for example), the reconciler notices it, stops merging and raises it in the inbox. SF never silently drops to unprotected mode.

## 7. Monorepo awareness

A `RepoGraph` interface gives the pipelines a view of the repo's structure:

```python
class RepoGraph(Protocol):
    def packages(self) -> list[Package]: ...                    # name, path, owners, deployable
    def dependents(self, pkg: str) -> set[str]: ...             # reverse dependencies
    def owners(self, path: str) -> list[str]: ...               # from the policy's owners
    def affected(self, changed: list[str]) -> set[str]: ...     # packages touched by these paths
    def test_command(self, pkgs: set[str]) -> list[str]: ...    # how to test only these
    def node_test_command(self, nodes: list[str]) -> list[str]: ...  # exactly these tests
    def check_commands(self, files: list[str] | None) -> list[list[str]]: ...  # lint, format
```

Packages are identified by their repo-relative path (`apps/web`), the same id specs and plans use. Owners come from the policy's `owners` (last match wins). A package depends on another when one of its requirements names the other's distribution. `affected` returns the touched packages plus everything that depends on them; root build files (`pyproject.toml`, `uv.lock`) affect every package. A package counts as deployable if it lives under `services/` or `apps/`, unless its manifest sets `[tool.sf] deployable`. Its manifest's `[tool.sf] deploy_targets` lists the GitHub environments its CD deploys it to, e.g. `["staging", "production"]`; `deploy_targets(changed)` returns the targets of every affected package.

Each provider detects its workspace format. If none is found, the fallback treats each top-level directory as a package.

- **uv workspaces:** members from `[tool.uv.workspace]`, tests with `uv run pytest <packages>`, single tests as pytest node IDs, checks from `[tool.sf] checks` or ruff.
- **npm, pnpm and yarn workspaces:** members from `pnpm-workspace.yaml` or `package.json` `workspaces`; a package depends on another it lists in any dependency field; root manifests, lockfiles and shared `tsconfig` files affect every package. `"sf": {"deployable": …, "deploy_targets": […]}` in a package's `package.json` plays the part of `[tool.sf]`. The package manager comes from `packageManager`, else the lockfile. Commands install from the lockfile first (`pnpm install --frozen-lockfile`, `npm ci`, `yarn install --immutable`; without a lockfile one that writes none), with `CI=true` so watch-mode runners run once. Tests are each affected package's `test` script; a single test runs with Vitest's or Jest's `-t`, or `node --test --test-name-pattern`, when the package's script uses that runner, else the package's tests run. Checks are the root's `lint`, `typecheck` and `format:check` scripts. The sandbox image carries Node with npm, and pnpm and yarn through corepack.
- **Any repo:** `tests:` in `.factory/config.yaml` overrides the provider: `setup` (run first), `command` (`{packages}`, `{names}`), `single` (`{tests}`, `{files}`, `{pattern}`) and `checks`, each run with `sh -c`. Without `single`, a marker's tests run as their packages' tests. A config that can't be read stops only tests and checks, naming the problem.

`covers:` markers (§5.6) are comments: `# covers: F-21/AC-2` in Python, `// covers: …` in JavaScript, TypeScript and Go. A marker belongs to the test after it (pytest function, `test(…)`/`it(…)` call, `TestXxx` function), else to the test around it, else to its whole file. Installed and built code (`node_modules`, `dist`, `build`, hidden directories) is never searched.

**Uses:**
- Impact maps for specs
- Package and ownership data for decomposition
- Resolving `tech_owners` for the gates (§6.4)
- Path locks (§8.3)
- Running only the affected tests before opening a PR

## 8. System components

```
   Browser (you, later your team)
        │  HTTPS: pages, actions, live updates (SSE)
        ▼
┌──────────────────────────────────────────────────────────────────────┐
│ sf-server (Python)                                                   │
│  ├─ web UI: FastAPI + HTMX, login, review screens (§8.7)             │
│  ├─ event sources: UI actions | GitHub poller or webhooks ─► event log│
│  │                                          ─► orchestrator          │
│  ├─ orchestrator: feature/task state machines, policy, scheduler     │
│  ├─ gate evaluator: approvals, sf/validate, sf/gate, merge path      │
│  ├─ reconciler: DB ↔ GitHub code state                               │
│  └─ job queue (Postgres) ─► workers                                  │
│                                │                                     │
│  workers: pipelines (planning, delivery) ─► AgentBackend ─► sandbox  │
└───────────┬─────────────────────────────────────┬────────────────────┘
            ▼                                     ▼
 Postgres: features, tasks, drafts,     GitHub: code · branches · PRs as
 reviews, approvals, events, jobs,      transport · CI · deployments
 runs, locks, cost, users
```

### 8.1 GitHub App

**Permissions:**

| Scope | Access |
|---|---|
| Contents, pull requests | Read and write (branches, commits, PRs, merges) |
| Checks | Read and write (`sf/gate` and `sf/validate` are check runs) |
| Actions, deployments | Read |
| Metadata | Read |
| Workflows | Write, **only if** the repo opts in to SF writing CD (§10) |

Issues aren't needed.

**Webhook events:** `push`, `pull_request`, `check_suite`, `check_run`, `workflow_run`, `deployment_status`.

The app is **not** on any ruleset bypass list. It merges only through the merge path (§6.1).

### 8.2 Orchestrator

- **Event-driven.** UI actions (approve, comment, start, retry, …) and GitHub events go into one event log and are then mapped to state transitions. Duplicates are dropped: webhooks by delivery ID, polled events by object ID and update time, UI actions by request ID.
- **Idempotent transitions.** Each transition has a key `(feature or task, from_state, to_state, spec_version, plan_revision, attempt)`. Re-running a job never creates duplicate commits, PRs or comments. SF finds its existing PRs through hidden markers before creating new ones.
- **Job queue** in Postgres using `SELECT … FOR UPDATE SKIP LOCKED`, with retries and backoff. Temporal is the upgrade path if workflows get more complex.
- **Waiting for humans** costs nothing. The state is parked, and a later UI action resumes it. Reminder timers follow §6.4.

### 8.3 Scheduler

- A task becomes `ready` when its dependencies are `merged` (or `deployed`, if the policy says so).
- **Path locks:** a task takes locks on its `touches` globs. Ready tasks whose locks overlap are run one after another to avoid merge conflicts.
- **Limits:** per-repo concurrency (default 3 tasks running at once), per-task and per-feature budget.
- **Order:** features first in, first out. Inside a feature, tasks on the critical path go first.

### 8.4 Reconciler

A slow sync, every 10–15 minutes and on startup. The database is the truth for work items. The reconciler compares it with GitHub's code-side state and fixes any differences:
- open SF PRs and their head commits
- CI results
- merges to `main`, including commits of specs and plans
- deployments

It catches missed webhooks, changes made while the factory was offline, and pushes people made to SF branches.

**Watching `main`.** Every push to `main` the event source sees (and, after downtime, the jump from the last SHA it saw) is compared commit by commit: SF walks the new commits since the last SHA it checked. Each one must match an entry in SF's merge log: a merge SF made through the merge path, pinned to a SHA that had a passing `sf/gate`. A commit with no match is a foreign commit (§6.6). This runs in both protection modes. With the ruleset it should never fire, so a hit means the protection was bypassed or changed. The reconciler also re-reads the ruleset, so it notices when it disappears or stops being enforced.

### 8.5 Event sources: webhooks and polling

```yaml
# sf-server settings
event_source: poll        # webhook | poll | both
poll:
  active_interval: 20s    # while SF has open PRs or is waiting on CI
  idle_interval: 3m
```

| Mode | Needs a public URL | Delay | Use when |
|---|---|---|---|
| `webhook` | Yes, a public IP or a tunnel (§8.6) | Seconds | The server is reachable and always on |
| `poll` | **No** | Up to one interval | Running on a laptop or home machine, with no tunnel |
| `both` | Yes | Seconds | Production. Polling is the safety net for missed webhooks |

Human input no longer comes from GitHub, so the poller only watches code.

**Step 1, change detection, every cycle.** Each probe asks for the first page sorted by "most recently updated" and sends the last ETag in `If-None-Match`. If nothing changed, GitHub answers `304`, which **doesn't count against the rate limit**.

| Probe | Endpoint | Detects |
|---|---|---|
| Pull requests | `GET /repos/{o}/{r}/pulls?state=all&sort=updated&direction=desc` | SF PRs closed, reopened or pushed to; PRs people open themselves |
| Main branch | `GET /repos/{o}/{r}/branches/main` | Merges, including committed specs and plans |
| CI runs | `GET /repos/{o}/{r}/actions/runs`, filtered by SF branch or head SHA | CI finished on an SF branch |
| Deployments | `GET /repos/{o}/{r}/deployments` | New deploys of merged tasks |

If a probe returns changes, SF reads further pages until it reaches the last update time it already processed. ETags are tied to the token that made the request. The poller keeps its installation token for about 55 minutes.

**First cycle.** The poller records a baseline and emits nothing. History isn't replayed: the orchestrator is level-triggered and the reconciler reads current state.

**Step 2, details for what changed or is still active:**

| What | Endpoint | When |
|---|---|---|
| Check status | `GET /commits/{sha}/check-runs` | Head commit of open SF PRs waiting on CI |
| Deployment status | `GET /deployments/{id}/statuses` | Deployments of tasks in `merged` |

**Cost:** when nothing changes, a cycle is 4 probes, all returning `304`. With 5 active PRs, a cycle makes about 5–10 counted calls, far below the GitHub App limit of 5,000 calls an hour.

SF doesn't use `GET /repos/{o}/{r}/events`: GitHub documents it as delayed by 30 seconds to 6 hours.

### 8.6 Hosting

**Requirements:**
- Docker, because every agent run happens in a container (§9.3). That rules out serverless platforms.
- Postgres, **with backups**: it holds the only copy of features, reviews and approvals. `sf serve` runs a daily `pg_dump` (custom format, with a checksum) into `backup_dir`, then restores it into a scratch database and reads it back, so every kept dump is known to restore. It keeps the newest 14. A failed or stale backup goes to the admins' inbox. `backup_dir` should be on storage off the machine (a mounted volume, or synced with rclone or restic). `sf restore` brings a dump back.
- About 4 vCPU and 8 GB RAM for 3 agent runs in parallel.
- A public IP is **not** required for GitHub (polling works), but you need to reach the UI.

| Setup | Reaching the UI | Event source | Notes |
|---|---|---|---|
| Your machine | `localhost` | `poll` | Phases 0–2. The factory pauses when the machine sleeps, and the reconciler catches up afterwards |
| Always-on machine + Tailscale (or Cloudflare Tunnel) | Private hostname on your tailnet, or HTTPS through the tunnel | `poll`, or `both` with a tunnel | Tailscale keeps the UI off the public internet |
| Small VPS (Hetzner, DigitalOcean, Fly.io) | HTTPS with login | `both` | About €5–20 a month. Running 24/7 once dogfooding starts |

**Several repos.** One instance serves every repo its App installation covers (roadmap 3.11), not one instance per repo:
- Accounts, teams, the inbox, notifications, backups and the worker pool belong to the factory. Each repo has its own poller, working copy, `.factory/` policy and config, protection status and guard: a foreign commit on one repo's `main` stops merging only there.
- Feature numbers come from one sequence, so `F-<n>` is unique across repos.
- The coder limit is global (it protects the agents' quota). The repo with the fewest busy tasks starts next; between equals, the one that started a task longest ago. Path locks and dependencies stay within a repo. Daily budgets are per repo (§11).
- Which repos: every repo the App's installation covers, re-read every 10 minutes, unless `--repo` or `SF_REPOS` names them. A repo that leaves the installation stops being polled; its features stay in the database.
- **Turned off:** an admin can turn SF off for a repo the App covers (Admin page, `disabled_repos`). SF then stops polling it at once, runs none of its jobs (they stay queued) and doesn't check its protection; an agent already running finishes. Its features stay readable, and what people do on them is acted on once the repo is turned on again. New features can't be created in it.
- A feature belongs to exactly one repo. Work that spans two repos is two features: a merge can't be atomic across repos, and the spec, plan and gate each assume one repo.
- Run `sf serve` from a release or a separate checkout, never from a working copy the factory itself is changing.

**In every setup:**
- The UI requires login (§3.4) and is served over HTTPS whenever it leaves `localhost`.
- The webhook endpoint verifies the `X-Hub-Signature-256` signature and rejects requests that fail.

### 8.7 Web UI

- **Stack:** FastAPI with Jinja templates and HTMX (vendored), served by `sf serve`. No separate JavaScript build. Diffs, the plan's dependency graph (SVG) and Markdown are rendered on the server. Two small scripts of our own: live updates and passkeys.
- **Live updates:** triggers on the tables the UI shows send a Postgres `NOTIFY`. One connection listens and streams the changes to open pages over server-sent events. A page then reloads its content in place, or offers a reload while someone is typing.
- **Notifications:** the inbox is the primary channel. When an item enters someone's inbox, SF records a notification (a badge and a list). It turns read when the person opens it, visits the page it points to, or the item leaves their inbox, so the badge counts only what still needs looking at. Once a day each person gets a digest of what is waiting, oldest first, with anything past the escalation time flagged. An item that waits past the repo's `reminders.remind_after` (24 h) gets a reminder; past `escalate_after` (72 h) every other active admin is told what waits on whom (with no other admin, the digest's flag is the escalation). When a feature is done, its owner (admins, if it has no active owner) is told once, with what it cost. **Telegram** is the channel besides the inbox: the factory has one bot (its token in `~/.config/sf/telegram-token`), each person links their chat from the account page with a one-time code, and every notification made after that (new items, reminders, escalations, the digest) goes there too. SF reads the bot's messages by long polling, so no public address is needed; a failed send is retried for a day and shown on the account page.
- **Agent transcripts:** each run's transcript is written to a file as it runs (`~/.local/state/sf/runs/<run>.jsonl`). The screens list a feature's runs, the running ones first, from `running_agents` (a row from a run's start to its ledger record) and the ledger. A run's page turns Claude's and Codex's formats into one list of steps and reloads it every few seconds while the run goes on. Anything that looks like a secret (token formats, `NAME_TOKEN=…`, bearer headers, private keys) is shown as `[hidden]`, in the download too. Every signed-in user can read transcripts; they are kept `SF_TRANSCRIPT_DAYS` (90) and then deleted with the daily digest, while the ledger row stays.
- **The factory's own sandbox commands:** after the coder's agent is done, the factory runs the lint and format checks and the affected tests itself; the verifier runs each criterion's tests. No agent runs meanwhile, so each command has a row in `running_checks` while it runs: the task and feature pages show "Running in the sandbox now" with the command and since when, and the board tags the feature *checking*. Each command is logged with its exit code and duration.
- **Steps:** every feature and task shows one line of what is happening now, since when and what comes next (`orchestrator/steps.py`). It is worked out on each page load from the job queue (claimed jobs record `started_at`), the running agents and sandbox commands, and the work's own state: running, queued (how many ahead), scheduled, interrupted by a restart (a worker on this host whose process is gone, or a lease more than half lapsed), committing a document (the doc commit records each step in `data.committing`), waiting for a person, or stuck (in progress or in review with nothing run or queued for 30 minutes). Board tiles, task lines, the inbox, the roadmap and the **Activity** page (`/activity`: workers, running and queued jobs, jobs that failed in the last day) use the same lines. Jobs NOTIFY on insert and status change, except the frequent notification scans.
- **A task's timeline:** agent runs, the factory's notes on the task and the decisions on its commits, in one list, oldest first, with the total spent on agents.
- **Releases:** `#page` carries a hash of the static files. When a live swap brings a different hash, the tab reloads in full, so an open page never mixes old CSS and JavaScript with new markup.
- **The same actions as the API:** every button calls an endpoint that writes an event. Nothing in the UI changes state directly, so the orchestrator stays the only writer of transitions.

## 9. Agent layer

### 9.1 Unified wrapper

Every model backend is an **agent run**. Backends can edit files and run tools; they aren't plain chat-completion calls.

```python
class ToolPolicy(StrEnum):
    READ_ONLY = "read_only"            # triage, critics, decomposer, reviewer, verifier, roadmap
    EDIT = "edit"                      # spec writer
    EDIT_AND_SHELL = "edit_and_shell"  # coder

class AgentRequest(BaseModel):
    role: str
    prompt: str                        # rendered from a shared template
    workdir: Path
    tools: ToolPolicy
    output_schema: type[BaseModel] | None = None
    timeout_s: int = 1800
    budget_usd: float = 5.0

class Usage(BaseModel):
    input_tokens: int
    output_tokens: int
    cost_usd: float
    duration_s: float

class AgentResult(BaseModel):
    output: BaseModel | str
    changed_files: list[str]           # computed by SF from git, not reported by the agent
    usage: Usage
    transcript_path: Path

class AgentBackend(Protocol):
    name: str
    async def run(self, req: AgentRequest) -> AgentResult: ...
```

**Adapters:**

| Backend | Integration |
|---|---|
| `claude` | `claude-agent-sdk` (Python), with permission mode and allowed tools mapped from `ToolPolicy` |
| `codex` | `codex exec --json` in the Docker sandbox. Codex's own sandbox needs user namespaces the container doesn't grant, so it runs with approvals and sandbox off; read-only roles get the workspace mounted read-only. `--ignore-user-config --ignore-rules`, `--output-schema` (made strict), the factory's own login mounted as `CODEX_HOME` |
| `agy` | `agy -p` (print mode) through a subprocess: `--output-format json`, structured output with `--json-schema`, permissions with `--mode`, plus `--sandbox` |

**Rules:**
- **SF owns git and GitHub.** Agents never get a GitHub token. They edit only the working copy; SF commits, pushes and opens PRs.
- **Structured output:** the schema goes into the prompt (or the backend's native schema option), and the result is validated with Pydantic. On failure SF retries once with the validation errors, then fails the run.
- **Prompts** are shared Jinja templates in `prompts/<role>.md.j2`. Repos can add to them with `.factory/prompts/<role>.md`.
- **Routing** is set per role in the factory settings: each role has up to three routes (`backend · model · budget per run`) tried in turn, then the fallback. A backend that can't run (no login, over quota) passes the run to the next route; a run that fails on its own is not retried elsewhere.

**Where settings live (roadmap 5.6 built, 5.7 planned).** Each kind of setting lives where its changes belong:

| Kind | Examples | Where | How it changes |
|---|---|---|---|
| Operational | models and routing per role (`backend · model · budget per run`, first runs, the rest are fallbacks; global with per-repo overrides), parallel limit, workers, digest hour | Factory DB, versioned with author and time | Admins in the UI; applied at once through `NOTIFY`, no restart |
| Governance | gates, roles, owners, limits, `main_protection` | `.factory/policy.yaml`, `.factory/config.yaml` in the repo | A PR through the gate; the UI's editor opens it |
| Bootstrap and secrets | database URL, App ID and key path, ports, API keys | Environment | The server's operator, with a restart |

Models change often and don't change what may be merged, so they don't need a PR. Governance decides who may approve and merge, so it stays with the code and changes only through the gate.

How the factory settings work:
- **Versions:** every save is a row in `settings_versions` (scope `''` for the factory, `owner/name` for a repo's overrides) with its author and an optional note; the newest of each scope is in force. The page lists them with what each changed, and **Restore** puts an old one back in force as a new version (history is never rewritten).
- **Choosing a model:** one drop-down per route, grouped by backend: the backend's default; for Claude the aliases (`fable`, `opus`, `sonnet`, `haiku`: the newest of each family, so they change when a new version comes out) and the fixed versions (`claude-opus-5-5` and so on: the same until changed); for Codex the models in Codex's own list (`models_cache.json` in the factory's Codex login, else the user's `~/.codex`, so new ones appear without a release of SF); models runs have used; and **Other** to type any name the backend takes.
- **Applied at once:** the table NOTIFYs like the others (§8.7). `sf serve` reloads and the next run uses the new routes; a run already going finishes as it started. A higher coder limit starts waiting tasks at once; the worker pool grows or shrinks (a worker no longer wanted finishes its job first).
- **Resolution:** a role runs on the repo's routes if it has some, else the factory's, else only the fallback; every role tries the fallback after its own routes. An empty model is the backend's default (`SF_CLAUDE_MODEL`, Codex's own); an empty budget is the role's (coder $3, reviewer, verifier, spec writer and decomposer $2).
- **Checks on save:** errors block it (an invalid model name or budget, a fallback with no backend this factory offers); warnings are shown (a backend without login, one this factory doesn't offer, a reviewer on its author's backend).
- **Pins:** `SF_WORKERS`, `SF_MAX_PARALLEL_TASKS`, `SF_DIGEST_HOUR` (and `sf serve --workers`) pin their value: the page shows it read-only, useful for Phase 9 cells.
- **First version:** seeded from the older variables (`SF_AGENTS`, `SF_AGENT_FALLBACK`, `SF_*_MODEL`, the per-run budgets) or the defaults; after that those variables are ignored, with a warning in the log.
- **Spending by model:** the ledger records the model each run actually used: the version Claude reports (an alias resolved, e.g. `opus` → `claude-opus-5-5`), else the one asked for (Codex). The Spending page compares models by role (cost per first run, repeats, failures).
- The repo's `.factory/config.yaml` keeps only `main_protection` and the `environments` smoke checks reach (§5.6); an old `agents:` key there is ignored.

### 9.2 Roles

| Role | Tools | Output |
|---|---|---|
| triage | read only | `TriageResult{clear, questions[]}` |
| spec_writer | read only | `SpecDraft{markdown, summary}`. SF validates it and stores a revision |
| spec_critic | read only | `Findings[]` |
| decomposer | read only | `TaskPlan`. SF renders `plan.md` from it |
| plan_critic | read only | `Findings[]` |
| coder | edit and shell | `CoderResult{status: done \| spec_problem \| blocked, notes}` |
| code_reviewer | read only | `ReviewComments[]` |
| verifier | read only | `ACReport[]` |
| roadmap | read only | `AgentReply{reply, change: Proposal \| null}`. SF validates the proposal (§5.8) |

SF checks after each run that the agent changed only the paths its role allows.

### 9.3 Sandbox

- One ephemeral container per run, with a clean `git worktree` at the right commit.
- **No secrets** inside: no GitHub token, no CD secrets. The only credential is the model API key for that backend, ideally through a proxy.
- Network egress limited to package registries and the model API.
- CPU, memory and time limits. The container is destroyed after the run. The transcript and diff are saved.
- **A download cache per repo:** the home folder is a fresh tmpfs each run, so `~/.cache` is mounted from `~/.local/state/sf/caches/<owner>__<repo>/`, and uv's Python installs and npm's and pnpm's stores are pointed into it. Python and packages are downloaded once per repo, not for every test or check command (on sf-sandbox, a test run went from 3.5 minutes to 12 s). The cache is the repo's own: a run can leave things in it only for later runs of the same repo, whose code it can change anyway. Deleting the folder is safe; it fills again.

## 10. CD

**Scope:**
- SF never deploys directly. Delivery ends at merge.
- The repo's standard CD deploys (e.g. GitHub Actions with Environments).
- SF reads `deployment_status` and `workflow_run` events to move tasks to `deployed`.

**Writing CD:** if an affected deployable package has no pipeline, the plan includes a `pipeline` task. The coder writes `.github/workflows/…` following the conventions in `.factory/cd.md`.

- **The opt-in:** `cd: {write_workflows: true}` in `.factory/config.yaml` (a checkbox in the policy editor). Changing it is a `.factory/` change, so factory admins approve it. Without it, SF writes no workflow: plan validation (in the factory and in `sf/validate`, which reads the opt-in from the base branch, so a PR can't allow itself) rejects a task whose `touches` could reach `.github/workflows/`, and the coder refuses such a task.
- **What the decomposer sees:** a CD section with the repo's workflows and the environments they deploy to, the deployable packages no workflow seems to cover (none names the package's path or name, and none deploys to all its `deploy_targets`), whether SF may write workflows, and `.factory/cd.md`. Where it may, it adds a `pipeline` task for a package the feature needs deployed and that has no pipeline; where it may not, it says so in the plan's summary. A task that touches workflows must be a `pipeline` task.
- **The coder** gets the repo's conventions and fixed rules: no secret values in files, deploys through a GitHub Environment, least `permissions:`, pinned actions, no `pull_request_target` running the PR's code. `actionlint` (in the sandbox image) checks the workflow files with the other checks.
- **The code reviewer** gets a workflow checklist when the diff touches `.github/workflows/`, each item blocking.
- **The commit:** GitHub refuses workflow files from an App without the Workflows permission. The task then stops with what to grant, and **Retry** starts it again. `sf doctor` fails a repo that opts in while the App lacks `workflows: write`.

**Guardrails:**
- Workflow changes always need human approval (a fixed rule in §6.4).
- The `workflows` permission is granted only if the repo opts in.
- A production approval stays in the repo's CD (for example GitHub Environments with required reviewers). SF can't approve its own deployments.

## 11. Observability and cost

- **Cost ledger** (`agent_runs`): one row per agent run, failed runs included: repo, feature, task, role, backend, model, tokens, cost, duration, error and the transcript path. The router writes it, so no flow can skip it. The admin page shows it per day and repo for the last 14 days. The **Spending** page (v0.6) reports over it for 7, 30 or 90 days or everything, per repo: totals; by role, split into first runs and **repeats** (a run of a role on the same feature and task after its first: validation retries, revisions after review, rework rounds, re-reviews, verification again); by feature, split by phase (planning, delivery, verification); by role and model (cost per first run, repeats, failures: how models compare doing the same work); by backend; by day. It also shows failed runs and the average cost of features finished in the period. Repeats are judged against every earlier run, so a revision is a repeat even when the first draft was before the period.
- **What a cost is:** what the backend reports. Claude reports an estimate at API prices, which a subscription doesn't bill per run (there the real limit is the plan's quota, so tokens are recorded too). Codex reports tokens only, so its runs cost $0. A run that timed out reported nothing, so it costs $0 too.
- **Feature and task totals** come from successful runs through the flows; the ledger adds a failed run's cost to its feature and task, since the flow never sees it.
- **Budgets:**
  - Per run: the route's budget, else the role's (factory settings, §9.1), passed to the agent, which stops itself.
  - Per feature: `limits.budget_usd_per_feature`. A feature over it starts no new task.
  - Per repo per day: `limits.budget_usd_per_day` (optional), over the server's local day. A repo over it starts no spec draft, plan draft or task until the next day; reviews of work in flight and runs already going finish, so a day can end a little over. Every page shows a notice while a repo is held.
  - Nothing moves to `blocked_human` for a budget: the work waits, and the reconciler starts it once the budget allows.

**Product metrics** (these show whether planning is working). The Metrics page reports them per repo and period. They are read from the history SF keeps anyway (feature transitions, approvals, critiques, coding runs, verifications), so nothing is recorded for them alone; a period counts what ended in it, and times are wall-clock:

| Metric | What it shows |
|---|---|
| Critic rounds per spec and per plan | How often the first draft needs rework |
| Human change requests per spec and per plan review | How often reviewers disagree, and with which stage |
| Spec amendments per feature, plan-only amendments per feature | How often planning was wrong, and at which level |
| Tasks modified or cancelled by re-planning | How much an amendment disrupts the plan |
| Review wait time per gate | Where human time goes |
| Task attempts until merge | How often coding needs another try |
| Verifier failures | ACs not met when the feature looked finished |
| Lead time, feature → verified | End-to-end speed |

**Audit:** every state transition, comment, approval and merge is logged with who or what caused it: a person in the UI, a GitHub event or an agent run.

## 12. Repo layout

**Factory service:**

```
sf/
├─ pyproject.toml                # uv
├─ src/sf/
│  ├─ web/                       # FastAPI app, auth, routes, Jinja templates, static files
│  ├─ events/                    # webhook intake, poller, snapshots, event normalization
│  ├─ orchestrator/              # state machines, transitions, scheduler, reconciler
│  ├─ gate/                      # approvals, gate evaluator, sf/gate, merge path
│  ├─ checks/                    # sf/validate
│  ├─ pipelines/
│  │  ├─ planning/               # triage, spec, decompose, plan render/parse, apply to tasks, verify
│  │  └─ delivery/               # implement, review, merge, deploy tracking
│  ├─ agents/
│  │  ├─ base.py                 # AgentRequest, AgentResult, AgentBackend
│  │  └─ claude.py  codex.py  agy.py
│  ├─ sandbox/
│  ├─ github/                    # app auth, contents, commits, PRs, statuses, CI, deployments
│  ├─ repo/                      # RepoGraph and providers
│  ├─ policy/                    # policy.yaml loading and evaluation
│  ├─ models/                    # Pydantic schemas (TaskPlan, Findings, …)
│  └─ db/                        # stores, SQL migrations
├─ prompts/                      # <role>.md.j2
├─ tests/
└─ docs/ARCHITECTURE.md
```

**Installed in each target monorepo:**

```
.factory/
├─ config.yaml        # main_protection, environments for smoke checks (agent routing: factory settings, §9.1)
├─ policy.yaml        # planning mode, roles, owners, gates, risk, limits
├─ cd.md              # CD conventions for pipeline tasks
└─ prompts/           # optional prompt additions per role
specs/
└─ <feature#>-<slug>/
   ├─ spec.md
   └─ plan.md
```

## 13. Delivery plan

| Phase | Scope | Done when |
|---|---|---|
| **0. Foundation** | GitHub App, event sources, event log, job queue, `AgentBackend` with Claude adapter, sandbox | A GitHub event triggers an agent run in a sandbox and the result comes back |
| **1. Planning** | Triage, spec, plan, `sf/validate`, policy, plan → tasks. Humans implement the tasks | A real feature gets an approved spec and plan and becomes a valid task graph with no manual editing |
| **2. Delivery** | Scheduler, path locks, coder, task PR, reviewer, CI loop, merge, deployment tracking. Codex and Agy adapters | An `S` task goes from the factory to a merged PR on its own |
| **3. Factory UI** | Web UI and login, work items owned by the factory, review screens, gate evaluator and merge path, GitHub reduced to code | A feature goes through planning and delivery without opening GitHub's web UI |
| **4. Closed loop** | Spec and plan amendments, re-planning diffs, feature verification, `pipeline` tasks, metrics (combined mode dropped) | A spec change or re-plan during delivery keeps shipped work, changes only tasks not in flight, and a delivered feature is verified against its ACs |
| **5. Interface and improvements** | Board task lines, fingerprinted static files, agent transcripts in the UI, notification channels, dependencies between features across repos, factory settings in the DB edited in the UI (models per role), a policy editor that opens PRs | A day's work needs no logs, terminal or GitHub page |
| **6. Roadmap** | A roadmap per repo of milestones and `M.N` features, shaped in a chat with an agent, milestones built in order, a milestone converted into feature requests (drafts, or started at once) | A roadmap built in the chat turns its first milestone into features that go through planning |
| **7. UI improvements** | A step line on features and tasks, a steady task list, review findings as threads across rounds, withdrawn supersessions, a task timeline, open pages following a release, a clearer "needs you", an Activity page, roadmap progress | A person follows a feature from approval to verified on the screens alone, without the log or the database |
| **8. GitLab support** | A `Forge` interface with GitHub behind it, GitLab access per repo, merge requests, the factory's checks as commit statuses, protected branches and approval rules, a GitLab poller, CI feedback from pipelines, deploy tracking on environments, `.gitlab-ci.yml` for `pipeline` tasks | A feature in a GitLab repo goes from approval to verified in the same factory as a GitHub repo, without GitLab's web UI |
| **9. One factory per client** | Webhook receiver, a deployable cell, `sf setup` (App from a manifest), `sf init`, sandbox hardening, API keys only, off-machine backups, `sf fleet`, operator access and offboarding (§15) | A second organization runs features in its own cell on its own keys, and both cells upgrade with one command |

Phases 1 and 2 were first built on GitHub issues and PR reviews. Phase 3 moves what they built into the factory; see `docs/ROADMAP.md`.

## 14. Open questions

1. ~~**Notifications:**~~ decided: Telegram besides the inbox (roadmap 5.4). Email and Slack only if someone needs them.
2. **Deploy approval:** keep it in the repo's CD (GitHub Environments), or bring it into the factory UI as a fifth gate?
3. ~~**Migration:**~~ decided: start fresh. The playground's GitHub-based features and tasks were dropped; feature numbers continue from the highest one used.
4. **Agy permissions:** check how `--mode` values map to `ToolPolicy`. Headless mode and structured output are confirmed (`agy -p --output-format json --json-schema`).
5. ~~**Hosting:**~~ decided: one SF instance per organization, serving every repo its App installation covers (§8.6, roadmap 3.11).
6. ~~**Where to keep the AC coverage marker:**~~ decided: a comment above the test, `# covers: F-<n>/AC-<k>` (§5.6).
7. **Product approvers:** once other people join, who should own product sign-off on specs?
8. **Model costs for clients (§15):** the client's own API keys (recommended to start), or the operator's keys resold with metering?
9. **Where cells run (§15):** the operator's cloud account, or the client's own (stronger for security-minded clients, harder upgrades)?
10. **Operator access (§15):** can the operator see a client's code by default, or only when the client grants it?

## 15. One factory per client

sf as a managed service for clients, without multi-tenancy: each client gets a **cell**, a whole
factory of its own. Nothing that runs is shared between clients; the operator keeps only the
cells' settings and a way to deploy and watch them (roadmap Phase 9).

```
  Operator: fleet/<client>/.env (settings, version, domain)
            sf fleet deploy | upgrade | status | backup
                  │ SSH / deploy           │ /healthz, spend
  ┌───────────────▼──────────────────────┐
  │ Cell "acme": its own VM              │
  │  Caddy (TLS) ← acme.sf.<domain>      │
  │  sf serve: UI, orchestrator, workers │ ← webhooks: GitHub App "sf-acme" on acme's org
  │  Postgres (acme only)                │ → model APIs: acme's own keys
  │  Docker → agent sandboxes            │
  │  backups → object storage (acme/)    │
  └──────────────────────────────────────┘
```

- **One VM per client.** Sandboxes run through the host's Docker daemon; on a shared host an
  escape would reach every client. A VM per client contains it and keeps billing, backup and
  teardown one-to-one.
- **A GitHub App per client**, created by the client from a manifest (`sf setup`), not one
  public App: one App's key can mint tokens for every installation, so a leak from any cell
  would expose every client, and its webhooks would need a router. The client's org owns its
  App and can revoke it alone.
- **API keys, not logins.** The client's own keys by default (they pay the providers and their
  own data terms apply); or the operator's keys in a per-client provider workspace with a spend
  limit, billed from the ledger (§11). Subscription logins are for the operator's own factory
  only.
- **Webhooks first**, polling as the safety net (`event_source: both`); the router already
  drops an event that arrives twice (§8.5).
- **One image version for the fleet.** Upgrades go to the operator's own cell first, then the
  others one by one; each cell runs its migrations on start.
- **Offboarding:** export the client's data, the client removes the App, the VM is destroyed,
  backups are deleted after the agreed retention.

Multi-tenancy (many clients in one factory) is worth building only when running separate cells
costs more than that rebuild.
