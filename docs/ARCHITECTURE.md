# Software Factory: Architecture

Status: draft v0.4 · 2026-12-04

Changes in v0.4:
- New §8.5: event sources. Webhooks, polling or both, including exactly what the poller requests.
- New §8.6: hosting. The factory doesn't need a public IP.

Changes in v0.3:
- New §6.2: roles and decision ownership.
- Gates in the policy now refer to roles, not people.
- New solo mode, for a single human who fills every role, with a path to adding people later.

Changes in v0.2:
- The plan is now a file in the repo (`plan.md`) and is approved in its own PR, after the spec PR.
- PR review is now the only way a human approves anything.
- `/sf approve` is removed.
- New `planning.mode` option.

## 1. Purpose

The Software Factory (SF) is an autonomous system installed into a GitHub monorepo. It writes software there.

Most coding agents start from a ready-made task. SF also does the work that comes before tasks exist. It runs **two separate flows**:

| Flow | Input | Output |
|---|---|---|
| **Planning** | Feature (GitHub issue) | Approved spec and approved plan in the repo, plus task issues created from the plan |
| **Delivery** | Task (GitHub issue) | Merged PR, deployed by the repo's standard CD |

The two flows are connected by a feedback loop. If delivery finds that a spec is wrong, it raises a *spec change request*. Planning then amends the spec in a new spec PR and re-plans the affected tasks in a new plan PR.

### Goals

- Turn a feature description into a reviewed spec and a set of tasks that can be merged one at a time, with traceability from each task back to the spec.
- Use one approval mechanism everywhere: **a human approves by approving a PR.**
- Let a per-repo policy decide *who* must approve, through roles rather than named people, and have GitHub enforce it. Start with one human and add people later without a redesign.
- Use GitHub as the human interface: issues, PRs, reviews and comments. No other UI is needed.
- Treat model backends as replaceable: Claude, Codex and Agy sit behind one wrapper.
- Deploy only through standard CD, never with ad-hoc deploy scripts.

### Non-goals (v1)

- Its own UI or task tracker.
- Running a deploy itself. SF stops at merge and watches the CD that follows.
- Repos hosted anywhere other than GitHub.

## 2. Core concepts

| Concept | Lives in | Identifier |
|---|---|---|
| **Feature** | GitHub issue with label `sf:feature` | Issue number, e.g. `#123` |
| **Spec** | `specs/<feature#>-<slug>/spec.md` | Feature number + `version` |
| **Acceptance criterion (AC)** | A heading inside the spec | `AC-<n>`, anchor `#ac-<n>` |
| **Plan** | `specs/<feature#>-<slug>/plan.md` | Feature number + `revision` |
| **Planned task** | A section inside the plan | `T<n>`, anchor `#t<n>` |
| **Task** | GitHub issue with label `sf:task`, a sub-issue of its feature | Issue number, mapped to a `T<n>` key |
| **Run** | One agent invocation | Run ID in the SF database |

**Sources of truth:**
- The **repo** holds the approved specs and plans: *what* to build and *how* it is split. Both are frozen once merged.
- **GitHub issues** hold the live status of features and tasks.
- The **SF database** holds runs, the job queue, the mapping from task keys to issues, and caches. It can be rebuilt from GitHub (§8.4).

IDs never change and are never reused:
- AC and task IDs stay stable across versions and revisions.
- A removed AC or task is marked as removed and keeps its number.

## 3. GitHub data model

### 3.1 Labels

| Label | Meaning |
|---|---|
| `sf:feature` / `sf:task` | Artifact type |
| `sf:state/<state>` | Current state. Exactly one per issue (see §4) |
| `sf:risk/low`, `sf:risk/high` | Result of the risk policy |
| `sf:human` | Waiting on a human (a review, or an answer to a question) |
| `sf:paused` | SF won't act on this issue until the label is removed |

### 3.2 Linking

Everything is tied to the **feature issue number**. That number exists before any spec, plan or task.

```
Feature #123
 ├─ PR #130  branch sf/spec-123  → specs/123-bulk-export/spec.md   (front-matter: feature: 123)
 ├─ PR #136  branch sf/plan-123  → specs/123-bulk-export/plan.md   (front-matter: feature: 123)
 └─ sub-issues
     ├─ Task #137 (T1)  "Implements: spec.md@a1b2c3d#ac-1 · Plan: plan.md@d4e5f6a#t1"
     ├─ Task #138 (T2)  ...
     └─ ...
```

- **Path:** `specs/<feature#>-<slug>/`. SF finds the folder by its number prefix, so renaming the slug is harmless.
- **Spec and plan PRs** say `Refs #<feature#>` in the body, never `Closes`.
- **Branches:**
  - The first spec and plan use `sf/spec-<n>` and `sf/plan-<n>`.
  - Amendments add a suffix: `sf/spec-<n>-v2`, `sf/plan-<n>-r2`.
- **Task bodies** link to the spec and the plan at their **approved commits**. Amending either one never quietly changes what an existing task means.
- **Features to tasks** use GitHub's native sub-issues. Dependencies use GitHub's native issue dependencies where the API offers them, and are always mirrored in the task body (`Depends on: #137`) and in the SF database.

### 3.3 Status block

SF keeps one block in each feature issue body. It rewrites only the text between the markers:

