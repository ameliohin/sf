"""Planning flow: feature intake and GitHub mirroring (ARCHITECTURE.md §3, §4.1).

Level-triggered: `advance` looks at the feature's current state and does whatever
that state needs, so a retried or repeated job carries on where the last one
stopped instead of starting over. Jobs it enqueues use keys derived from the
state's entry time, so repeating `advance` never enqueues twice.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from datetime import UTC
from typing import Any, NamedTuple

from sf.checks.approvals import ApprovalsCheck
from sf.github.errors import GitHubError
from sf.github.issues import Issues
from sf.github.repo import Repo
from sf.jobs.queue import Job, JobQueue
from sf.models.spec import parse_spec
from sf.orchestrator.feature import (
    TERMINAL,
    Feature,
    FeatureState,
    FeatureStore,
    InvalidTransition,
)
from sf.orchestrator.tasks import PlanApplier, PlanLinks, TaskStore, summarize
from sf.pipelines.planning.decomposer import Decomposer, PlanDraft, PlanDraftStore
from sf.pipelines.planning.plan_md import GENERATED_END, GENERATED_START, parse_plan
from sf.pipelines.planning.spec_writer import (
    ReviewNote,
    Revision,
    SpecDraft,
    SpecDraftStore,
    SpecWriter,
)
from sf.policy import POLICY_PATH, load_policy
from sf.policy.approvals import latest_reviews

log = logging.getLogger(__name__)

S = FeatureState
WAITING_ON_HUMAN = frozenset({S.NEEDS_INFO, S.SPEC_APPROVAL, S.PLAN_APPROVAL, S.BLOCKED_HUMAN})
_DENIED_MARKER = "<!-- sf:artifact start-denied -->"
SPEC_DRAFT_ATTEMPTS = 3  # job attempts; each runs up to SpecWriter.max_attempts agent runs


ALREADY_MERGEABLE = "is in clean status"  # GitHub's error enabling auto-merge too late


class Doc(NamedTuple):
    """A planning document and the states its PR goes through."""

    kind: str  # "spec" | "plan"
    drafting: FeatureState
    review: FeatureState
    approval: FeatureState

    @property
    def pr_key(self) -> str:
        return f"{self.kind}_pr"

    @property
    def draft_key(self) -> str:
        return f"{self.kind}_draft"


SPEC = Doc("spec", S.SPEC_DRAFTING, S.SPEC_REVIEW, S.SPEC_APPROVAL)
PLAN = Doc("plan", S.DECOMPOSING, S.PLAN_REVIEW, S.PLAN_APPROVAL)
DOCS = {d.kind: d for d in (SPEC, PLAN)}


def render_status(feature: Feature, last_step: str, tasks: str = "—") -> str:
    revising = bool(feature.data.get("revision"))
    spec = "—"
    if draft := feature.data.get("spec_draft"):
        spec = f"draft v{draft['version']}, `{draft['path']}` (not in a PR yet)"
        if pr := feature.data.get("spec_pr"):
            spec = f"draft v{draft['version']} in #{pr['number']}, waiting for review"
            if revising and "plan_draft" not in feature.data:
                spec = f"draft v{draft['version']} in #{pr['number']}, being revised after review"
    if approved := feature.data.get("spec_approved"):
        spec = f"v{feature.spec_version} approved @ {(approved.get('merge_sha') or '?')[:7]}"
        spec += f" · #{approved['pr']}"
    plan = "—"
    if draft := feature.data.get("plan_draft"):
        plan = f"draft rev {draft['revision']}, `{draft['path']}` (not in a PR yet)"
        if pr := feature.data.get("plan_pr"):
            plan = f"draft rev {draft['revision']} in #{pr['number']}, waiting for review"
            if revising:
                plan = (
                    f"draft rev {draft['revision']} in #{pr['number']}, being revised after review"
                )
    if approved := feature.data.get("plan_approved"):
        plan = f"rev {feature.plan_revision} approved @ {(approved.get('merge_sha') or '?')[:7]}"
        plan += f" · #{approved['pr']}"
    started = f" · started by @{feature.started_by}" if feature.started_by else ""
    updated = feature.updated_at.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")
    return (
        "<!-- sf:status -->\n"
        f"**State:** {feature.state.display}\n"
        f"**Spec:** {spec}\n"
        f"**Plan:** {plan}\n"
        f"**Tasks:** {tasks}\n"
        f"**Cost so far:** ${feature.cost_usd:.2f}\n\n"
        f"<sub>Software Factory status, updated {updated}{started} · last step: {last_step}. "
        "Edits inside this block are overwritten.</sub>\n"
        "<!-- /sf:status -->"
    )


class PlanningFlow:
    def __init__(
        self,
        store: FeatureStore,
        queue: JobQueue,
        issues: Callable[[str], Issues],
        *,
        writer: SpecWriter | None = None,
        drafts: SpecDraftStore | None = None,
        repos: Callable[[str], Repo] | None = None,
        approvals: ApprovalsCheck | None = None,
        decomposer: Decomposer | None = None,
        plan_drafts: PlanDraftStore | None = None,
        tasks: TaskStore | None = None,
    ) -> None:
        self.store = store
        self.queue = queue
        self.issues = issues
        self.writer = writer
        self.drafts = drafts
        self.repos = repos
        self.approvals = approvals
        self.decomposer = decomposer
        self.plan_drafts = plan_drafts
        self.tasks = tasks

    # ---- job handlers ----------------------------------------------------------------

    async def start(self, job: Job) -> dict[str, Any]:
        """`sf:feature` added, or `/sf start`: begin (or resume) planning a feature."""
        p = job.payload
        repo, number = p["repo"], p["number"]
        issues = self.issues(repo)
        issue = await issues.get(number)
        if "pull_request" in issue:
            return {"ignored": "pull request"}
        if issue["state"] != "open":
            return {"ignored": "issue is closed"}

        actor = p.get("actor")
        if p.get("via") == "label":
            actor = await issues.labeled_by(number, "sf:feature")
        if actor and actor.endswith("[bot]"):
            return {"ignored": f"label added by {actor}"}  # e.g. our own, after /sf start
        if not actor or not await issues.can_write(actor):
            await self._deny_once(issues, number, actor)
            return {"ignored": f"{actor or 'unknown'} can't start features"}

        feature = await self.store.get(repo, number)
        if feature is None:
            feature = await self.store.create(
                repo, number, issue["title"], actor=actor, reason=f"started by @{actor}"
            ) or await self._must_get(repo, number)
        elif feature.state in TERMINAL:
            feature = await self.store.restart(
                feature, actor=actor, reason=f"restarted by @{actor}"
            )
        if p.get("via") == "command":
            await issues.add_labels(issue, ["sf:feature"])
        feature = await self.advance(feature)
        return {"state": feature.state.value}

    async def cancel(self, job: Job) -> dict[str, Any]:
        p = job.payload
        feature = await self.store.get(p["repo"], p["number"])
        if feature is None or feature.state in TERMINAL:
            return {"ignored": "not an active feature"}
        feature = await self.store.transition(
            feature, S.CANCELLED, reason=f"cancelled by @{p['actor']}", actor=p["actor"]
        )
        await self.sync(feature)
        return {"state": feature.state.value}

    async def retry(self, job: Job) -> dict[str, Any]:
        """`/sf retry`: resume a feature blocked on a human where it stopped."""
        p = job.payload
        feature = await self.store.get(p["repo"], p["number"])
        if feature is None or feature.state != S.BLOCKED_HUMAN:
            return {"ignored": "not blocked"}
        feature = await self.store.resume(
            feature, actor=p["actor"], reason=f"retried by @{p['actor']}"
        )
        feature = await self.advance(feature)
        return {"state": feature.state.value}

    async def draft_spec(self, job: Job) -> dict[str, Any]:
        """`spec.draft`: have the writer draft the spec, then move on or ask a human."""
        assert self.writer is not None and self.drafts is not None, "no spec writer configured"
        p = job.payload
        feature = await self.store.get(p["repo"], p["number"])
        if feature is None or feature.state != S.SPEC_DRAFTING:
            return {"ignored": f"not drafting ({feature.state if feature else 'untracked'})"}
        issues = self.issues(feature.repo)

        # A retried job finds the draft its earlier attempt stored (and paid for).
        draft = await self.drafts.for_job(job.id)
        if draft is None:
            issue = await issues.get(feature.number)
            comments = await issues.gh.get_all(
                f"/repos/{feature.repo}/issues/{feature.number}/comments"
            )
            revision = await self._revision(feature)
            draft = await self.writer.write(
                job.id, feature.repo, issue, comments, revision=revision
            )
            feature = await self.store.add_cost(feature, draft.cost_usd)

        info = {"id": draft.id, "version": draft.version, "path": draft.path}
        if draft.valid:
            tries = f"{draft.attempts} attempt{'s' if draft.attempts > 1 else ''}"
            what = "revised" if draft.branch else "drafted"
            feature = await self.store.transition(
                feature,
                S.SPEC_REVIEW,
                reason=f"spec v{draft.version} {what} ({tries}, ${draft.cost_usd:.2f})",
                data={"spec_draft": info},
            )
        else:
            await self._report_invalid_draft(issues, draft)
            feature = await self.store.transition(
                feature,
                S.BLOCKED_HUMAN,
                reason="spec draft needs a human"
                if draft.open_questions_only
                else f"spec draft still invalid after {draft.attempts} attempts",
                data={"blocked_from": S.SPEC_DRAFTING.value, "spec_draft": info},
            )
        await self.advance(feature)
        return {
            "state": feature.state.value,
            "draft": draft.id,
            "valid": draft.valid,
            "cost_usd": float(draft.cost_usd),
        }

    async def open_spec_pr(self, job: Job) -> dict[str, Any]:
        """`spec.pr`: commit the valid draft to its own branch and open the spec PR."""
        assert self.repos is not None and self.drafts is not None, "no repo access configured"
        p = job.payload
        feature = await self.store.get(p["repo"], p["number"])
        if feature is None or feature.state != S.SPEC_REVIEW:
            return {"ignored": f"not in spec review ({feature.state if feature else 'untracked'})"}
        draft = await self.drafts.get(feature.data["spec_draft"]["id"])
        repo = self.repos(feature.repo)
        if draft.branch and draft.pr:
            return await self._push_revision(feature, SPEC, draft, repo)

        # One branch per draft: a redraft never rewrites a branch a human may have touched.
        branch = f"sf/spec/{feature.number}-draft-{draft.id}"
        await repo.create_branch(branch, draft.base_sha)
        spec_title = draft.markdown.split("\n# ", 1)[-1].split("\n", 1)[0].strip()
        subject = f"Spec for #{feature.number}: {spec_title} (v{draft.version})"
        await repo.put_file(
            draft.path, branch=branch, text=draft.markdown, message=f"{subject}\n\n{draft.summary}"
        )
        pr = await repo.open_pull(
            head=branch,
            base="main",
            title=f"Spec: {spec_title} (#{feature.number})",
            body=render_spec_pr_body(feature, draft),
        )
        await self._validate(feature.repo, pr["number"], pr["head"]["sha"])
        # GitHub merges once the ruleset's reviews and checks pass; SF never merges (§6.1).
        merge_error = await repo.enable_auto_merge(pr["node_id"])
        if merge_error:
            log.warning("#%s: auto-merge not enabled: %s", pr["number"], merge_error)
        feature = await self.store.transition(
            feature,
            S.SPEC_APPROVAL,
            reason=f"spec PR #{pr['number']} opened (critics not built yet)",
            data={
                "spec_pr": {
                    "number": pr["number"],
                    "branch": branch,
                    "url": pr["html_url"],
                    "auto_merge": merge_error or "enabled",
                }
            },
        )
        await self._comment_once(
            self.issues(feature.repo),
            feature.number,
            f"<!-- sf:artifact spec-pr pr={pr['number']} -->",
            f"📝 The spec (v{draft.version}) is ready for review in #{pr['number']}.\n\n"
            f"> {draft.summary}\n\nApprove the PR to accept it, or request changes with "
            "comments to have it revised.",
        )
        await self.advance(feature)
        return {"state": feature.state.value, "pr": pr["number"], "branch": branch}

    async def draft_plan(self, job: Job) -> dict[str, Any]:
        """`plan.draft`: have the decomposer split the merged spec into tasks."""
        assert self.decomposer is not None and self.plan_drafts is not None
        p = job.payload
        feature = await self.store.get(p["repo"], p["number"])
        if feature is None or feature.state != S.DECOMPOSING:
            return {"ignored": f"not decomposing ({feature.state if feature else 'untracked'})"}
        issues = self.issues(feature.repo)

        draft = await self.plan_drafts.for_job(job.id)
        if draft is None:
            policy = await self.policy(feature.repo)
            draft = await self.decomposer.write(
                job.id,
                feature.repo,
                number=feature.number,
                spec_path=feature.data["spec_draft"]["path"],
                spec_sha=feature.data["spec_approved"]["merge_sha"],
                max_tasks=policy.limits.max_tasks_per_feature,
                revision=await self._revision(feature),
            )
            feature = await self.store.add_cost(feature, draft.cost_usd)

        info = {"id": draft.id, "revision": draft.revision, "path": draft.path}
        if draft.valid:
            tries = f"{draft.attempts} attempt{'s' if draft.attempts > 1 else ''}"
            what = "revised" if draft.branch else "drafted"
            feature = await self.store.transition(
                feature,
                S.PLAN_REVIEW,
                reason=f"plan rev {draft.revision} {what} ({tries}, ${draft.cost_usd:.2f})",
                data={"plan_draft": info},
            )
        else:
            await self._report_invalid_plan(issues, draft)
            feature = await self.store.transition(
                feature,
                S.BLOCKED_HUMAN,
                reason=f"plan still invalid after {draft.attempts} attempts",
                data={"blocked_from": S.DECOMPOSING.value, "plan_draft": info},
            )
        await self.advance(feature)
        return {
            "state": feature.state.value,
            "draft": draft.id,
            "valid": draft.valid,
            "cost_usd": float(draft.cost_usd),
        }

    async def open_plan_pr(self, job: Job) -> dict[str, Any]:
        """`plan.pr`: commit the valid plan to its own branch and open the plan PR."""
        assert self.repos is not None and self.plan_drafts is not None
        p = job.payload
        feature = await self.store.get(p["repo"], p["number"])
        if feature is None or feature.state != S.PLAN_REVIEW:
            return {"ignored": f"not in plan review ({feature.state if feature else 'untracked'})"}
        draft = await self.plan_drafts.get(feature.data["plan_draft"]["id"])
        repo = self.repos(feature.repo)
        if draft.branch and draft.pr:
            return await self._push_revision(feature, PLAN, draft, repo)

        branch = f"sf/plan/{feature.number}-draft-{draft.id}"
        await repo.create_branch(branch, draft.base_sha)
        title = draft.markdown.split("\n# Plan:", 1)[-1].split("\n", 1)[0].strip()
        subject = f"Plan for #{feature.number}: {title} (rev {draft.revision})"
        await repo.put_file(
            draft.path, branch=branch, text=draft.markdown, message=f"{subject}\n\n{draft.summary}"
        )
        pr = await repo.open_pull(
            head=branch,
            base="main",
            title=f"Plan: {title} (#{feature.number})",
            body=render_plan_pr_body(feature, draft),
        )
        await self._validate(feature.repo, pr["number"], pr["head"]["sha"])
        merge_error = await repo.enable_auto_merge(pr["node_id"])
        if merge_error:
            log.warning("#%s: auto-merge not enabled: %s", pr["number"], merge_error)
        feature = await self.store.transition(
            feature,
            S.PLAN_APPROVAL,
            reason=f"plan PR #{pr['number']} opened (plan critic not built yet)",
            data={
                "plan_pr": {
                    "number": pr["number"],
                    "branch": branch,
                    "url": pr["html_url"],
                    "auto_merge": merge_error or "enabled",
                }
            },
        )
        await self._comment_once(
            self.issues(feature.repo),
            feature.number,
            f"<!-- sf:artifact plan-pr pr={pr['number']} -->",
            f"🗂️ The plan (rev {draft.revision}) is ready for review in #{pr['number']}.\n\n"
            f"> {draft.summary}\n\nApprove the PR to accept it: SF then opens one issue per "
            "task. Or request changes with comments to have it revised.",
        )
        await self.advance(feature)
        return {"state": feature.state.value, "pr": pr["number"], "branch": branch}

    async def pr_review(self, job: Job) -> dict[str, Any]:
        """`pr.review`: recompute `sf/approvals`; changes requested start a revision."""
        assert self.repos is not None and self.approvals is not None
        p = job.payload
        found = await self.store.by_doc_pr(p["repo"], p["number"])
        if found is None:
            return {"ignored": "not a spec or plan PR"}
        feature, kind = found
        doc = DOCS[kind]
        repo = self.repos(feature.repo)
        pr = await repo.pull(p["number"])
        if pr["state"] != "open":
            return {"ignored": "PR is not open"}
        issues = self.issues(feature.repo)
        issue = await issues.get(feature.number)
        gate = await self.approvals.spec_gate(feature.repo, pr, feature, issue, kind)
        await self.approvals.report(feature.repo, pr["head"]["sha"], gate.verdict)
        info = feature.data[doc.pr_key]
        if pr.get("auto_merge") is None and await self._auto_merge_lost(repo, pr, info):
            error = await repo.enable_auto_merge(pr["node_id"])
            if error and ALREADY_MERGEABLE in error:
                # Auto-merge can only be armed before the PR is mergeable. It already is
                # (e.g. approved while auto-merge was off), so do what auto-merge would:
                # merge through the API, which enforces the same rules, at this head.
                if gate.verdict.approved:
                    error = await repo.merge(pr["number"], pr["head"]["sha"])
                    log.info(
                        "#%s: merged via the API%s", pr["number"], f": {error}" if error else ""
                    )
                else:
                    error = None  # try again once the factory's gate passes
            else:
                log.info(
                    "#%s: auto-merge re-enabled%s", pr["number"], f": {error}" if error else ""
                )
            feature = await self.store.merge_data(
                feature, {doc.pr_key: info | {"auto_merge": error or "enabled"}}
            )
        result: dict[str, Any] = {
            "approved": gate.verdict.approved,
            "waiting": [r.label for r in gate.verdict.requirements if not r.approved_by],
        }
        if feature.state != doc.approval:
            return result | {"state": feature.state.value}

        handled = set(feature.data.get("handled_reviews", []))
        pending = [
            r for u, r in latest_reviews(gate.reviews).items()
            if r["state"] == "CHANGES_REQUESTED" and r["id"] not in handled
            and not u.endswith("[bot]") and await issues.can_write(u)
        ]  # fmt: skip
        if not pending:
            return result | {"state": feature.state.value}

        ids = sorted(r["id"] for r in pending)
        who = ", ".join(sorted("@" + r["user"]["login"] for r in pending))
        rounds = feature.data.get("review_rounds", 0) + 1
        data = {"handled_reviews": sorted(handled | set(ids)), "review_rounds": rounds}
        if rounds > gate.policy.limits.max_review_rounds:
            feature = await self.store.transition(
                feature,
                S.BLOCKED_HUMAN,
                reason=f"changes requested by {who}, past {rounds - 1} review rounds",
                data=data | {"blocked_from": doc.approval.value},
            )
            await self._comment_once(
                issues,
                feature.number,
                f"<!-- sf:artifact review-limit pr={pr['number']} round={rounds} -->",
                f"The {kind} in #{pr['number']} has been through {rounds - 1} review rounds, the "
                f"policy's limit. Edit the {kind} in the PR yourself and approve it, or close the "
                "PR to cancel the feature. `/sf retry` allows one more automatic revision.",
            )
        else:
            feature = await self.store.transition(
                feature,
                doc.drafting,
                reason=f"changes requested by {who} in #{pr['number']} (round {rounds})",
                data=data
                | {"revision": {"pr": pr["number"], "branch": pr["head"]["ref"], "reviews": ids}},
            )
        feature = await self.advance(feature)
        return result | {"state": feature.state.value, "revision_round": rounds}

    spec_pr_review = pr_review

    @staticmethod
    async def _auto_merge_lost(repo: Repo, pr: dict[str, Any], info: dict[str, Any]) -> bool:
        """Whether auto-merge is off without a person having turned it off.

        Opened before auto-merge existed: try once. Otherwise only when GitHub disabled
        it itself (e.g. the PR was closed and reopened): a person who turned it off
        meant it, and SF leaves it off.
        """
        if "auto_merge" not in info:
            return True
        if info["auto_merge"] != "enabled":
            return ALREADY_MERGEABLE in info["auto_merge"]  # other failures: not allowed here
        by = await repo.auto_merge_disabled_by(pr["number"])
        return by is not None and by.endswith("[bot]")

    async def _finish_approvals_check(
        self, feature: Feature, pr: dict[str, Any], kind: str = "spec"
    ) -> None:
        """Leave `sf/approvals` finished on the merged commit, not pending forever."""
        assert self.approvals is not None
        try:
            issue = await self.issues(feature.repo).get(feature.number)
            gate = await self.approvals.spec_gate(feature.repo, pr, feature, issue, kind)
            await self.approvals.report(feature.repo, pr["head"]["sha"], gate.verdict, merged=True)
        except Exception:  # cosmetic: never block recording the merge
            log.warning("couldn't finish %s on #%s", "sf/approvals", pr["number"], exc_info=True)

    async def pr_closed(self, job: Job) -> dict[str, Any]:
        """`pr.closed`: a merged spec or plan PR approves it; closed unmerged cancels."""
        assert self.repos is not None
        p = job.payload
        found = await self.store.by_doc_pr(p["repo"], p["number"])
        if found is None:
            return {"ignored": "not a spec or plan PR"}
        feature, kind = found
        doc = DOCS[kind]
        in_flight = {doc.drafting, doc.review, doc.approval}
        blocked_here = feature.state == S.BLOCKED_HUMAN and feature.data.get("blocked_from") in {
            s.value for s in in_flight
        }
        if feature.state not in in_flight and not blocked_here:
            return {"ignored": f"already {feature.state}"}
        if not p.get("merged"):
            feature = await self.store.transition(
                feature,
                S.CANCELLED,
                reason=f"{kind} PR #{p['number']} closed without merging",
            )
            await self.sync(feature)
            return {"state": feature.state.value}
        if feature.state != doc.approval:
            # Merged by hand mid-revision: a human decides how to go on.
            log.warning("#%s merged while feature was %s", p["number"], feature.state)
            if feature.state != S.BLOCKED_HUMAN:
                feature = await self.store.transition(
                    feature,
                    S.BLOCKED_HUMAN,
                    reason=f"{kind} PR #{p['number']} merged mid-revision",
                    data={"blocked_from": doc.approval.value},
                )
            await self.sync(feature)
            return {"state": feature.state.value}

        repo = self.repos(feature.repo)
        pr = await repo.pull(p["number"])
        approvers = sorted(
            u for u, r in latest_reviews(await repo.reviews(p["number"])).items()
            if r["state"] == "APPROVED" and r.get("commit_id") == pr["head"]["sha"]
        )  # fmt: skip
        await self._finish_approvals_check(feature, pr, kind)
        approved = {
            "pr": p["number"],
            "head_sha": pr["head"]["sha"],
            "merge_sha": pr.get("merge_commit_sha"),
            "approvers": approvers,
            "at": pr.get("merged_at"),
        }
        by = ", ".join("@" + a for a in approvers) or "?"
        issues = self.issues(feature.repo)
        if kind == "spec":
            version = feature.data["spec_draft"]["version"]
            feature = await self.store.set_spec_version(feature, version)
            feature = await self.store.transition(
                feature,
                S.DECOMPOSING,
                reason=f"spec v{version} approved by {by} and merged (#{p['number']})",
                data={"spec_approved": approved, "review_rounds": 0},
            )
            await self._comment_once(
                issues,
                feature.number,
                f"<!-- sf:artifact spec-merged pr={p['number']} -->",
                f"✅ Spec v{version} is approved and merged (#{p['number']}). Next: the "
                "decomposer splits it into tasks, for review in a plan PR.",
            )
        else:
            revision = feature.data["plan_draft"]["revision"]
            feature = await self.store.set_plan_revision(feature, revision)
            feature = await self.store.transition(
                feature,
                S.IN_DELIVERY,
                reason=f"plan rev {revision} approved by {by} and merged (#{p['number']})",
                data={"plan_approved": approved | {"revision": revision}, "review_rounds": 0},
            )
        await self.advance(feature)
        return {"state": feature.state.value, "approvers": approvers}

    spec_pr_closed = pr_closed

    async def apply_plan(self, job: Job) -> dict[str, Any]:
        """`plan.apply`: open (or update) one issue per task of the merged plan."""
        assert self.repos is not None and self.tasks is not None
        p = job.payload
        feature = await self.store.get(p["repo"], p["number"])
        if feature is None or feature.state != S.IN_DELIVERY:
            return {"ignored": f"not in delivery ({feature.state if feature else 'untracked'})"}
        approved = feature.data["plan_approved"]
        if feature.data.get("tasks_applied") == approved["revision"]:
            return {"ignored": f"plan rev {approved['revision']} already applied"}
        repo = self.repos(feature.repo)
        spec_path = feature.data["spec_draft"]["path"]
        spec_sha = feature.data["spec_approved"]["merge_sha"]
        path = feature.data["plan_draft"]["path"]
        spec_file = await repo.file(spec_path, spec_sha)
        plan_file = await repo.file(path, approved["merge_sha"])
        if spec_file is None or plan_file is None:
            raise LookupError(f"#{feature.number}: merged spec or plan not found")
        spec, plan = parse_spec(spec_file[0]), parse_plan(plan_file[0])
        links = PlanLinks(
            repo=feature.repo, spec_path=spec_path, spec_sha=spec_sha, plan_path=path,
            plan_sha=approved["merge_sha"], plan_pr=approved["pr"],
        )  # fmt: skip
        issues = self.issues(feature.repo)
        issue = await issues.get(feature.number)
        tasks = await PlanApplier(self.tasks).apply(issues, issue, plan, spec, links)
        feature = await self.store.merge_data(feature, {"tasks_applied": plan.revision})
        by_key = {t.key: t for t in tasks}
        rows = "\n".join(
            f"| {t.key} | #{by_key[t.key].issue_number} | {t.title} | "
            f"{', '.join(t.depends_on) or '—'} | {by_key[t.key].state.display} |"
            for t in plan.active_tasks
            if t.key in by_key
        )
        await self._comment_once(
            issues,
            feature.number,
            f"<!-- sf:artifact tasks rev={plan.revision} -->",
            f"✅ Plan rev {plan.revision} is approved and merged (#{approved['pr']}). "
            f"Its tasks are open as sub-issues of this feature:\n\n"
            "| Key | Issue | Task | Depends on | State |\n|---|---|---|---|---|\n"
            f"{rows}\n\nReady tasks start automatically; each one arrives as a PR to review.",
        )
        await self.advance(feature)  # schedules the ready tasks
        return {"state": feature.state.value, "tasks": {t.key: t.issue_number for t in tasks}}

    async def advance_job(self, job: Job) -> dict[str, Any]:
        """`feature.advance` from the reconciler: redo whatever the state needs."""
        p = job.payload
        feature = await self.store.get(p["repo"], p["number"])
        if feature is None or feature.state in TERMINAL:
            return {"ignored": "not active"}
        feature = await self.advance(feature, tick=p.get("tick"))
        return {"state": feature.state.value}

    # ---- the flow --------------------------------------------------------------------

    async def advance(self, feature: Feature, *, tick: str | None = None) -> Feature:
        """Do what the current state needs, then mirror the result to GitHub.

        Jobs are keyed by the time the state was entered, so repeating `advance` adds
        nothing. A reconciler `tick` makes the recurring ones (approvals) run again.
        """
        if feature.state == S.TRIAGE:
            # Triage (clarity check, `needs_info`) is roadmap 1.5; until then every
            # feature goes straight to drafting.
            feature = await self.store.transition(
                feature, S.SPEC_DRAFTING, reason="triage skipped (not built yet)"
            )
        if feature.state == S.SPEC_DRAFTING:
            key = f"spec.draft:{feature.repo}#{feature.number}:{feature.updated_at.isoformat()}"
            job_id = await self.queue.enqueue(
                "spec.draft",
                {"repo": feature.repo, "number": feature.number},
                key=key,
                max_attempts=SPEC_DRAFT_ATTEMPTS,
            )
            if job_id:
                log.info("feature #%s: spec.draft job %s", feature.number, job_id)
        if feature.state == S.SPEC_REVIEW and self.repos is not None:
            # Spec critics (roadmap 1.6) will run here; for now the draft goes straight to a PR.
            key = f"spec.pr:{feature.repo}#{feature.number}:{feature.updated_at.isoformat()}"
            job_id = await self.queue.enqueue(
                "spec.pr", {"repo": feature.repo, "number": feature.number}, key=key
            )
            if job_id:
                log.info("feature #%s: spec.pr job %s", feature.number, job_id)
        if feature.state == S.DECOMPOSING and self.decomposer is not None:
            await self._enqueue("plan.draft", feature, max_attempts=SPEC_DRAFT_ATTEMPTS)
        if feature.state == S.PLAN_REVIEW and self.repos is not None:
            # The plan critic (roadmap 1.8) will run here; for now the plan goes straight to a PR.
            await self._enqueue("plan.pr", feature)
        for doc in (SPEC, PLAN):
            if (
                feature.state == doc.approval
                and self.approvals
                and (pr := feature.data.get(doc.pr_key))
            ):
                when = tick or feature.updated_at.isoformat()
                await self.queue.enqueue(
                    "pr.review",
                    {"repo": feature.repo, "number": pr["number"]},
                    key=f"pr.review:{feature.repo}#{pr['number']}:{when}",
                )
        if (
            feature.state == S.IN_DELIVERY
            and self.tasks is not None
            and (approved := feature.data.get("plan_approved"))
        ):
            if feature.data.get("tasks_applied") != approved["revision"]:
                await self._enqueue("plan.apply", feature, suffix=f"rev{approved['revision']}")
            else:  # start whatever tasks can run (the scheduler works repo-wide)
                when = tick or feature.updated_at.isoformat()
                await self.queue.enqueue(
                    "task.schedule", {"repo": feature.repo},
                    key=f"task.schedule:{feature.repo}:{when}", priority=1,
                )  # fmt: skip
        await self.sync(feature)
        return feature

    async def _enqueue(
        self, kind: str, feature: Feature, *, suffix: str | None = None, max_attempts: int = 5
    ) -> None:
        """A job for the state the feature is in, once per entry into that state."""
        when = suffix or feature.updated_at.isoformat()
        job_id = await self.queue.enqueue(
            kind,
            {"repo": feature.repo, "number": feature.number},
            key=f"{kind}:{feature.repo}#{feature.number}:{when}",
            max_attempts=max_attempts,
        )
        if job_id:
            log.info("feature #%s: %s job %s", feature.number, kind, job_id)

    async def sync(self, feature: Feature) -> None:
        """Make the issue's labels and status block match the database."""
        issues = self.issues(feature.repo)
        issue = await issues.get(feature.number)
        history = await self.store.history(feature.repo, feature.number)
        last_step = history[-1].reason if history else "—"
        await issues.set_state_label(issue, feature.state.label)
        if feature.state in WAITING_ON_HUMAN:
            await issues.add_labels(issue, ["sf:human"])
        else:
            await issues.remove_label(issue, "sf:human")
        tasks = summarize(await self.tasks.for_feature(feature.repo, feature.number)) if (
            self.tasks is not None and feature.data.get("tasks_applied")
        ) else "—"  # fmt: skip
        await issues.set_status_block(issue, render_status(feature, last_step, tasks))

    # ---- helpers ---------------------------------------------------------------------

    async def _must_get(self, repo: str, number: int) -> Feature:
        feature = await self.store.get(repo, number)
        if feature is None:
            raise InvalidTransition(f"{repo}#{number} vanished")
        return feature

    async def _report_invalid_draft(self, issues: Issues, draft: SpecDraft) -> None:
        marker = f"<!-- sf:artifact spec-draft-invalid draft={draft.id} -->"
        comments = await issues.gh.get_all(f"/repos/{issues.repo}/issues/{draft.number}/comments")
        if any(marker in (c.get("body") or "") for c in comments):
            return
        if draft.open_questions_only:
            spec = parse_open_questions(draft.markdown)
            head = (
                "The spec writer needs answers before it can finish the spec:\n\n"
                f"{spec}\n\nAnswer in a comment (or edit the issue), then comment `/sf retry`."
            )
        else:
            found = "\n".join(
                f"- `{i.code}`{f' ({i.ref})' if i.ref else ''}: {i.message}" for i in draft.issues
            )
            head = (
                f"The spec writer couldn't produce a valid spec in {draft.attempts} attempts. "
                f"Problems in the last draft:\n\n{found}\n\n"
                "Clarify the issue if it's ambiguous, then comment `/sf retry`."
            )
        await issues.comment(
            draft.number,
            f"{head}\n\n<details><summary>Last draft</summary>\n\n~~~~markdown\n"
            f"{draft.markdown}~~~~\n</details>\n\n{marker}",
        )

    async def _validate(self, repo: str, pr: int, sha: str) -> None:
        await self.queue.enqueue(
            "pr.validate",
            {"repo": repo, "number": pr, "head_sha": sha},
            key=f"pr.validate:{repo}#{pr}:{sha}",
        )

    async def _revision(self, feature: Feature) -> Revision | None:
        """The review feedback a revision must address, from the reviews that asked."""
        info = feature.data.get("revision")
        if not info or self.repos is None:
            return None
        repo = self.repos(feature.repo)
        reviews = {r["id"]: r for r in await repo.reviews(info["pr"])}
        notes = []
        for review_id in info["reviews"]:
            review = reviews.get(review_id)
            if review is None:
                continue
            author = review["user"]["login"]
            if (review.get("body") or "").strip():
                notes.append(ReviewNote(author=author, body=review["body"].strip()))
            for c in await repo.review_comments(info["pr"], review_id):
                notes.append(
                    ReviewNote(
                        author=author,
                        body=c["body"],
                        comment_id=c["id"],
                        path=c.get("path"),
                        line=c.get("line") or c.get("original_line"),
                    )
                )
        return Revision(pr=info["pr"], branch=info["branch"], notes=notes)

    async def _push_revision(
        self, feature: Feature, doc: Doc, draft: SpecDraft | PlanDraft, repo: Repo
    ) -> dict[str, Any]:
        """Commit a revised draft onto its open PR, answer each comment, re-request review."""
        assert draft.pr is not None and draft.branch is not None
        rounds = feature.data.get("review_rounds", 1)
        tag = f"draft={draft.id}" if doc is SPEC else f"plan-draft={draft.id}"
        await repo.put_file(
            draft.path,
            branch=draft.branch,
            text=draft.markdown,
            message=f"Revise {doc.kind} for #{feature.number} after review (round {rounds})\n\n"
            f"{draft.summary}",
        )
        existing = await repo.pull_comments(draft.pr)
        for reply in draft.replies:
            marker = f"<!-- sf:artifact reply {tag} comment={reply.comment_id} -->"
            if not any(marker in (c.get("body") or "") for c in existing):
                await repo.reply_to_review_comment(
                    draft.pr, reply.comment_id, f"{reply.reply}\n\n{marker}"
                )
        issues = self.issues(feature.repo)
        await self._comment_once(
            issues,
            draft.pr,
            f"<!-- sf:artifact revision {tag} -->",
            f"✏️ Revised after review (round {rounds}): {draft.summary}",
        )
        pr = await repo.pull(draft.pr)
        reviewers = sorted(
            {r["user"]["login"] for r in await repo.reviews(draft.pr)
             if r["id"] in feature.data.get("revision", {}).get("reviews", [])}
        )  # fmt: skip
        try:
            await repo.request_reviewers(draft.pr, reviewers)
        except GitHubError as exc:
            log.warning("#%s: couldn't re-request review: %s", draft.pr, exc)
        await self._validate(feature.repo, draft.pr, pr["head"]["sha"])
        feature = await self.store.transition(
            feature,
            doc.approval,
            reason=f"{doc.kind} revised in #{draft.pr} (round {rounds}), review re-requested",
            data={"revision": None},
        )
        await self.advance(feature)
        return {"state": feature.state.value, "pr": draft.pr, "revised": True}

    async def policy(self, repo_name: str) -> Any:
        assert self.repos is not None
        found = await self.repos(repo_name).file(POLICY_PATH, "main")
        return load_policy(found[0] if found else None)

    async def _report_invalid_plan(self, issues: Issues, draft: PlanDraft) -> None:
        found = "\n".join(
            f"- `{i.code}`{f' ({i.ref})' if i.ref else ''}: {i.message}" for i in draft.issues
        )
        await self._comment_once(
            issues,
            draft.number,
            f"<!-- sf:artifact plan-draft-invalid draft={draft.id} -->",
            f"The decomposer couldn't produce a valid plan in {draft.attempts} attempts. "
            f"Problems in the last plan:\n\n{found}\n\nIf the spec is the problem, change it "
            "with a new spec PR; otherwise comment `/sf retry`.\n\n<details><summary>Last plan"
            f"</summary>\n\n~~~~markdown\n{draft.markdown}~~~~\n</details>",
        )

    async def _comment_once(self, issues: Issues, number: int, marker: str, body: str) -> None:
        comments = await issues.gh.get_all(f"/repos/{issues.repo}/issues/{number}/comments")
        if not any(marker in (c.get("body") or "") for c in comments):
            await issues.comment(number, f"{body}\n\n{marker}")

    async def _deny_once(self, issues: Issues, number: int, actor: str | None) -> None:
        comments = await issues.gh.get_all(f"/repos/{issues.repo}/issues/{number}/comments")
        if any(_DENIED_MARKER in (c.get("body") or "") for c in comments):
            return
        who = f"@{actor}" if actor else "Whoever added the label"
        await issues.comment(
            number,
            f"{who} can't start planning: only people with write access to this repository "
            f"can. A maintainer can add the `sf:feature` label or comment `/sf start`.\n\n"
            f"{_DENIED_MARKER}",
        )


