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
from typing import Any

from sf.github.issues import Issues
from sf.github.repo import Repo
from sf.jobs.queue import Job, JobQueue
from sf.orchestrator.feature import (
    TERMINAL,
    Feature,
    FeatureState,
    FeatureStore,
    InvalidTransition,
)
from sf.pipelines.planning.spec_writer import (
    SpecDraft,
    SpecDraftStore,
    SpecWriter,
)

log = logging.getLogger(__name__)

S = FeatureState
WAITING_ON_HUMAN = frozenset({S.NEEDS_INFO, S.SPEC_APPROVAL, S.PLAN_APPROVAL, S.BLOCKED_HUMAN})
_DENIED_MARKER = "<!-- sf:artifact start-denied -->"
SPEC_DRAFT_ATTEMPTS = 3  # job attempts; each runs up to SpecWriter.max_attempts agent runs


def render_status(feature: Feature, last_step: str) -> str:
    spec = f"v{feature.spec_version}" if feature.spec_version else "—"
    if draft := feature.data.get("spec_draft"):
        spec = f"draft v{draft['version']}, `{draft['path']}` (not in a PR yet)"
        if pr := feature.data.get("spec_pr"):
            spec = f"draft v{draft['version']} in #{pr['number']}, waiting for review"
    plan = f"rev {feature.plan_revision}" if feature.plan_revision else "—"
    started = f" · started by @{feature.started_by}" if feature.started_by else ""
    updated = feature.updated_at.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")
    return (
        "<!-- sf:status -->\n"
        f"**State:** {feature.state.display}\n"
        f"**Spec:** {spec}\n"
        f"**Plan:** {plan}\n"
        "**Tasks:** —\n"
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
    ) -> None:
        self.store = store
        self.queue = queue
        self.issues = issues
        self.writer = writer
        self.drafts = drafts
        self.repos = repos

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
            draft = await self.writer.write(job.id, feature.repo, issue, comments)
            feature = await self.store.add_cost(feature, draft.cost_usd)

        info = {"id": draft.id, "version": draft.version, "path": draft.path}
        if draft.valid:
            tries = f"{draft.attempts} attempt{'s' if draft.attempts > 1 else ''}"
            feature = await self.store.transition(
                feature,
                S.SPEC_REVIEW,
                reason=f"spec v{draft.version} drafted ({tries}, ${draft.cost_usd:.2f})",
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
        await self.queue.enqueue(
            "pr.validate",
            {"repo": feature.repo, "number": pr["number"], "head_sha": pr["head"]["sha"]},
            key=f"pr.validate:{feature.repo}#{pr['number']}:{pr['head']['sha']}",
        )
        feature = await self.store.transition(
            feature,
            S.SPEC_APPROVAL,
            reason=f"spec PR #{pr['number']} opened (critics not built yet)",
            data={"spec_pr": {"number": pr["number"], "branch": branch, "url": pr["html_url"]}},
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

    # ---- the flow --------------------------------------------------------------------

    async def advance(self, feature: Feature) -> Feature:
        """Do what the current state needs, then mirror the result to GitHub."""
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
        await self.sync(feature)
        return feature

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
        await issues.set_status_block(issue, render_status(feature, last_step))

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