```markdown
<!-- sf:status -->
**State:** in delivery
**Spec:** [spec.md](…/blob/main/specs/123-bulk-export/spec.md) · v1 approved @ [a1b2c3d](…) · PR #130
**Plan:** [plan.md](…/blob/main/specs/123-bulk-export/plan.md) · rev 1 approved @ [d4e5f6a](…) · PR #136
**Tasks:** 2/5 done · in progress: #139 · blocked: #140, #141
**Cost so far:** $4.10 of $40 budget
<!-- /sf:status -->
```

Task issues have a similar block showing state, PR, spec and plan links, and attempts.

### 3.4 Human interaction

**Approvals happen only through PR reviews** (§6). Comments never approve anything.

Comments are used for two things:
- **Answering SF's questions.** When a feature is in `needs_info`, ordinary comments are read as answers.
- **Control commands.** Only users with write access can run them.

| Command | Effect |
|---|---|
| `/sf start` | Start planning a feature (also triggered by adding the `sf:feature` label) |
| `/sf replan [reason]` | Open a new plan PR without changing the spec |
| `/sf spec-change <reason>` | Raise a spec change request, which opens a new spec PR |
| `/sf retry` | Retry the last failed step |
| `/sf pause` / `/sf resume` / `/sf cancel` | Pause, resume or cancel the feature or task |

## 4. State machines

### 4.1 Feature (planning flow, `planning.mode: separate`)

```mermaid
stateDiagram-v2
    [*] --> triage
    triage --> needs_info: unclear
    needs_info --> triage: human answered
    triage --> spec_drafting
    spec_drafting --> spec_review
    spec_review --> spec_drafting: critics found issues (≤ N rounds)
    spec_review --> spec_approval: spec PR ready, reviewers requested
    spec_approval --> spec_drafting: changes requested
    spec_approval --> decomposing: spec PR merged
    decomposing --> plan_review
    plan_review --> decomposing: validation or critics failed (≤ N rounds)
    plan_review --> plan_approval: plan PR ready, reviewers requested
    plan_approval --> decomposing: changes requested
    plan_approval --> in_delivery: plan PR merged, task issues created
    in_delivery --> spec_drafting: spec change request
    in_delivery --> decomposing: /sf replan
    in_delivery --> verifying: all tasks deployed
    verifying --> decomposing: ACs failing, follow-up tasks needed
    verifying --> done
    done --> [*]
```

Every state can also move to `blocked_human` (retries used up, budget exceeded, or an error) or to `cancelled`. Closing a spec or plan PR without merging it also moves the feature to `cancelled`.

**What each state does:**

- **triage:** The agent checks whether the feature is clear enough to spec. If not, it posts numbered questions and moves to `needs_info`.
- **spec_drafting:**
  - The agent builds an impact map (§7) and writes `spec.md` using the template (§5.1).
  - SF opens or updates the draft spec PR.
  - After changes are requested, the writer starts from the branch as it is now, including any edits humans pushed, plus all the review comments.
- **spec_review:** Deterministic checks and critic agents (§5.2). Findings go back to the writer, up to `max_review_rounds` times.
- **spec_approval:** SF marks the PR ready, requests reviewers as the policy says (§6.4), and turns on auto-merge. The merge happens when GitHub's rules and the `sf/approvals` check pass.
- **decomposing:** The decomposer works from the **merged** spec and writes `plan.md` (§5.3) on the plan branch.
- **plan_review:** Deterministic validation (the `sf/validate` check) and a plan critic agent.
- **plan_approval:** Same as spec approval, with plan reviewers. On merge, SF creates or updates the task issues (§5.4).
- **in_delivery:** Tasks run the delivery flow. The status block is updated on every task change.
- **verifying:** See §5.6.

### 4.2 Combined mode (`planning.mode: combined`)

For small, low-risk features, the spec and the plan go in **one PR** on branch `sf/spec-<n>`. The order changes to:

```
spec_drafting → spec_review → decomposing → plan_review → spec_approval (one PR) → in_delivery
```

The plan is regenerated automatically whenever the spec changes during review. The policy decides which mode applies (§6.4).

### 4.3 Task (delivery flow)

```mermaid
stateDiagram-v2
    [*] --> blocked: has open dependencies
    [*] --> ready
    blocked --> ready: dependencies done
    ready --> in_progress: scheduler picks it (path locks free)
    in_progress --> in_review: PR opened
    in_progress --> spec_change_requested: agent reports spec problem
    in_review --> in_progress: review or CI requested changes (≤ N attempts)
    in_review --> merged: approvals and checks green, auto-merged
    merged --> deployed: CD deployment succeeded
    deployed --> [*]
    spec_change_requested --> ready: new spec and plan merged, task kept or modified
```

A task cancelled by re-planning is closed as "not planned".

**What each state does:**

- **in_progress:**
  1. SF creates branch `sf/task-<n>` from the latest `main`.
  2. The coder agent implements the task and its tests in a sandbox (§9.3).
  3. SF runs the affected tests (§7).
  4. SF commits, pushes and opens a PR that says `Closes #<task>` and `Refs #<feature>`.