def parse_open_questions(markdown: str) -> str:
    """The body of a draft's `## Open questions` section, for asking a human."""
    match = re.search(r"^## Open questions[^\n]*\n(.*?)(?=^## |\Z)", markdown, re.M | re.S)
    return match.group(1).strip() if match else "(see the draft below)"


def render_spec_pr_body(feature: Feature, draft: SpecDraft) -> str:
    tries = f"{draft.attempts} attempt{'s' if draft.attempts > 1 else ''}"
    return (
        f"Spec for #{feature.number}, version {draft.version}, drafted by Software Factory.\n\n"
        f"> {draft.summary}\n\n"
        "**This PR is how the spec gets decided:**\n"
        "- **Approve** to accept the spec. Planning then moves on to tasks.\n"
        "- **Request changes** with comments to have the spec writer revise it.\n"
        f"- Or edit `{draft.path}` in this PR yourself: `sf/validate` re-checks every push.\n\n"
        f"<sub>draft {draft.id} · {tries} · ${draft.cost_usd:.2f} · "
        f"based on `{draft.base_sha[:7]}`</sub>\n\n"
        f"<!-- sf:artifact spec-pr feature={feature.number} draft={draft.id} -->"
    )


def render_plan_pr_body(feature: Feature, draft: PlanDraft) -> str:
    tries = f"{draft.attempts} attempt{'s' if draft.attempts > 1 else ''}"
    summary = draft.markdown.split(GENERATED_START, 1)[-1].split(GENERATED_END, 1)[0].strip()
    return (
        f"Plan for #{feature.number}, revision {draft.revision}, drafted by Software Factory "
        f"from the spec merged at `{draft.spec_sha[:7]}`.\n\n"
        f"> {draft.summary}\n\n{summary}\n\n"
        "**This PR is how the plan gets decided:**\n"
        "- **Approve** to accept it. SF then opens one issue per task, as sub-issues of "
        f"#{feature.number}.\n"
        "- **Request changes** with comments to have the decomposer revise it.\n"
        f"- Or edit the task sections of `{draft.path}` yourself: `sf/validate` re-checks every "
        "push.\n\n"
        f"<sub>plan draft {draft.id} · {tries} · ${draft.cost_usd:.2f}</sub>\n\n"
        f"<!-- sf:artifact plan-pr feature={feature.number} draft={draft.id} -->"
    )
