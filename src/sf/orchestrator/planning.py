"""Planning flow: from a started feature to an approved spec and plan (ARCHITECTURE.md §4.1).

Features live in the factory (§2): the UI starts, pauses and cancels them, and what SF
has to tell people goes into notes (§3.3). Specs and plans are reviewed in the factory:
people comment, edit, request changes and approve a revision there (§6.1). An approved
revision reaches `main` through a PR that SF merges at once, pinned to exactly the
approved content.

Level-triggered: `advance` looks at the feature's current state and does whatever
that state needs, so a retried or repeated job carries on where the last one
stopped instead of starting over. Jobs it enqueues use keys derived from the
state's entry time, so repeating `advance` never enqueues twice.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal, NamedTuple

from sf.agents.base import AgentError
from sf.agents.ledger import Ledger
from sf.gate.evaluator import Verdict
from sf.gate.keeper import Gatekeeper
from sf.gate.store import Item, ThreadStore, content_hash
from sf.gate.watch import CONFIG_PATH
from sf.github.repo import Repo
from sf.jobs.queue import Job, JobQueue
from sf.models.config import FactoryConfig
from sf.orchestrator.feature import (
    TERMINAL,
    Feature,
    FeatureState,
    FeatureStore,
    TransitionConflict,
)
from sf.orchestrator.notes import NoteStore
from sf.orchestrator.tasks import BUSY, DONE, PlanApplier, Task, TaskState, TaskStore
from sf.pipelines.delivery.deploys import EnvDeploy
from sf.pipelines.delivery.smoke import SmokeTarget, targets
from sf.pipelines.delivery.verifier import Verifier, followups, render_report
from sf.pipelines.planning.critic import Critic, Critique, CritiqueStore
from sf.pipelines.planning.decomposer import Decomposer, LiveTask, PlanDraft, PlanDraftStore
from sf.pipelines.planning.plan_md import parse_plan
from sf.pipelines.planning.spec_writer import (
    ReviewNote,
    Revision,
    SpecDraft,
    SpecDraftStore,
    SpecWriter,
)
from sf.policy import POLICY_PATH, load_policy

log = logging.getLogger(__name__)

S = FeatureState
WAITING_ON_HUMAN = frozenset({S.NEEDS_INFO, S.SPEC_APPROVAL, S.PLAN_APPROVAL, S.BLOCKED_HUMAN})
VERIFY_RETRIES = 2  # more verifications when tests couldn't run, before a person is asked
VERIFY_RETRY_DELAY = timedelta(minutes=5)  # a network glitch usually passes by then
SPEC_DRAFT_ATTEMPTS = 3  # job attempts; each runs up to SpecWriter.max_attempts agent runs


class Doc(NamedTuple):
    """A planning document and the states its review goes through."""

    kind: Literal["spec", "plan"]
    drafting: FeatureState
    review: FeatureState
    approval: FeatureState

    @property
    def pr_key(self) -> str:
        """Where the commit PR of the approved revision is recorded."""
        return f"{self.kind}_pr"

    @property
    def draft_key(self) -> str:
        return f"{self.kind}_draft"


SPEC = Doc("spec", S.SPEC_DRAFTING, S.SPEC_REVIEW, S.SPEC_APPROVAL)
PLAN = Doc("plan", S.DECOMPOSING, S.PLAN_REVIEW, S.PLAN_APPROVAL)
DOCS = {d.kind: d for d in (SPEC, PLAN)}


def critic_lines(critique: Critique | None, kind: str) -> tuple[str, str]:
    """What the critic found, for the transition's reason and the review note."""
    if critique is None:
        return "no critic", ""
    if critique.error:
        return "the critic failed", (f"The {kind} critic couldn't run, so nobody checked this "
                                     "revision before you. ")  # fmt: skip
    blocking, suggestions = len(critique.blocking), len(critique.suggestions)
    rounds = f" after {critique.round - 1} revision{'s' if critique.round > 2 else ''}" if (
        critique.round > 1) else ""  # fmt: skip
    if blocking:
        said = f"the critic still sees {blocking} blocking problem{'s' if blocking > 1 else ''}"
        return said + rounds, (f"The {kind} critic still sees **{blocking} blocking "
                               f"problem{'s' if blocking > 1 else ''}**{rounds}: see them on "
                               "the screen. ")  # fmt: skip
    extra = f", {suggestions} suggestion{'s' if suggestions > 1 else ''}" if suggestions else ""
    return f"critic: no blocking problems{extra}{rounds}", (
        f"The {kind} critic found no blocking problems{rounds}"
        + (f" and has {suggestions} suggestion{'s' if suggestions > 1 else ''} on the screen"
           if suggestions else "") + ". ")  # fmt: skip


def feature_link(feature: Feature, ui_url: str | None) -> str:
    """`F-<n>`, linked to its page in the factory UI when the UI's address is known."""
    label = f"F-{feature.number}"
    return f"[{label}]({ui_url.rstrip('/')}/features/{feature.number})" if ui_url else label