- **in_review:**
  - The reviewer agent, on a different backend, reviews each head commit. CI runs.
    - SF posts its findings as a `COMMENT` review: the App authored the PR, so it can't approve or request changes. Findings go on the lines the diff shows; the rest go in the review body.
    - The `sf/review` check carries the verdict. Changes are requested exactly when a finding is `blocking`.
  - Humans review if the policy requires it (§6.4).
  - Failed CI, blocking findings and human "changes requested" reviews send the task back to `in_progress`, all in one round.
    - CI feedback is the failed checks' annotations and the end of their job logs.
    - Once the fix is pushed, SF answers each addressed review comment.
  - After `limits.max_review_rounds` rounds SF stops sending the task back and labels it `sf:human`.
    - A human can fix the branch, approve the PR (which stands in for the reviewer agent), or comment `/sf retry` for more rounds.
- **merged:**
  - SF watches the GitHub Deployments API (GitHub Actions reports there when a job names an `environment`).
  - A task's `deploy_targets` are the environments of the packages its change affects (`[tool.sf] deploy_targets` in each package's manifest), read at the merge commit.
  - A task is `deployed` when every target has a successful deployment of a commit that contains the task's merge commit. A later deploy carries earlier merges too.
  - A failed deployment is reported on the task issue once; the task stays `merged` until a later deployment succeeds.
  - If no CD applies to the task, `merged` counts as final.
- **spec_change_requested:**
  - Raised by the coder agent through structured output (`{"status": "spec_problem", "reason": …}`), or by a human with a command.
  - The feature goes back to `spec_drafting`.
  - Tasks the change affects are paused until the new plan is merged.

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
## Behavior
## Acceptance criteria
### AC-1: Export up to 10k rows as CSV
Given … When … Then …
### AC-2: …
## Contracts            <!-- API, events, DB schema; exact shapes -->
## Affected packages    <!-- generated from the impact map -->
## Risks and rollout    <!-- flags, migrations, backward compatibility -->
## Open questions       <!-- must be empty before approval -->
```

**Rules:**
- AC IDs are stable. Removed ACs are struck through, never renumbered.
- `version` goes up with each merged spec PR.

### 5.2 Spec review

**Deterministic checks.** They run as part of the `sf/validate` check on the spec PR, so they hold even after a human edits the file:
- Front-matter is valid.
- At least one AC exists.
- Every AC has Given/When/Then.
- No open questions remain.
- The packages listed exist in the repo graph.
- AC IDs weren't renumbered.

**LLM critics:** completeness, consistency with `docs/adr/*` and existing specs, security and privacy, testability of each AC, and scope creep.

Each critic returns structured findings: `{severity, section, finding, suggestion}`. Blocking findings send the spec back to drafting.

### 5.3 Plan: `plan.md`

The decomposer is a read-only agent. It receives the merged spec (at its SHA), the impact map and the repo graph, and returns a `TaskPlan`:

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

**Humans may edit `plan.md` in the PR.** The task sections are the source. SF parses them back into a `TaskPlan`, rebuilds the generated summary, and re-runs validation on every push.

**Validation in code, as the `sf/validate` check on the plan PR:**

| Check | Rule |
|---|---|
| Parse | Every task section parses into a valid `PlannedTask` |
| Spec pin | `spec_sha` is the merged spec. `spec_version` matches |
| Coverage | Every AC in the spec is implemented by at least one task |
| Traceability | Every task implements at least one AC, or is `kind` `pipeline`/`docs` with a reason |
| Graph | No cycles. Every `depends_on` key exists |
| Size | No `L` tasks unless the policy allows them. At most `max_tasks_per_feature` tasks |
| Ordering | `contract` and `migration` tasks come before the code that uses them |
| Main stays green | User-visible behavior goes behind a feature flag if it spans more than one task |
| CD | Any deployable package without a pipeline gets a `pipeline` task that blocks its deploy (see §10) |
| Stable keys | No key is reused or renumbered from the previous revision |

**Plan critic agent:** feasibility, task boundaries (each task can be merged alone and leaves `main` green), missing work such as migrations, docs or flags, and how realistic the sizes are.

### 5.4 From the merged plan to issues

When a plan PR merges, SF applies it to GitHub:

| Plan change | Issue action |
|---|---|
| New key | Create a task issue, add it as a sub-issue, set dependencies, start it in `blocked` or `ready` |
| Changed key | Edit the issue body and links. If the task is in progress, it goes back to `ready` with a note |
| Removed key | Close the issue as "not planned", with a comment pointing to the plan PR |
| Unchanged key | Move the links to the new spec and plan commits |

The mapping from key to issue (`T2 → #138`) is stored in the SF database and in each task body (`Plan key: T2`). SF never commits issue numbers back into `plan.md`: the merged plan stays exactly as it was approved.

### 5.5 Amendments

There are two triggers, and each goes through the normal PR gates:

| Trigger | PRs |
|---|---|
| **Spec change** (delivery finds the spec is wrong, or `/sf spec-change`) | New spec PR (`version` +1), then a new plan PR |
| **Plan-only change** (`/sf replan`, verification found gaps, or a task proved too big) | New plan PR only. The spec isn't re-reviewed |

For a new plan revision, the decomposer receives:
- the current plan, with the live state of each task
- the spec diff, if there is one
- the reason for re-planning

It returns a new `TaskPlan`. SF labels each task `keep | modify | cancel | add` and puts that table in the PR description, so reviewers see the change to the plan as a diff.

**Constraints by task state:**

| Task state | Allowed operations |
|---|---|
| `done` / `deployed` | `keep`, or `add` a follow-up task. History is never rewritten |
| `in_progress` / `in_review` | Paused while the amendment is open, then `keep`, `modify` or `cancel` |
| Not started | Any operation |

### 5.6 Feature verification

When all tasks are deployed, the verifier agent checks each AC:

1. It finds tests that cover the AC. Tests tag ACs with a marker comment: `# covers: 123/AC-2`.
2. It confirms those tests ran green in CI on the merged commits.
3. Optionally, it runs post-deploy smoke checks that the spec defines.

The result is posted as an AC table on the feature issue. If any AC isn't covered or is failing, SF opens a **plan PR** that adds follow-up tasks. When every AC passes, the feature is closed.

## 6. Approvals and risk policy

### 6.1 One mechanism: PR review

| Gate | PR | Who reviews | What merges it |
|---|---|---|---|
| **Spec** | Spec PR | Spec reviewers (§6.4) | Auto-merge, once required reviews and checks pass |
| **Plan** | Plan PR | Plan reviewers (§6.4) | Auto-merge, once required reviews and checks pass |
| **Code** | Task PR | Reviewer agent, plus humans only if the policy matches | Auto-merge, once required reviews and checks pass |
| **Deploy** | — | Environment reviewers | GitHub Environments in the repo's CD. SF only watches |

SF never presses merge itself. It turns on auto-merge, and **GitHub** decides when the rules are met. A bug in SF can't skip a gate.

One exception keeps PRs from getting stuck: GitHub only lets auto-merge be turned on *before* a PR is mergeable. If it was turned off (closing and reopening a PR does that) and the PR is already approved, SF merges it through the merge API instead, pinned to the head commit, and only when `sf/approvals` passes. The API enforces the same ruleset, so this still can't skip a gate. SF never turns auto-merge back on if a person turned it off.

### 6.2 Roles and decision ownership

**Principle:**
- **Humans** decide whether something is worth building, and accept the risk.
- **SF** decides whether something is valid and complete.
- **GitHub** enforces the gates.

The policy and the gates refer only to **roles**, never to people. Today every role points to one person. Adding people later means pointing roles at them, with no other changes.

#### Roles

| Role | Owns | Resolved from |
|---|---|---|
| `feature_owner` | Starting, prioritizing and cancelling a feature. Behavior and scope at the spec gate. Unblocking `blocked_human` | Issue assignee, falling back to the issue author (or, if a bot opened the issue, whoever started the feature) |
| `product_approvers` | Optional product sign-off on specs. If the list is empty, the role is not used | A list of users or teams |
| `tech_owners` | Contracts and risks at the spec gate. The plan gate. Risky code PRs | CODEOWNERS of the affected packages |
| `factory_admins` | `.factory/` (policy, config, prompts), budgets, overriding factory decisions | A list of users or teams. Also the CODEOWNERS of `/.factory/` |
| `release_approvers` | Production deploys | Required reviewers of the `production` environment. Listed in the policy for documentation; GitHub enforces it |

#### Who decides at each gate

| Gate | Decision | Decides | Advises | Enforces |
|---|---|---|---|---|
| Start | Is this feature worth building now? | `feature_owner` | — | SF (write access required) |
| Triage | Is the feature clear enough to spec? | SF (triage agent) | `feature_owner` answers questions | SF |
| 1. Spec | Right behavior and scope? Acceptable contracts and risks? | `feature_owner` + `product_approvers` + `tech_owners` | Spec critics | `sf/approvals`, CODEOWNERS |
| 2. Plan | A sensible split and order of the work? | `tech_owners` | Plan critic, `sf/validate` | `sf/approvals` |
| 3. Code | Correct and safe to merge? | CI + reviewer agent. `tech_owners` only on risky paths | Reviewer agent | Ruleset, `sf/approvals` |
| 4. Deploy | Ship to production now? | `release_approvers` | CD checks | GitHub Environments |
| Verify | Is the feature done? | SF (AC coverage). `feature_owner` can reopen it | Verifier agent | SF |

#### Decisions only humans make

| Decision | Who |
|---|---|
| Start, prioritize or cancel a feature | `feature_owner` |
| Raise risk (`sf:risk/high`) | Anyone with write access. SF can raise risk, but **only a human can lower it** |
| Accept a spec change raised during delivery | The spec gate's approvers |
| Unblock `blocked_human` (retry, raise the budget, or cancel) | `feature_owner` |
| Overrule a critic agent | The gate's approver. A human approval wins over a non-blocking finding, but **never over a failed `sf/validate`** |
| Change the policy or anything in `.factory/` | `factory_admins` |

#### Decisions SF makes on its own

- Whether a feature is clear enough, and which questions to ask.
- First-pass risk classification. SF can only raise risk.
- Critic loops and retries, within the policy limits.
- Task split, ordering and scheduling, inside the approved plan.
- Which reviewers to request. SF only applies the policy's role mapping; it never chooses people itself.

#### Solo mode

To begin with, one person fills every role. `solo_mode: true` lets a single approval count for every role that person holds.

This works with GitHub's rules:
- SF's GitHub App is the author of every PR it opens, so the human isn't the PR author. Their approval counts toward required reviews and Code Owner review.
- `forbid_self_approval` stays `false`, because the same person creates features and approves their specs.
- On the `production` environment, "prevent self-review" stays off, so the person can approve deploys they triggered.

To make up for having one human, solo mode tightens a few rules:
- **Cross-model critics are mandatory.** Spec and plan critics must run on a different backend from the writer.
- **Fewer interruptions:**
  - combined mode for small, low-risk features
  - human code review only on risky paths
  - one daily digest comment listing everything waiting
- **Escalation** goes to the digest, because there is no one else to escalate to.

#### Adding people

| Step | Action |
|---|---|
| 1 | Give them **write** access, either directly or through an organization team. GitHub only counts approvals from users with write access |
| 2 | Point a role at them in `policy.yaml`, or give them paths in CODEOWNERS (`/services/export/ @org/team-export`) |
| 3 | Set `solo_mode: false` once the gates have separate people for separate roles |
| 4 | The `policy.yaml` change merges through a PR that `factory_admins` approve |

When roles point to **teams**, adding a person later is just team membership, with no file change.

SF validates the role mapping at install time and on every policy PR (as part of `sf/validate`). It rejects a mapping where:
- a role member doesn't have write access, because that gate could never pass, or
- with `solo_mode: false`, a gate needs two roles that only the same single person can fill.

### 6.3 Enforcing the policy: the `sf/approvals` check

GitHub rules alone can't express "the owners of the packages this spec touches must approve". `specs/` is one path, while the affected packages change from feature to feature.

SF closes that gap with a **required status check, `sf/approvals`**, set on every PR it opens:

- It is recomputed on every `pull_request_review`, every push and every change to issue assignees.
- It resolves the gate's roles to people (§6.2). An approval from any member of a role's team counts for that role.
- It passes only when every required role has an approval **on the latest commit**.
- Its summary lists what is still needed: "Waiting for: feature_owner ✅ @you · tech_owners services/export ✅ · tech_owners apps/web ⏳ @org/team-web".

Approval is still an ordinary GitHub review. The check only makes sure it's the *right* review.

### 6.4 Policy (`.factory/policy.yaml`)

```yaml
planning:
  mode: separate                  # separate | combined
  combined_if:                    # combined mode applies when all of these match
    - risk: low
    - task_count_lte: 3

roles:                            # §6.2. Today everything resolves to one person
  feature_owner:     issue_assignee_or_author
  product_approvers: []                       # empty = not used. Later: ["@org/product"]
  tech_owners:       codeowners_of_affected_packages
  factory_admins:    ["@you"]                 # later: ["@org/platform"]
  release_approvers: ["@you"]                 # enforced by the production environment

solo_mode: true                   # one approval counts for every role the approver holds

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

reminders:
  remind_after: 24h
  escalate_after: 72h             # to feature_owner, then factory_admins; in solo mode, the digest
```

**Fixed rules that config can't loosen:**
- Spec and plan PRs always need **at least one human approval**.
- Every role member must have write access (§6.2).
- Changes to `.github/workflows/**` and `.factory/**` always need human review.
- No gate ever approves itself after a timeout.

### 6.5 Review lifecycle

- **Requesting reviews:** SF marks the PR ready, requests the reviewers the policy names, and comments on the feature issue with a link.
- **Changes requested:** the writer or decomposer agent receives every review comment. It revises the file and replies in each thread saying what changed, then SF requests review again.
- **Human edits** pushed to the PR branch are kept. Agents always start from the branch as it is now.
- **New commits** dismiss earlier approvals (stale approval dismissal), so an approval always covers exactly what gets merged.
- **Rejecting the feature:** closing the PR without merging it cancels the feature. Reopening the PR resumes it.
- **Audit:** the PR's review history is the record of who approved what. SF also stores the approved SHA, the reviewers and the time.

### 6.6 Required repo setup

SF checks these at install time and **refuses to run** if a gate can't be enforced:

- **A ruleset on `main`:**
  - require pull requests with at least 1 approval
  - require review from Code Owners
  - dismiss stale approvals
  - require the status checks `sf/validate` and `sf/approvals`, plus the repo's CI
- **Auto-merge allowed** in the repo settings.
- **A `CODEOWNERS` file** that covers the packages, `specs/` and `/.factory/` (`factory_admins`). In solo mode, `* @you` is enough.
- **Every role member has write access** (§6.2).
- **Recommended: host the repo in a GitHub organization**, even a free one. Teams (`@org/...`) only exist in organizations. With teams, adding people later needs no file changes. Moving a personal repo into an organization later is possible, but harder.
- **A `production` environment with required reviewers**, if the repo deploys. Required reviewers on Environments in private repos may need a higher GitHub plan, so check this during setup.

## 7. Monorepo awareness

A `RepoGraph` interface gives the pipelines a view of the repo's structure:

```python
class RepoGraph(Protocol):
    def packages(self) -> list[Package]: ...                    # name, path, owners, deployable
    def dependents(self, pkg: str) -> set[str]: ...             # reverse dependencies
    def owners(self, path: str) -> list[str]: ...               # from CODEOWNERS
    def affected(self, changed: list[str]) -> set[str]: ...     # packages touched by these paths
    def test_command(self, pkgs: set[str]) -> list[str]: ...    # how to test only these
```

Packages are identified by their repo-relative path (`apps/web`), the same id specs and plans use. Owners come from CODEOWNERS with GitHub's rules (last match wins). A package depends on another when one of its requirements names the other's distribution. `affected` returns the touched packages plus everything that depends on them; root build files (`pyproject.toml`, `uv.lock`) affect every package. A package counts as deployable if it lives under `services/` or `apps/`, unless its manifest sets `[tool.sf] deployable`. Its manifest's `[tool.sf] deploy_targets` lists the GitHub environments its CD deploys it to, e.g. `["staging", "production"]`; `deploy_targets(changed)` returns the targets of every affected package.

Each provider detects its workspace format: uv/Poetry workspaces, pnpm/npm workspaces, Nx, Turborepo, Bazel and Go modules. If none is found, the fallback treats each top-level directory as a package and uses CODEOWNERS for owners.

**Uses:**
- Impact maps for specs
- Package and ownership data for decomposition
- Choosing reviewers (§6.4)
- Path locks (§8.3)
- Running only the affected tests before opening a PR

## 8. System components

```
                 ┌───────────────────── GitHub ─────────────────────┐
                 │ issues · PRs · reviews · checks · deployments    │
                 └──────▲──────────────────────────────┬────────────┘
           REST/GraphQL + check runs       webhooks and/or polling (§8.5)
                        │                              ▼
┌───────────────────────┴──────────────────────────────────────────────┐
│ sf-server (Python)                                                   │
│  ├─ event sources: webhook API (FastAPI) | poller ─► event log       │
│  │                                          ─► orchestrator          │
│  ├─ orchestrator: feature/task state machines, policy, scheduler     │
│  ├─ checks: sf/validate, sf/approvals                                │
│  ├─ reconciler: periodic GitHub ↔ DB sync                            │
│  └─ job queue (Postgres) ─► workers                                  │
│                                │                                     │
│  workers: pipelines (planning, delivery) ─► AgentBackend ─► sandbox  │
└────────────────────────────────┬─────────────────────────────────────┘
                                 ▼
                    Postgres: events, jobs, runs, key↔issue map, locks, cost
```

### 8.1 GitHub App

**Permissions:**

| Scope | Access |
|---|---|
| Issues, pull requests, contents | Read and write |
| Checks | Read and write (for `sf/validate` and `sf/approvals`) |
| Actions, deployments | Read |
| Metadata | Read |
| Workflows | Write, **only if** the repo opts in to SF writing CD (§10) |

**Webhook events:** `issues`, `issue_comment`, `pull_request`, `pull_request_review`, `pull_request_review_comment`, `check_suite`, `check_run`, `workflow_run`, `deployment_status`, `push`.

The app is **not** on any ruleset bypass list. It merges only through auto-merge.

### 8.2 Orchestrator

- **Event-driven.** Every event goes into the event log and is then mapped to a state transition. Events come from webhooks or from the poller (§8.5), and they have the same format either way. Duplicates are dropped: webhooks are matched by delivery ID, polled events by object ID and update time.
- **Idempotent transitions.** Each transition has a key `(issue, from_state, to_state, spec_version, plan_revision, attempt)`. Re-running a job never creates duplicate PRs, issues or comments. SF finds its existing artifacts through hidden markers (`<!-- sf:artifact … -->`) before creating new ones.
- **Job queue** in Postgres using `SELECT … FOR UPDATE SKIP LOCKED`, with retries and backoff. Temporal is the upgrade path if workflows get more complex.
- **Waiting for humans** costs nothing. The state is parked, and a later event (review, comment or label) resumes it. Reminder timers follow §6.4.

### 8.3 Scheduler

- A task becomes `ready` when its dependencies are `merged` (or `deployed`, if the policy says so).
- **Path locks:** a task takes locks on its `touches` globs. Ready tasks whose locks overlap are run one after another to avoid merge conflicts.
- **Limits:** per-repo concurrency (default 3 tasks running at once) and per-feature budget.
- **Order:** features first in, first out. Inside a feature, tasks on the critical path go first.

### 8.4 Reconciler

A slow full sync, every 10–15 minutes and on startup. It compares GitHub (labels, PRs, reviews, sub-issues, merged specs and plans) with the database and fixes any differences, using GitHub and the repo as the truth.

It catches:
- missed webhooks
- changes made while the factory was offline
- manual edits by people

The key-to-issue map can be rebuilt from the `Plan key:` lines in task bodies.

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

**What the poller requests.** It works in two steps.

**Step 1, change detection, every cycle.** Each probe asks for the first page sorted by "most recently updated" and sends the last ETag in `If-None-Match`. If nothing changed, GitHub answers `304`, which **doesn't count against the rate limit**.

| Probe | Endpoint | Detects |
|---|---|---|
| Issues and PRs | `GET /repos/{o}/{r}/issues?state=all&sort=updated&direction=desc` | New features, label or assignee changes, closed or reopened issues and PRs (the API treats PRs as issues) |
| Conversation comments | `GET /repos/{o}/{r}/issues/comments?sort=updated&direction=desc` | Answers to triage questions, `/sf` commands |
| Inline review comments | `GET /repos/{o}/{r}/pulls/comments?sort=updated&direction=desc` | Line-by-line feedback on spec, plan and code PRs |
| Main branch | `GET /repos/{o}/{r}/branches/main` | Merges, including merged specs and plans |
| CI runs | `GET /repos/{o}/{r}/actions/runs`, filtered by SF branch or head SHA | CI finished on an SF branch |
| Deployments | `GET /repos/{o}/{r}/deployments` | New deploys of merged tasks |

If a probe returns changes, SF reads further pages until it reaches the last update time it already processed.

ETags are tied to the token that made the request. The poller keeps its installation token for about 55 minutes, so a restart or a token refresh costs one counted cycle.

**First cycle.** The poller records a baseline (ETags, watermarks, snapshots of open issues and PRs, the main SHA, seen review IDs) and emits nothing. History isn't replayed: the orchestrator is level-triggered and the reconciler reads current state.

**Step 2, details for what changed or is still active:**

| What | Endpoint | When |
|---|---|---|
| Reviews | `GET /pulls/{n}/reviews` | Open SF PRs only. There's no repo-wide reviews endpoint |
| Check status | `GET /commits/{sha}/check-runs` | Head commit of open SF PRs waiting on CI |
| Deployment status | `GET /deployments/{id}/statuses` | Deployments of tasks in `merged` |
| Who changed a label | `GET /issues/{n}/events` | When `sf:feature` appears, to check that the person had write access |

Step 2 can be **one GraphQL query** per cycle for all open SF PRs: reviews, check status, labels and head SHA.

**Turning responses into events.** The poller compares each response with the snapshot it stored last time in Postgres. The differences become webhook-style events (`label_added`, `comment_created`, `review_submitted`, `check_completed`, `pr_merged`, `deployment_succeeded`, …) and go into the same event log.

**Cost:**
- When nothing changes, a cycle costs nothing: about 6 probes, all returning `304`.
- With 5 active PRs, a cycle makes about 10–15 counted calls. At most that's roughly 900 calls an hour.
- The GitHub App limit is at least 5,000 calls an hour per installation.

**Why not the repo events feed.** SF doesn't use `GET /repos/{o}/{r}/events`. GitHub documents it as not real-time: delays range from 30 seconds to 6 hours, and it only keeps the last 300 events.

### 8.6 Hosting

**Requirements:**
- Docker, because every agent run happens in a container (§9.3). That rules out serverless platforms.
- Postgres.
- About 4 vCPU and 8 GB RAM for 3 agent runs in parallel.
- A public IP is **not** required.

| Setup | Public IP | Event source | Notes |
|---|---|---|---|
| Your machine | No | `poll`, or `webhook` through smee.io | Phases 0–1. smee.io is for development only: it drops events while you're offline. The factory pauses when the machine sleeps, and the reconciler catches up afterwards |
| Always-on machine + Cloudflare Tunnel (or ngrok, Tailscale Funnel) | No | `both` | A stable HTTPS hostname, using only outgoing connections. Cloudflare Tunnel needs a domain on Cloudflare |
| Small VPS (Hetzner, DigitalOcean, Fly.io) | Yes, comes with it | `both` | About €5–20 a month. Running 24/7 from dogfooding in Phase 2 |

**In every setup:**
- The webhook endpoint verifies the `X-Hub-Signature-256` signature and rejects requests that fail.
- Webhook deliveries missed while offline can be redelivered from the GitHub App settings or through the API.

## 9. Agent layer

### 9.1 Unified wrapper

Every model backend is an **agent run**. Backends can edit files and run tools; they aren't plain chat-completion calls.

```python
class ToolPolicy(StrEnum):
    READ_ONLY = "read_only"            # triage, critics, decomposer, reviewer, verifier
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
- **SF owns git and GitHub.** Agents never get a GitHub token. They edit only the working copy; SF commits, pushes, comments and posts checks.
- **Structured output:** the schema goes into the prompt (or the backend's native schema option), and the result is validated with Pydantic. On failure SF retries once with the validation errors, then fails the run.
- **Prompts** are shared Jinja templates in `prompts/<role>.md.j2`. Repos can add to them with `.factory/prompts/<role>.md`.
- **Routing** is set per role in config. Fallback order is used when a backend is down or over quota.

```yaml
# .factory/config.yaml
agents:
  triage:        claude
  spec_writer:   claude
  spec_critic:   [codex, agy]
  decomposer:    claude
  plan_critic:   codex
  coder:         claude
  code_reviewer: codex
  verifier:      claude
fallback: [claude, codex, agy]
```

### 9.2 Roles

| Role | Tools | Output |
|---|---|---|
| triage | read only | `TriageResult{clear, questions[]}` |
| spec_writer | read only | `SpecDraft{markdown, summary}`. SF validates it and writes `specs/<n>-*/spec.md` |
| spec_critic | read only | `Findings[]` |
| decomposer | read only | `TaskPlan`. SF renders `plan.md` from it |
| plan_critic | read only | `Findings[]` |
| coder | edit and shell | `CoderResult{status: done \| spec_problem \| blocked, notes}` |
| code_reviewer | read only | `ReviewComments[]` |
| verifier | read only | `ACReport[]` |

SF checks after each run that the agent changed only the paths its role allows.

### 9.3 Sandbox

- One ephemeral container per run, with a clean `git worktree` at the right commit.
- **No secrets** inside: no GitHub token, no CD secrets. The only credential is the model API key for that backend, ideally through a proxy.
- Network egress limited to package registries and the model API.
- CPU, memory and time limits. The container is destroyed after the run. The transcript and diff are saved.

## 10. CD

**Scope:**
- SF never deploys directly. Delivery ends at merge.
- The repo's standard CD deploys (e.g. GitHub Actions with Environments).
- SF reads `deployment_status` and `workflow_run` events to move tasks to `deployed`.

**Writing CD:** if an affected deployable package has no pipeline, the plan includes a `pipeline` task. The coder writes `.github/workflows/…` following the conventions in `.factory/cd.md`.

**Guardrails:**
- Workflow changes always need a human review (a fixed rule in §6.4).
- The `workflows` permission is granted only if the repo opts in.
- Production uses GitHub Environments with required reviewers. SF can't approve its own deployments.

## 11. Observability and cost

- **Runs table:** role, backend, feature, task, tokens, cost, duration, result and a link to the transcript.
- **Budgets:** per run, per feature and per repo per day. Going over a budget sends the issue to `blocked_human`.

**Product metrics** (these show whether planning is working):

| Metric | What it shows |
|---|---|
| Critic rounds per spec and per plan | How often the first draft needs rework |
| Human change requests per spec PR and per plan PR | How often reviewers disagree, and with which stage |
| Spec amendments per feature, plan-only amendments per feature | How often planning was wrong, and at which level |
| Tasks modified or cancelled by re-planning | How much an amendment disrupts the plan |
| Review wait time per gate | Where human time goes |
| Task attempts until merge | How often coding needs another try |
| Verifier failures | ACs not met when the feature looked finished |
| Lead time, feature → verified | End-to-end speed |

**Audit:** every state transition is logged with who or what caused it: an event, a human review or an agent run.

## 12. Repo layout

**Factory service:**

```
sf/
├─ pyproject.toml                # uv
├─ src/sf/
│  ├─ server/                    # FastAPI webhooks, admin endpoints
│  ├─ events/                    # webhook intake, poller, snapshots, event normalization
│  ├─ orchestrator/              # state machines, transitions, scheduler, reconciler
│  ├─ checks/                    # sf/validate, sf/approvals
│  ├─ pipelines/
│  │  ├─ planning/               # triage, spec, decompose, plan render/parse, apply-to-issues, verify
│  │  └─ delivery/               # implement, review, merge, deploy tracking
│  ├─ agents/
│  │  ├─ base.py                 # AgentRequest, AgentResult, AgentBackend
│  │  ├─ claude.py  codex.py  agy.py
│  │  └─ sandbox.py
│  ├─ github/                    # app auth, issues, sub-issues, PRs, reviews, status blocks
│  ├─ repo/                      # RepoGraph and providers, CODEOWNERS
│  ├─ policy/                    # policy.yaml loading and evaluation
│  ├─ models/                    # Pydantic schemas (TaskPlan, Findings, …)
│  └─ db/                        # SQLAlchemy models, migrations
├─ prompts/                      # <role>.md.j2
├─ tests/
└─ docs/ARCHITECTURE.md
```

**Installed in each target monorepo:**

```
.factory/
├─ config.yaml        # agent routing, limits
├─ policy.yaml        # planning mode, reviewers, risk, limits
├─ cd.md              # CD conventions for pipeline tasks
└─ prompts/           # optional prompt additions per role
specs/
└─ <feature#>-<slug>/
   ├─ spec.md
   └─ plan.md