class PlanningFlow:
    def __init__(
        self,
        store: FeatureStore,
        queue: JobQueue,
        notes: NoteStore,
        *,
        ui_url: str | None = None,
        writer: SpecWriter | None = None,
        drafts: SpecDraftStore | None = None,
        repos: Callable[[str], Repo] | None = None,
        gatekeeper: Gatekeeper | None = None,
        threads: ThreadStore | None = None,
        decomposer: Decomposer | None = None,
        plan_drafts: PlanDraftStore | None = None,
        tasks: TaskStore | None = None,
        ledger: Ledger | None = None,
        verifier: Verifier | None = None,
        critic: Critic | None = None,
        critiques: CritiqueStore | None = None,
    ) -> None:
        self.store = store
        self.queue = queue
        self.notes = notes
        self.ui_url = ui_url
        self.writer = writer
        self.drafts = drafts
        self.repos = repos
        self.gatekeeper = gatekeeper
        self.threads = threads
        self.decomposer = decomposer
        self.plan_drafts = plan_drafts
        self.tasks = tasks
        self.ledger = ledger
        self.verifier = verifier
        self.critic = critic
        self.critiques = critiques
        assert critic is None or critiques is not None, "a critic needs somewhere to save"

    # ---- job handlers ----------------------------------------------------------------

    async def start(self, job: Job) -> dict[str, Any]:
        """Start (or restart) planning a feature: from the UI's Start button."""
        p = job.payload
        feature = await self.store.by_number(p["number"])
        if feature is None:
            return {"ignored": "no such feature"}
        if feature.state not in TERMINAL and feature.state != S.DRAFT:
            return {"ignored": f"already {feature.state}"}
        try:
            feature = await self.store.start(feature, actor=p.get("actor"))
        except TransitionConflict:
            return {"ignored": "started meanwhile"}
        feature = await self.advance(feature)
        return {"state": feature.state.value}

    async def cancel(self, job: Job) -> dict[str, Any]:
        p = job.payload
        feature = await self.store.by_number(p["number"])
        if feature is None or feature.state in TERMINAL:
            return {"ignored": "not an active feature"}
        actor = p.get("actor")
        feature = await self.store.transition(
            feature, S.CANCELLED, reason=f"cancelled by {actor}", actor=actor
        )
        return {"state": feature.state.value}

    async def retry(self, job: Job) -> dict[str, Any]:
        """Resume a feature blocked on a human where it stopped."""
        p = job.payload
        feature = await self.store.by_number(p["number"])
        if feature is None or feature.state != S.BLOCKED_HUMAN:
            return {"ignored": "not blocked"}
        actor = p.get("actor")
        feature = await self.store.resume(feature, actor=actor, reason=f"retried by {actor}")
        feature = await self.advance(feature)
        return {"state": feature.state.value}

    async def pause(self, job: Job) -> dict[str, Any]:
        """Stop new steps: no new agent runs or tasks. What runs finishes its current step."""
        p = job.payload
        feature = await self.store.by_number(p["number"])
        if feature is None or feature.state in TERMINAL or feature.state == S.DRAFT:
            return {"ignored": "not an active, running feature"}
        if feature.paused_at:
            return {"ignored": "already paused"}
        actor = p.get("actor")
        await self.store.set_paused(feature, paused=True, actor=actor)
        await self.notes.post(feature.repo, feature.number, f"Paused by {actor}.")
        return {"paused": True}

    async def resume(self, job: Job) -> dict[str, Any]:
        p = job.payload
        feature = await self.store.by_number(p["number"])
        if feature is None or not feature.paused_at:
            return {"ignored": "not paused"}
        actor = p.get("actor")
        feature = await self.store.set_paused(feature, paused=False, actor=actor)
        await self.notes.post(feature.repo, feature.number, f"Resumed by {actor}.")
        # Whatever the state needed while paused, keyed anew so it isn't taken for done.
        feature = await self.advance(feature, tick=f"resume-{job.id}")
        return {"paused": False, "state": feature.state.value}

    async def answer(self, job: Job) -> dict[str, Any]:
        """Someone answered the factory's question (the answer is already a note): go on
        from `needs_info` or `blocked_human`."""
        p = job.payload
        feature = await self.store.by_number(p["number"])
        actor = p.get("actor")
        if feature is None:
            return {"ignored": "no such feature"}
        if feature.state == S.NEEDS_INFO:
            feature = await self.store.transition(
                feature, S.TRIAGE, reason=f"answered by {actor}", actor=actor
            )
        elif feature.state == S.BLOCKED_HUMAN:
            feature = await self.store.resume(feature, actor=actor, reason=f"answered by {actor}")
        else:
            return {"ignored": f"not waiting for an answer ({feature.state})"}
        feature = await self.advance(feature)
        return {"state": feature.state.value}

    async def replan(self, job: Job) -> dict[str, Any]:
        """A new plan revision for a feature in delivery (§5.5). Tasks already merged stay;
        the decomposer gets the reason, the current plan and where each task is. Only
        while no task is in flight: a plan can't change under a coder or a review."""
        p = job.payload
        feature = await self.store.by_number(p["number"])
        if feature is not None and (refused := await self._refuse_in_flight(feature, "re-plan")):
            return refused
        if feature is not None and feature.blocked_from == S.VERIFYING:
            # Plan follow-ups after a failed verification: back to verifying, then on.
            feature = await self.store.resume(feature, actor=p.get("actor"),
                                              reason="follow-up tasks requested")  # fmt: skip
        if feature is None or feature.state not in (S.IN_DELIVERY, S.VERIFYING):
            return {"ignored": f"not in delivery ({feature.state if feature else 'untracked'})"}
        actor, reason = p.get("actor"), (p.get("reason") or "").strip()
        feature = await self.store.transition(
            feature, S.DECOMPOSING, reason=f"re-plan requested by {actor}", actor=actor,
            data={"replan": {"by": actor, "reason": reason}, "revision": None},
        )  # fmt: skip
        feature = await self.advance(feature)
        return {"state": feature.state.value}

    async def split(self, job: Job) -> dict[str, Any]:
        """`feature.split`: a stuck task is replaced by smaller ones in a new plan revision
        (a re-plan with the task to split; §5.5)."""
        assert self.tasks is not None
        p = job.payload
        feature = await self.store.by_number(p["number"])
        if feature is None or feature.state != S.IN_DELIVERY:
            return {"ignored": f"not in delivery ({feature.state if feature else 'untracked'})"}
        task = await self.tasks.get(feature.repo, feature.number, p["key"])
        if task is None or task.state != TaskState.BLOCKED_HUMAN:
            return {"ignored": f"{p['key']} isn't stuck ({task.state if task else 'no such task'})"}
        if refused := await self._refuse_in_flight(feature, f"split {task.key}"):
            return refused
        actor, note = p.get("actor"), (p.get("reason") or "").strip()
        why = task.data.get("blocked") or "it stopped and needs a person"
        reason = f"Split {task.key} ({task.title}): it got stuck. Why:\n\n{why}" + (
            f"\n\nFrom {actor}: {note}" if note else ""
        )
        feature = await self.store.transition(
            feature, S.DECOMPOSING, reason=f"split of {task.key} requested by {actor}",
            actor=actor, data={"replan": {"by": actor, "reason": reason, "split": task.key},
                               "revision": None},
        )  # fmt: skip
        feature = await self.advance(feature)
        return {"state": feature.state.value}

    async def in_flight(self, feature: Feature) -> list[Task]:
        """The feature's tasks a coder or a review is working on now."""
        if self.tasks is None:
            return []
        return [t for t in await self.tasks.for_feature(feature.repo, feature.number)
                if t.state in BUSY]  # fmt: skip

    async def _refuse_in_flight(self, feature: Feature, what: str) -> dict[str, Any] | None:
        busy = await self.in_flight(feature)
        if not busy:
            return None
        keys = ", ".join(f"{t.key} ({t.state.display})" for t in busy)
        await self.notes.post(
            feature.repo, feature.number,
            f"Can't {what} while tasks are in flight: {keys}. Ask again once they are merged "
            "or stopped.",
            kind="warning",
        )  # fmt: skip
        return {"ignored": f"tasks in flight: {keys}"}

    async def live_tasks(self, feature: Feature) -> list[LiveTask]:
        if self.tasks is None:
            return []
        return [
            LiveTask(key=t.key, state=t.state.value, pr=t.pr, shipped=t.state in DONE)
            for t in await self.tasks.for_feature(feature.repo, feature.number)
        ]

    async def spec_change(self, job: Job) -> dict[str, Any]:
        """A new spec version for a feature in delivery (§5.5): the writer amends the
        committed spec, then the plan follows. New tasks don't start meanwhile."""
        p = job.payload
        feature = await self.store.by_number(p["number"])
        if feature is None or feature.state != S.IN_DELIVERY:
            return {"ignored": f"not in delivery ({feature.state if feature else 'untracked'})"}
        if refused := await self._refuse_in_flight(feature, "change the spec"):
            return refused
        actor, reason = p.get("actor"), (p.get("reason") or "").strip()
        feature = await self.store.transition(
            feature, S.SPEC_DRAFTING, reason=f"spec change requested by {actor}", actor=actor,
            data={"spec_change": {"by": actor, "reason": reason}, "revision": None},
        )  # fmt: skip
        feature = await self.advance(feature)
        return {"state": feature.state.value}

    async def discussion(self, feature: Feature) -> list[dict[str, Any]]:
        """People's comments on the feature, in the shape the writer reads."""
        return [
            {"user": {"login": n.author or "someone", "type": "User"}, "body": n.body}
            for n in await self.notes.comments(feature.repo, feature.number)
        ]

    async def draft_spec(self, job: Job) -> dict[str, Any]:
        """`spec.draft`: have the writer draft the spec, then move on or ask a human."""
        assert self.writer is not None and self.drafts is not None, "no spec writer configured"
        p = job.payload
        feature = await self.store.get(p["repo"], p["number"])
        if feature is None or feature.state != S.SPEC_DRAFTING:
            return {"ignored": f"not drafting ({feature.state if feature else 'untracked'})"}

        # A retried job finds the draft its earlier attempt stored (and paid for).
        draft = await self.drafts.for_job(job.id)
        if draft is None:
            request = {
                "number": feature.number,
                "title": feature.title,
                "body": feature.description,
            }
            revision = await self._revision(feature)
            draft = await self.writer.write(
                job.id, feature.repo, request, await self.discussion(feature), revision=revision
            )
            feature = await self.store.add_cost(feature, draft.cost_usd)

        info = {"id": draft.id, "version": draft.version, "path": draft.path}
        if draft.valid:
            tries = f"{draft.attempts} attempt{'s' if draft.attempts > 1 else ''}"
            what = "revised" if feature.data.get("revision") else "drafted"
            feature = await self.store.transition(
                feature,
                S.SPEC_REVIEW,
                reason=f"spec v{draft.version} {what} ({tries}, ${draft.cost_usd:.2f})",
                data={"spec_draft": info, "revision": None},
            )
        else:
            await self._report_invalid_draft(feature, draft)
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

    async def draft_plan(self, job: Job) -> dict[str, Any]:
        """`plan.draft`: have the decomposer split the merged spec into tasks."""
        assert self.decomposer is not None and self.plan_drafts is not None
        p = job.payload
        feature = await self.store.get(p["repo"], p["number"])
        if feature is None or feature.state != S.DECOMPOSING:
            return {"ignored": f"not decomposing ({feature.state if feature else 'untracked'})"}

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
                guidance=(feature.data.get("replan") or {}).get("reason") or None,
                live=await self.live_tasks(feature),
                split=(feature.data.get("replan") or {}).get("split"),
            )
            feature = await self.store.add_cost(feature, draft.cost_usd)
            # What the spec change was, for the plan review screen (§5.5).
            changes = await self.decomposer.spec_changes(
                feature.repo, spec_path=feature.data["spec_draft"]["path"],
                spec_sha=feature.data["spec_approved"]["merge_sha"],
            )  # fmt: skip
            feature = await self.store.merge_data(feature, {"spec_changes": {
                "revision": draft.revision, "items": [c.model_dump() for c in changes],
            }})  # fmt: skip

        info = {"id": draft.id, "revision": draft.revision, "path": draft.path}
        if draft.valid:
            tries = f"{draft.attempts} attempt{'s' if draft.attempts > 1 else ''}"
            what = "revised" if feature.data.get("revision") else "drafted"
            feature = await self.store.transition(
                feature,
                S.PLAN_REVIEW,
                reason=f"plan rev {draft.revision} {what} ({tries}, ${draft.cost_usd:.2f})",
                data={"plan_draft": info, "revision": None},
            )
        else:
            await self._report_invalid_plan(feature, draft)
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

    async def verify(self, job: Job) -> dict[str, Any]:
        """`feature.verify`: check every AC on main (§5.6). All met: done. Otherwise a
        person decides: verify again (Retry), or plan follow-up tasks."""
        assert self.verifier is not None and self.repos is not None, "no verifier configured"
        p = job.payload
        feature = await self.store.get(p["repo"], p["number"])
        if feature is None or feature.state != S.VERIFYING:
            return {"ignored": f"not verifying ({feature.state if feature else 'untracked'})"}

        # A retried job finds the verification its earlier attempt stored (and paid for).
        v = await self.verifier.store.for_job(job.id)
        if v is None:
            spec_path = feature.data["spec_draft"]["path"]
            found = await self.repos(feature.repo).file(spec_path, "main")
            if found is None:
                raise LookupError(f"F-{feature.number}: {spec_path} is not on main")
            v = await self.verifier.verify(
                job.id, feature.repo, feature=feature.number, spec_path=spec_path,
                spec_text=found[0], smoke_targets=await self._smoke_targets(feature),
            )  # fmt: skip
            feature = await self.store.add_cost(feature, v.cost_usd)

        info = {"id": v.id, "sha": v.sha, "passed": v.passed}
        if not v.passed and v.unrunnable:
            # Tests that couldn't run say nothing about the code: try again later, then ask
            # a person, but never plan follow-ups from them.
            names = ", ".join(r.id for r in v.unrunnable)
            retries = int(feature.data.get("verify_retries") or 0)
            if retries < VERIFY_RETRIES:
                feature = await self.store.merge_data(feature, {"verify_retries": retries + 1})
                await self.queue.enqueue(
                    "feature.verify", {"repo": feature.repo, "number": feature.number},
                    key=f"feature.verify:{feature.repo}#{feature.number}:"
                    f"{feature.updated_at.isoformat()}:again-{retries + 1}",
                    delay=VERIFY_RETRY_DELAY, max_attempts=3,
                )  # fmt: skip
                await self.notes.post(
                    feature.repo, feature.number,
                    f"The tests of {names} couldn't run (exit code "
                    f"{v.unrunnable[0].exit_code}), so nothing is decided yet. Verifying again "
                    f"in {int(VERIFY_RETRY_DELAY.total_seconds() // 60)} minutes "
                    f"(retry {retries + 1} of {VERIFY_RETRIES}).",
                )  # fmt: skip
                return {"state": feature.state.value, "verification": v.id, "again": retries + 1}
            await self.notes.post(
                feature.repo, feature.number,
                render_report(v) + f"\n\nThe tests of {names} couldn't run, "
                f"{VERIFY_RETRIES + 1} times. That is the sandbox or the setup (a failed "
                "install, no network, a test runner error), not the code, so no follow-ups "
                "are planned. Press **Retry** to verify again once it is fixed.",
                kind="warning",
            )  # fmt: skip
            feature = await self.store.transition(
                feature, S.BLOCKED_HUMAN, reason=f"verification: the tests of {names} couldn't run",
                data={"blocked_from": S.VERIFYING.value, "verification": info,
                      "verify_retries": 0},
            )  # fmt: skip
            return {"state": feature.state.value, "verification": v.id, "passed": False}
        if v.passed:
            await self.notes.post(feature.repo, feature.number, render_report(v), kind="success")
            judged = sum(r.status == "judged" for r in v.report)
            feature = await self.store.transition(
                feature, S.DONE,
                reason=f"verified: all {len(v.report)} acceptance criteria met"
                + (f" ({judged} judged without tests)" if judged else ""),
                data={"verification": info, "verify_retries": 0},
            )  # fmt: skip
        elif why := await self._auto_followups(feature):
            # Follow-up tasks are planned without a person; the plan still goes to its gate.
            rounds = int(feature.data.get("followup_rounds") or 0) + 1
            await self.notes.post(
                feature.repo, feature.number,
                render_report(v) + f"\n\nPlanning follow-up tasks for what is missing ({why}). "
                "The plan comes to review like any other.",
                kind="warning",
            )  # fmt: skip
            feature = await self.store.transition(
                feature, S.DECOMPOSING,
                reason="verification: " + ", ".join(v.failing_ids())
                + " not met; planning follow-ups",
                data={"verification": info, "followup_rounds": rounds, "revision": None,
                      "verify_retries": 0,
                      "replan": {"by": None, "reason": followups(v), "auto": True}},
            )  # fmt: skip
            feature = await self.advance(feature)
        else:
            rounds = int(feature.data.get("followup_rounds") or 0)
            await self.notes.post(
                feature.repo, feature.number,
                render_report(v)
                + (f"\n\nThe factory already planned {rounds} round"
                   f"{'s' if rounds != 1 else ''} of follow-ups." if rounds else "")
                + "\n\nPress **Retry** to verify again (after a fix on main), or **Plan "
                "follow-ups** to add tasks for what is missing.",
                kind="warning",
            )  # fmt: skip
            feature = await self.store.transition(
                feature, S.BLOCKED_HUMAN,
                reason="verification: " + ", ".join(
                    [f"{r.id} {'tests fail' if r.status == 'failed' else 'not met'}"
                     for r in v.failing]
                    + [f"smoke check {s.id} fails in {s.env}" for s in v.failing_smoke]
                ),
                data={"blocked_from": S.VERIFYING.value, "verification": info,
                      "verify_retries": 0},
            )  # fmt: skip
        return {"state": feature.state.value, "verification": v.id, "passed": v.passed}

    # ---- review in the factory (§5.2, §6.1, §6.5) -------------------------------------

    def item(self, feature: Feature, doc: Doc) -> Item:
        return Item(repo=feature.repo, gate=doc.kind, feature=feature.number)

    async def current_draft(self, feature: Feature, doc: Doc) -> SpecDraft | PlanDraft | None:
        info = feature.data.get(doc.draft_key)
        if not info:
            return None
        store = self.drafts if doc is SPEC else self.plan_drafts
        assert store is not None
        return await store.get(info["id"])

    def page_url(self, feature: Feature, doc: Doc | None = None) -> str | None:
        if not self.ui_url:
            return None
        return f"{self.ui_url.rstrip('/')}/features/{feature.number}" + (
            f"/{doc.kind}" if doc else ""
        )

    async def critique(self, job: Job) -> dict[str, Any]:
        """`doc.critique`: the critic reviews the revision in `*_review` (§5.2). Blocking
        findings send it back to the writer, up to `limits.max_critic_rounds` times; then,
        or when it finds nothing blocking (or fails), the revision goes to people."""
        assert self.critic is not None and self.critiques is not None
        p = job.payload
        doc = DOCS[p["kind"]]
        feature = await self.store.get(p["repo"], p["number"])
        if feature is None or feature.state != doc.review:
            return {"ignored": f"not in {doc.kind} review"}
        draft = await self.current_draft(feature, doc)
        assert draft is not None
        found = await self.critiques.for_job(job.id)  # a retried job doesn't pay twice
        if found is None:
            found = await self._run_critic(job, feature, doc, draft)
            feature = await self.store.add_cost(feature, found.cost_usd)
        policy = await self.policy(feature.repo)
        if found.blocking and found.round <= policy.limits.max_critic_rounds:
            n = len(found.blocking)
            feature = await self.store.transition(
                feature, doc.drafting,
                reason=f"the {doc.kind} critic found {n} blocking problem{'s' if n > 1 else ''}"
                f" (round {found.round})",
                data={"critic_rounds": found.round,
                      "revision": {"from": draft.id, "kind": doc.kind, "critique": found.id}},
            )  # fmt: skip
        else:
            feature = await self._to_approval(feature, doc, found)
        feature = await self.advance(feature)
        return {"state": feature.state.value, "critique": found.id,
                "blocking": len(found.blocking), "cost_usd": float(found.cost_usd)}  # fmt: skip

    async def _run_critic(
        self, job: Job, feature: Feature, doc: Doc, draft: SpecDraft | PlanDraft
    ) -> Critique:
        assert self.critic is not None and self.critiques is not None
        writer_role = "spec_writer" if doc is SPEC else "decomposer"
        writer = (await self.ledger.last_backend(feature.repo, feature.number, writer_role)
                  if self.ledger else None)  # fmt: skip
        spec = ""
        if doc is PLAN and (spec_draft := await self.current_draft(feature, SPEC)):
            spec = spec_draft.markdown
        fields: dict[str, Any] = {
            "repo": feature.repo, "feature": feature.number, "kind": doc.kind,
            "draft_id": draft.id, "job_id": job.id,
            "round": feature.data.get("critic_rounds", 0) + 1, "writer_backend": writer,
        }  # fmt: skip
        try:
            out, backend, cost = await self.critic.review(
                doc.kind, feature.repo, number=feature.number, title=feature.title,
                request=feature.description, path=draft.path, document=draft.markdown,
                ref=draft.base_sha, spec=spec, writer_backend=writer,
            )  # fmt: skip
        except AgentError as exc:
            log.warning("F-%s %s critic failed: %s", feature.number, doc.kind, exc)
            cost = Decimal(str(exc.usage.cost_usd)) if exc.usage else Decimal(0)
            return await self.critiques.save(**fields, backend="", summary="", findings=[],
                                             cost_usd=cost, error=str(exc)[:1000])  # fmt: skip
        return await self.critiques.save(**fields, backend=backend.value, summary=out.summary,
                                         findings=out.findings, cost_usd=cost,
                                         error=None)  # fmt: skip

    async def _to_approval(
        self, feature: Feature, doc: Doc, critique: Critique | None = None
    ) -> Feature:
        """`*_review` → `*_approval`: the revision goes to the people the gate names, with
        what the critic found (if a critic ran)."""
        draft = await self.current_draft(feature, doc)
        assert draft is not None
        await self._reply_in_threads(feature, doc, draft)
        label = f"spec v{draft.version}" if doc is SPEC else f"plan rev {draft.revision}"  # type: ignore[union-attr]
        said, line = critic_lines(critique, doc.kind)
        feature = await self.store.transition(
            feature, doc.approval, reason=f"{label} ready for review ({said})",
            data={"critic_rounds": 0},
        )  # fmt: skip
        link = f"[review it]({self.page_url(feature, doc)})" if self.ui_url else "review it"
        await self.notes.post(
            feature.repo, feature.number,
            f"The {label} is ready for review: {link} on the **{doc.kind.capitalize()}** "
            f"screen.\n\n> {draft.summary}\n\n{line}Approve it, or comment and request "
            "changes to have it revised.",
            kind="question", marker=f"{doc.kind}-review:{feature.repo}:{draft.id}",
        )  # fmt: skip
        return feature

    async def _reply_in_threads(
        self, feature: Feature, doc: Doc, draft: SpecDraft | PlanDraft
    ) -> None:
        """The agent's reply in each thread it addressed, once per revision."""
        if not draft.replies or self.threads is None:
            return
        item = self.item(feature, doc)
        threads = {t.root.id: t for t in await self.threads.threads(item)}
        subject = content_hash(draft.markdown)
        for reply in draft.replies:
            thread = threads.get(reply.comment_id)
            if thread is None or any(
                r.author is None and r.revision == draft.id for r in thread.replies
            ):
                continue
            await self.threads.comment(
                item, reply.reply, subject=subject, author=None, revision=draft.id,
                parent=thread.root.id,
            )  # fmt: skip

    async def gate_check(self, job: Job) -> dict[str, Any]:
        """`gate.check`: evaluate the spec or plan gate on the current revision. Changes
        requested send it back to the agent; a passing gate commits it (§6.1)."""
        assert self.gatekeeper is not None
        p = job.payload
        feature = await self.store.get(p["repo"], p["number"])
        doc = next((d for d in DOCS.values() if feature and feature.state == d.approval), None)
        if feature is None or doc is None:
            return {"ignored": f"not waiting for approval ({feature.state if feature else '-'})"}
        draft = await self.current_draft(feature, doc)
        assert draft is not None
        verdict, policy = await self.verdict(feature, doc, draft)
        subject = content_hash(draft.markdown)
        feature = await self.store.merge_data(
            feature, {"gate": {"kind": doc.kind, "subject": subject, "draft": draft.id,
                               "approved": verdict.approved, "title": verdict.title(),
                               "summary": verdict.summary()}},
        )  # fmt: skip
        result: dict[str, Any] = {
            "approved": verdict.approved, "waiting": [r.label for r in verdict.waiting],
        }  # fmt: skip
        if verdict.changes_requested:
            return result | await self._revise(feature, doc, draft, verdict, policy)
        if not verdict.approved:
            return result | {"state": feature.state.value}
        return result | await self._commit(feature, doc, draft, verdict)

    async def verdict(
        self, feature: Feature, doc: Doc, draft: SpecDraft | PlanDraft
    ) -> tuple[Verdict, Any]:
        assert self.gatekeeper is not None
        if doc is SPEC:
            spec_markdown = draft.markdown
        else:
            spec_draft = await self.current_draft(feature, SPEC)
            spec_markdown = spec_draft.markdown if spec_draft else ""
        return await self.gatekeeper.doc_verdict(
            self.item(feature, doc), subject=content_hash(draft.markdown),
            feature_owner=feature.owner, author=feature.created_by,
            spec_markdown=spec_markdown, problems=[str(i) for i in draft.issues],
        )  # fmt: skip

    async def _revise(
        self, feature: Feature, doc: Doc, draft: SpecDraft | PlanDraft, verdict: Verdict,
        policy: Any,
    ) -> dict[str, Any]:  # fmt: skip
        who = ", ".join(verdict.changes_requested)
        rounds = feature.data.get("review_rounds", 0) + 1
        data: dict[str, Any] = {"review_rounds": rounds}
        if rounds > policy.limits.max_review_rounds:
            feature = await self.store.transition(
                feature, S.BLOCKED_HUMAN,
                reason=f"changes requested by {who}, past {rounds - 1} review rounds",
                data=data | {"blocked_from": doc.approval.value},
            )  # fmt: skip
            await self.notes.post(
                feature.repo, feature.number,
                f"The {doc.kind} has been through {rounds - 1} review rounds, the policy's "
                f"limit. Edit it yourself on the {doc.kind.capitalize()} screen and approve "
                "it, or cancel the feature. **Retry** allows one more automatic revision.",
                kind="question", marker=f"review-limit:{feature.repo}:{feature.number}:{rounds}",
            )  # fmt: skip
        else:
            feature = await self.store.transition(
                feature, doc.drafting,
                reason=f"changes requested by {who} (round {rounds})",
                data=data | {"revision": {"from": draft.id, "kind": doc.kind}},
            )  # fmt: skip
        feature = await self.advance(feature)
        return {"state": feature.state.value, "revision_round": rounds}

    async def _revision(self, feature: Feature) -> Revision | None:
        """What a revision must address: the change requests on the revision it starts
        from, and every open review thread (§6.5)."""
        info = feature.data.get("revision")
        if not info or "from" not in info:
            return None
        doc = DOCS[info.get("kind", "spec")]
        store = self.drafts if doc is SPEC else self.plan_drafts
        assert store is not None
        base = await store.get(info["from"])
        subject = content_hash(base.markdown)
        notes = []
        if self.gatekeeper is not None:
            for a in await self.gatekeeper.approvals.for_item(self.item(feature, doc)):
                if a.subject == subject and a.verdict == "request_changes" and a.body:
                    notes.append(ReviewNote(author=a.username, body=a.body))
        if info.get("critique") and self.critiques is not None:
            critique = await self.critiques.get(info["critique"])
            notes.append(ReviewNote(author=f"{doc.kind} critic (agent)", body=critique.notes()))
        if self.threads is not None:
            for t in await self.threads.open_threads(self.item(feature, doc)):
                said = [t.root, *t.replies]
                body = "\n\n".join(f"{c.author or 'agent'}: {c.body}" for c in said)
                notes.append(ReviewNote(author=t.root.author or "agent", body=body,
                                        comment_id=t.root.id, anchor=t.root.anchor))  # fmt: skip
        version = base.version if isinstance(base, SpecDraft) else base.revision
        return Revision(current=base.markdown, path=base.path, version=version, notes=notes)

    async def edit(self, job: Job) -> dict[str, Any]:
        """`spec.edit` / `plan.edit`: a person's edit becomes a new revision (§3.3). It is
        validated like an agent's; a failed `sf/validate` blocks approval."""
        p = job.payload
        doc = DOCS[p["kind"]]
        feature = await self.store.get(p["repo"], p["number"])
        if feature is None or feature.state != doc.approval:
            return {"ignored": f"not in {doc.kind} approval"}
        base = await self.current_draft(feature, doc)
        assert base is not None
        if base.id != p["base"]:
            return {"ignored": "edited from an older revision"}
        actor, markdown = p["actor"], p["markdown"].replace("\r\n", "\n").strip() + "\n"
        if markdown == base.markdown:
            return {"ignored": "nothing changed"}
        if doc is SPEC:
            assert self.writer is not None and self.drafts is not None
            assert isinstance(base, SpecDraft)
            issues, sha = await self.writer.check_edit(
                feature.repo, number=feature.number, path=base.path, version=base.version,
                markdown=markdown,
            )  # fmt: skip
            draft: SpecDraft | PlanDraft = await self.drafts.save(
                repo=feature.repo, number=feature.number, job_id=job.id, version=base.version,
                path=base.path, base_sha=sha, markdown=markdown, summary=f"Edited by {actor}.",
                valid=not issues, issues=issues, attempts=0, cost_usd=0, transcripts=[],
                author=actor,
            )  # fmt: skip
            info = {"id": draft.id, "version": base.version, "path": base.path}
        else:
            assert self.decomposer is not None and self.plan_drafts is not None
            assert isinstance(base, PlanDraft)
            policy = await self.policy(feature.repo)
            markdown, issues = await self.decomposer.check_edit(
                feature.repo, number=feature.number,
                spec_path=feature.data["spec_draft"]["path"],
                spec_sha=feature.data["spec_approved"]["merge_sha"],
                markdown=markdown, max_tasks=policy.limits.max_tasks_per_feature,
                live=await self.live_tasks(feature),
            )  # fmt: skip
            draft = await self.plan_drafts.save(
                repo=feature.repo, number=feature.number, job_id=job.id,
                revision=base.revision, path=base.path, spec_sha=base.spec_sha,
                base_sha=base.base_sha, markdown=markdown, summary=f"Edited by {actor}.",
                valid=not issues, issues=issues, attempts=0, cost_usd=0, transcripts=[],
                author=actor,
            )  # fmt: skip
            info = {"id": draft.id, "revision": base.revision, "path": base.path}
        feature = await self.store.merge_data(feature, {doc.draft_key: info})
        await self.notes.post(
            feature.repo, feature.number,
            f"{actor} edited the {doc.kind} (revision {draft.id})."
            + ("" if draft.valid else " It doesn't pass validation yet, so it can't be approved."),
            kind="info" if draft.valid else "warning",
        )  # fmt: skip
        await self.advance(feature, tick=f"edit-{draft.id}")
        return {"draft": draft.id, "valid": draft.valid}

    async def _commit(
        self, feature: Feature, doc: Doc, draft: SpecDraft | PlanDraft, verdict: Verdict
    ) -> dict[str, Any]:
        """Carry the approved revision into `main` through a PR SF merges at once (§6.1).
        The PR's branch is per version (spec) or revision (plan); a newer approved
        revision of the same one just moves the branch forward."""
        assert self.repos is not None and self.gatekeeper is not None
        repo = self.repos(feature.repo)
        subject = content_hash(draft.markdown)
        info = feature.data.get(doc.pr_key) or {}
        if info.get("subject") != subject:
            feature = await self._committing(feature, doc, "opening")
            if isinstance(draft, SpecDraft):
                n, label = draft.version, f"v{draft.version}"
                branch = f"sf/spec-{feature.number}" + (f"-v{n}" if n > 1 else "")
                title = draft.markdown.split("\n# ", 1)[-1].split("\n", 1)[0].strip()
            else:
                n, label = draft.revision, f"rev {draft.revision}"
                branch = f"sf/plan-{feature.number}" + (f"-r{n}" if n > 1 else "")
                title = feature.title
            main = await repo.branch_sha("main")
            assert main is not None, "the repo has no main branch"
            await repo.create_branch(branch, main)
            subject_line = f"{doc.kind.capitalize()} for F-{feature.number}: {title} ({label})"
            by = ", ".join(sorted({r.approved_by for r in verdict.requirements
                                   if r.approved_by})) or "?"  # fmt: skip
            await repo.put_file(
                draft.path, branch=branch, text=draft.markdown,
                message=f"{subject_line}\n\n{draft.summary}\n\nApproved in the factory by {by}.",
            )  # fmt: skip
            pr = await repo.find_pull(branch) or await repo.open_pull(
                head=branch, base="main", title=f"{doc.kind.capitalize()}: {title} "
                f"(F-{feature.number})",
                body=render_commit_pr_body(feature, doc.kind, label, draft.summary, by,
                                           self.page_url(feature, doc)),
            )  # fmt: skip
            info = {"number": pr["number"], "branch": branch, "url": pr.get("html_url", ""),
                    "subject": subject, "draft": draft.id}  # fmt: skip
            feature = await self.store.merge_data(feature, {doc.pr_key: info})
            feature = await self._committing(feature, doc, "validating", pr=pr["number"])
            await self._validate(feature.repo, pr["number"], pr["head"]["sha"])
        feature = await self._committing(feature, doc, "merging", pr=info["number"])
        result = await self._try_merge(feature, doc, draft, verdict)
        if waiting := result.get("waiting"):
            await self._committing(feature, doc, "waiting", pr=info["number"], reason=waiting)
        return result

    async def _committing(
        self, feature: Feature, doc: Doc, step: str, *, pr: int | None = None,
        reason: str | None = None,
    ) -> Feature:  # fmt: skip
        """Where the commit of an approved revision is, for the screens' step line (7.1).
        `since` is kept from the first step; `_approved` clears it all."""
        was = feature.data.get("committing") or {}
        since = was.get("since") if was.get("doc") == doc.kind else None
        info = {"doc": doc.kind, "step": step, "pr": pr, "reason": reason,
                "since": since or datetime.now(UTC).isoformat()}  # fmt: skip
        return await self.store.merge_data(feature, {"committing": info})

    async def _try_merge(
        self, feature: Feature, doc: Doc, draft: SpecDraft | PlanDraft, verdict: Verdict
    ) -> dict[str, Any]:
        assert self.repos is not None and self.gatekeeper is not None
        repo = self.repos(feature.repo)
        info = feature.data[doc.pr_key]
        pr = await repo.pull(info["number"])
        if pr.get("state") != "open":
            return {"state": feature.state.value, "waiting": "the commit PR is closed"}
        # Merge only exactly what people approved: someone may have pushed to the branch.
        found = await repo.file(draft.path, pr["head"]["sha"])
        if found is None or content_hash(found[0]) != info["subject"]:
            await repo.put_file(draft.path, branch=info["branch"], text=draft.markdown,
                                message="Restore the approved revision")  # fmt: skip
            return {"state": feature.state.value, "waiting": "the branch changed: restored"}
        outcome = await self.gatekeeper.merge(
            feature.repo, pr, verdict, kind=doc.kind, feature=feature.number,
            url=self.page_url(feature, doc),
        )  # fmt: skip
        if not outcome.merged:
            await self.store.merge_data(
                feature, {doc.pr_key: info | {"merge": outcome.blocked or outcome.error}}
            )
            return {"state": feature.state.value, "waiting": outcome.blocked or outcome.error}
        return await self._approved(feature, doc, draft, verdict, pr, outcome.merge_sha)

    async def _approved(
        self, feature: Feature, doc: Doc, draft: SpecDraft | PlanDraft, verdict: Verdict,
        pr: dict[str, Any], merge_sha: str | None,
    ) -> dict[str, Any]:  # fmt: skip
        approvers = sorted({r.approved_by for r in verdict.requirements if r.approved_by})
        approved = {"pr": pr["number"], "head_sha": pr["head"]["sha"], "merge_sha": merge_sha,
                    "approvers": approvers, "subject": content_hash(draft.markdown),
                    "draft": draft.id}  # fmt: skip
        by = ", ".join(approvers) or "?"
        if isinstance(draft, SpecDraft):
            feature = await self.store.set_spec_version(feature, draft.version)
            feature = await self.store.transition(
                feature, S.DECOMPOSING,
                reason=f"spec v{draft.version} approved by {by} and committed (#{pr['number']})",
                data={"spec_approved": approved, "review_rounds": 0, "gate": None,
                      "committing": None},
            )  # fmt: skip
            await self.notes.post(
                feature.repo, feature.number,
                f"Spec v{draft.version} is approved by {by} and committed. Next: the "
                "decomposer splits it into tasks, for review on the **Plan** screen.",
                kind="success", marker=f"spec-merged:{feature.repo}:{pr['number']}:{draft.id}",
            )  # fmt: skip
        else:
            feature = await self.store.set_plan_revision(feature, draft.revision)
            feature = await self.store.transition(
                feature, S.IN_DELIVERY,
                reason=f"plan rev {draft.revision} approved by {by} and committed "
                f"(#{pr['number']})",
                data={"plan_approved": approved | {"revision": draft.revision},
                      "review_rounds": 0, "gate": None, "replan": None, "committing": None},
            )  # fmt: skip
        await self.advance(feature)
        return {"state": feature.state.value, "approvers": approvers, "merged": merge_sha}

    async def pr_review(self, job: Job) -> dict[str, Any]:
        """`pr.review` on a spec or plan commit PR (its CI finished, or it changed): try
        the merge again."""
        p = job.payload
        found = await self.store.by_doc_pr(p["repo"], p["number"])
        if found is None:
            return {"ignored": "not a spec or plan PR"}
        feature, _ = found
        return await self.gate_check(job.model_copy(
            update={"payload": {"repo": feature.repo, "number": feature.number}}
        ))  # fmt: skip

    async def pr_closed(self, job: Job) -> dict[str, Any]:
        """`pr.closed` on a commit PR. SF merges these itself, so a merge here is usually
        its own (already recorded). Closed unmerged: a person stopped the commit."""
        assert self.repos is not None
        p = job.payload
        found = await self.store.by_doc_pr(p["repo"], p["number"])
        if found is None:
            return {"ignored": "not a spec or plan PR"}
        feature, kind = found
        doc = DOCS[kind]
        if feature.state != doc.approval:
            return {"ignored": f"already {feature.state}"}
        if p.get("merged"):
            # Merged outside SF's merge path (by a person, after `sf/gate` went green):
            # accept it only if it carries exactly the approved revision.
            draft = await self.current_draft(feature, doc)
            assert draft is not None
            verdict, _ = await self.verdict(feature, doc, draft)
            pr = await self.repos(feature.repo).pull(p["number"])
            merged = await self.repos(feature.repo).file(draft.path, pr["head"]["sha"])
            if (
                verdict.approved
                and merged
                and content_hash(merged[0]) == content_hash(draft.markdown)
            ):
                return await self._approved(
                    feature, doc, draft, verdict, pr, pr.get("merge_commit_sha")
                )
            feature = await self.store.transition(
                feature, S.BLOCKED_HUMAN,
                reason=f"{kind} PR #{p['number']} merged without the factory's approval",
                data={"blocked_from": doc.approval.value},
            )  # fmt: skip
            return {"state": feature.state.value}
        feature = await self.store.merge_data(feature, {doc.pr_key: None})
        feature = await self.store.transition(
            feature, S.BLOCKED_HUMAN,
            reason=f"{kind} commit PR #{p['number']} was closed",
            data={"blocked_from": doc.approval.value},
        )  # fmt: skip
        await self.notes.post(
            feature.repo, feature.number,
            f"Someone closed the PR that commits the {kind} (#{p['number']}). **Retry** "
            "opens a new one; cancel the feature to drop it.",
            kind="question",
        )  # fmt: skip
        return {"state": feature.state.value}

    async def apply_plan(self, job: Job) -> dict[str, Any]:
        """`plan.apply`: create (or update) the feature's tasks from the merged plan."""
        assert self.repos is not None and self.tasks is not None
        p = job.payload
        feature = await self.store.get(p["repo"], p["number"])
        if feature is None or feature.state != S.IN_DELIVERY:
            return {"ignored": f"not in delivery ({feature.state if feature else 'untracked'})"}
        approved = feature.data["plan_approved"]
        if feature.data.get("tasks_applied") == approved["revision"]:
            return {"ignored": f"plan rev {approved['revision']} already applied"}
        path = feature.data["plan_draft"]["path"]
        plan_file = await self.repos(feature.repo).file(path, approved["merge_sha"])
        if plan_file is None:
            raise LookupError(f"F-{feature.number}: the merged plan is missing")
        plan = parse_plan(plan_file[0])
        tasks = await PlanApplier(self.tasks).apply(feature.repo, feature.number, plan)
        for t in tasks:
            if t.state is TaskState.CANCELLED and t.pr:  # closing a closed PR does nothing
                await self.repos(feature.repo).close_pull(
                    t.pr, f"{t.ref} was cancelled by plan rev {plan.revision}."
                )
        feature = await self.store.merge_data(feature, {"tasks_applied": plan.revision})
        by_key = {t.key: t for t in tasks}
        rows = "\n".join(
            f"| {t.key} | {t.title} | {', '.join(t.depends_on) or '—'} | "
            f"{by_key[t.key].state.display} |"
            for t in plan.active_tasks
            if t.key in by_key
        )
        await self.notes.post(
            feature.repo,
            feature.number,
            f"Plan rev {plan.revision} is approved and merged (PR #{approved['pr']}). Its "
            "tasks:\n\n| Key | Task | Depends on | State |\n|---|---|---|---|\n"
            f"{rows}\n\nReady tasks start automatically; each one arrives as a PR to review.",
            kind="success",
            marker=f"tasks:{feature.repo}:{feature.number}:{plan.revision}",
        )
        await self.advance(feature)  # schedules the ready tasks
        return {"state": feature.state.value, "tasks": sorted(by_key)}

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
        """Do what the current state needs.

        Jobs are keyed by the time the state was entered, so repeating `advance` adds
        nothing. A reconciler `tick` makes the recurring ones (approvals) run again. A paused
        feature gets nothing new; resuming advances it again.
        """
        if feature.paused_at:
            return feature
        if feature.state == S.TRIAGE:
            # Triage (clarity check, `needs_info`) is roadmap 1.5; until then every
            # feature goes straight to drafting.
            feature = await self.store.transition(
                feature, S.SPEC_DRAFTING, reason="triage skipped (not built yet)"
            )
        if feature.state in (S.SPEC_DRAFTING, S.DECOMPOSING, S.VERIFYING) and (
            held := await self.daily_hold(feature.repo)
        ):
            # The job is keyed by the state's entry, so a later advance (the reconciler's,
            # tomorrow) still queues it.
            log.info("feature #%s waits: %s", feature.number, held)
            return feature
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
        for doc in (SPEC, PLAN):
            if feature.state == doc.review and self.gatekeeper is not None:
                if self.critic is not None:
                    info = feature.data.get(doc.draft_key) or {}
                    await self._enqueue("doc.critique", feature, payload={"kind": doc.kind},
                                        suffix=f"{doc.kind}-{info.get('id')}:"
                                        f"{feature.updated_at.isoformat()}")  # fmt: skip
                else:
                    feature = await self._to_approval(feature, doc)
            if feature.state == doc.approval and self.gatekeeper is not None:
                # The gate runs on every new revision, approval and change request; the
                # reconciler's tick re-runs it (a commit PR waiting on CI, a policy change).
                info = feature.data.get(doc.draft_key) or {}
                when = tick or f"{info.get('id')}:{feature.updated_at.isoformat()}"
                await self.queue.enqueue(
                    "gate.check", {"repo": feature.repo, "number": feature.number},
                    key=f"gate.check:{feature.repo}#{feature.number}:{when}",
                )  # fmt: skip
        if feature.state == S.DECOMPOSING and self.decomposer is not None:
            await self._enqueue("plan.draft", feature, max_attempts=SPEC_DRAFT_ATTEMPTS)
        if feature.state == S.VERIFYING and self.verifier is not None:
            await self._enqueue("feature.verify", feature, max_attempts=3)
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
        return feature

    async def _enqueue(
        self,
        kind: str,
        feature: Feature,
        *,
        suffix: str | None = None,
        max_attempts: int = 5,
        payload: dict[str, Any] | None = None,
    ) -> None:
        """A job for the state the feature is in, once per entry into that state."""
        when = suffix or feature.updated_at.isoformat()
        job_id = await self.queue.enqueue(
            kind,
            {"repo": feature.repo, "number": feature.number, **(payload or {})},
            key=f"{kind}:{feature.repo}#{feature.number}:{when}",
            max_attempts=max_attempts,
        )
        if job_id:
            log.info("feature #%s: %s job %s", feature.number, kind, job_id)

    # ---- helpers ---------------------------------------------------------------------

    async def _report_invalid_draft(self, feature: Feature, draft: SpecDraft) -> None:
        if draft.open_questions_only:
            questions = parse_open_questions(draft.markdown)
            head = (
                "The spec writer needs answers before it can finish the spec:\n\n"
                f"{questions}\n\nAnswer below, or edit the feature's description and press "
                "**Retry**."
            )
            kind = "question"
        else:
            found = "\n".join(
                f"- `{i.code}`{f' ({i.ref})' if i.ref else ''}: {i.message}" for i in draft.issues
            )
            head = (
                f"The spec writer couldn't produce a valid spec in {draft.attempts} attempts. "
                f"Problems in the last draft:\n\n{found}\n\n"
                "Clarify the description if it's ambiguous, then press **Retry**."
            )
            kind = "warning"
        await self.notes.post(
            feature.repo,
            feature.number,
            head,
            kind=kind,
            details=("Last draft", f"~~~~markdown\n{draft.markdown}~~~~"),
            marker=f"spec-draft-invalid:{draft.id}",
        )

    async def _validate(self, repo: str, pr: int, sha: str) -> None:
        await self.queue.enqueue(
            "pr.validate",
            {"repo": repo, "number": pr, "head_sha": sha},
            key=f"pr.validate:{repo}#{pr}:{sha}",
        )

    async def daily_hold(self, repo: str) -> str | None:
        """Why the repo may start no new agent work today (its daily budget), or None."""
        if self.ledger is None:
            return None
        policy = await self.policy(repo)
        return await self.ledger.over_daily_budget(repo, policy.limits.budget_usd_per_day)

    async def _smoke_targets(self, feature: Feature) -> list[SmokeTarget]:
        """The environments the feature's tasks deployed to, and how smoke checks reach
        each: the repo's `.factory/config.yaml`, else the deployment's URL."""
        if self.tasks is None or self.repos is None:
            return []
        deploys = [
            {env: EnvDeploy.model_validate(d) for env, d in t.data.get("deploy", {}).items()}
            for t in await self.tasks.for_feature(feature.repo, feature.number)
            if t.state != TaskState.CANCELLED
        ]
        if not any(deploys):
            return []
        found = await self.repos(feature.repo).file(CONFIG_PATH, "main")
        try:
            config = FactoryConfig.from_yaml(found[0]) if found else None
        except Exception as exc:  # broken YAML or settings: say so on each environment
            return targets(deploys, None, config_error=str(exc).splitlines()[0][:200])
        return targets(deploys, config)

    async def _auto_followups(self, feature: Feature) -> str | None:
        """Whether a failed verification plans follow-ups by itself: how many rounds it
        has had, against `limits.max_followup_rounds`, and money left in its budget."""
        if self.decomposer is None:
            return None
        policy = await self.policy(feature.repo)
        allowed = policy.limits.max_followup_rounds
        rounds = int(feature.data.get("followup_rounds") or 0)
        if rounds >= allowed:
            return None
        if feature.cost_usd >= Decimal(str(policy.limits.budget_usd_per_feature)):
            return None
        return f"round {rounds + 1} of {allowed}"

    async def policy(self, repo_name: str) -> Any:
        assert self.repos is not None
        found = await self.repos(repo_name).file(POLICY_PATH, "main")
        return load_policy(found[0] if found else None)

    async def _report_invalid_plan(self, feature: Feature, draft: PlanDraft) -> None:
        found = "\n".join(
            f"- `{i.code}`{f' ({i.ref})' if i.ref else ''}: {i.message}" for i in draft.issues
        )
        await self.notes.post(
            feature.repo,
            feature.number,
            f"The decomposer couldn't produce a valid plan in {draft.attempts} attempts. "
            f"Problems in the last plan:\n\n{found}\n\nIf the spec is the problem, it needs a "
            "new spec version; otherwise press **Retry**.",
            kind="warning",
            details=("Last plan", f"~~~~markdown\n{draft.markdown}~~~~"),
            marker=f"plan-draft-invalid:{draft.id}",
        )


def parse_open_questions(markdown: str) -> str:
    """The body of a draft's `## Open questions` section, for asking a human."""
    match = re.search(r"^## Open questions[^\n]*\n(.*?)(?=^## |\Z)", markdown, re.M | re.S)
    return match.group(1).strip() if match else "(see the draft below)"


def render_commit_pr_body(
    feature: Feature, kind: str, label: str, summary: str, by: str, url: str | None
) -> str:
    """The body of the PR that commits an approved spec or plan."""
    where = f"[F-{feature.number}]({url})" if url else f"F-{feature.number}"
    return (
        f"{kind.capitalize()} {label} for {where}: {feature.title}\n\n> {summary}\n\n"
        f"Approved in the factory by {by}. This PR only carries the approved revision into "
        "`main`: SF merges it once CI passes, pinned to this exact content. Review and "
        "discuss it in the factory, not here.\n\n"
        f"<!-- sf:artifact {kind}-commit feature={feature.number} -->"
    )