.github/ISSUE_TEMPLATE/feature.yml
```

## 13. Delivery plan

| Phase | Scope | Done when |
|---|---|---|
| **0. Foundation** | GitHub App, event sources (poller first, then webhooks), event log, job queue, `AgentBackend` with Claude adapter, sandbox, install-time repo checks | A GitHub event, polled or delivered by webhook, triggers an agent run in a sandbox, and the result is posted as a comment |
| **1. Planning** | Triage, spec PR, plan PR, `sf/validate`, `sf/approvals`, policy, plan → issues, status block. Humans implement the tasks | A real feature goes through two approved PRs and becomes a valid task graph with no manual editing |
| **2. Delivery** | Scheduler, path locks, coder, task PR, reviewer, CI loop, auto-merge, deployment tracking. Codex and Agy adapters | An `S` task goes from issue to merged PR on its own |
| **3. Closed loop** | Spec and plan amendments, re-planning diffs, feature verification, `pipeline` tasks, combined mode, metrics | A spec amended during delivery re-plans only the affected tasks |

## 14. Open questions

1. **Agy permissions:** check how `--mode` values map to `ToolPolicy`. Headless mode and structured output are confirmed (`agy -p --output-format json --json-schema`).
2. **Issue dependencies:** use GitHub's native API, or only the body text and database?
3. **Hosting:** one SF instance per organization (multi-repo), or one per repo?
4. **Where to keep the AC coverage marker:** a test comment convention (`# covers: 123/AC-2`), or a mapping file in the spec folder?
5. **Product approvers:** once other people join, who should own product sign-off on specs?
