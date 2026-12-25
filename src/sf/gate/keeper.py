"""The gate's side that touches the world (ARCHITECTURE.md §6.1): reads the policy from
`main`, turns the factory's approvals into a verdict, reports it as the `sf/gate` check,
and merges through the merge path, pinned to the SHA the gate passed on.

The policy and CODEOWNERS are always read from `main`, never from a PR: a change can't
loosen its own gate.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Sequence
from typing import Any, Literal

from pydantic import BaseModel

from sf.github.repo import Repo
from sf.models.common import Risk
from sf.models.policy import Policy
from sf.models.spec import SpecParseError, parse_spec
from sf.policy import POLICY_PATH, load_policy
from sf.repo.codeowners import LOCATIONS, CodeOwners
from sf.repo.paths import allowed

from .evaluator import (
    AGENT,
    FACTORY_ADMINS,
    FACTORY_FILES,
    Directory,
    GateKind,
    OwnersOf,
    Requirement,
    Verdict,
    code_review_reasons,
    evaluate,
    gate_roles,
    requirements,
)
from .store import ApprovalStore, Item, MergeLog

log = logging.getLogger(__name__)

CHECK_NAME = "sf/gate"
AgentReview = Literal["approved", "pending", "changes_requested", "exhausted", "none"]
"""The reviewer agent's state on a head commit; `none`: no reviewer agent applies."""

Guard = Callable[[str], Awaitable[str | None]]
"""repo → why SF must not merge into it right now (a foreign commit on main, a missing
ruleset), or None (§6.6)."""


class MergeOutcome(BaseModel):
    merged: bool
    merge_sha: str | None = None
    error: str | None = None  # GitHub refused: checks pending, a newer push, a conflict
    blocked: str | None = None  # SF refused: the guard, or the gate didn't pass


class Gatekeeper:
    def __init__(
        self,
        repos: Callable[[str], Repo],
        approvals: ApprovalStore,
        merges: MergeLog,
        directory: Callable[[], Directory],
        guard: Guard | None = None,
    ) -> None:
        self.repos = repos
        self.approvals = approvals
        self.merges = merges
        self.directory = directory  # a fresh one per verdict: membership can change
        self.guard = guard

    async def policy(self, repo_name: str) -> tuple[Policy, OwnersOf | None]:
        """The policy on `main`, and CODEOWNERS as the owners while the policy has none."""
        repo = self.repos(repo_name)
        found = await repo.file(POLICY_PATH, "main")
        policy = load_policy(found[0] if found else None)
        if policy.owners:
            return policy, None
        for location in LOCATIONS:
            text = await repo.file(location, "main")
            if text is not None:
                codeowners = CodeOwners.parse(text[0], location)
                return policy, codeowners.directory_owners
        return policy, None

    async def doc_verdict(
        self,
        item: Item,
        *,
        subject: str,
        feature_owner: str | None,
        author: str | None,
        spec_markdown: str,
        problems: list[str],
    ) -> tuple[Verdict, Policy]:
        """The spec or plan gate (§6.2 gates 1-2) for one revision. Risk and packages come
        from the spec: the revision itself at the spec gate, the approved one at the plan
        gate. Fixed rule: spec and plan gates always need a human, so the agent never
        counts here."""
        policy, codeowners = await self.policy(item.repo)
        try:
            spec = parse_spec(spec_markdown)
            risk, packages = spec.front.risk, spec.front.packages
        except SpecParseError:
            risk, packages = Risk.HIGH, []  # unreadable: ask for the stricter gate
        gate = policy.gates.plan if item.gate == "plan" else policy.gates.spec
        reqs = requirements(policy, gate_roles(gate, risk), feature_owner=feature_owner,
                            packages=packages, codeowners=codeowners)  # fmt: skip
        excluded = [AGENT]
        if policy.forbid_self_approval and author:
            excluded.append(author)
        verdict = await evaluate(
            reqs, await self.approvals.for_item(item), subject=subject,
            solo_mode=policy.solo_mode, directory=self.directory(), excluded=excluded,
            last_resort=_self_ok(policy, author), problems=problems,
        )  # fmt: skip
        return verdict, policy

    async def code_verdict(
        self,
        item: Item,
        *,
        head_sha: str,
        feature_owner: str | None,
        author: str | None,
        packages: list[str],
        files: list[dict[str, Any]],
        agent: AgentReview,
        always_human: bool = False,
        human_reasons: Sequence[str] = (),
    ) -> tuple[Verdict, Policy]:
        """The code gate (§6.2 gate 3): the reviewer agent's pass on the head commit, plus
        the code gate's roles when the policy asks for a human, when the agent's findings
        weren't resolved within the review rounds, `always_human` (a PR a person
        opened: no spec or plan gate came before it), or any of `human_reasons` (such as a
        superseded criterion that can break an existing feature, §5.7). The author never
        approves their own change, unless solo mode lets them (see `_self_ok`)."""
        policy, codeowners = await self.policy(item.repo)
        notes = [f"A human must review: the change {r}."
                 for r in code_review_reasons(policy.gates.code, files)]  # fmt: skip
        if always_human:
            notes.append("A human must review: a person opened this pull request.")
        notes += [f"A human must review: {r}." for r in human_reasons]
        reqs: list[Requirement] = []
        if agent == "exhausted":
            notes.append(
                "A human must review: the code reviewer still requests changes after "
                f"{policy.limits.max_review_rounds} rounds."
            )
        elif agent != "none":
            approved_by = AGENT if agent == "approved" else None
            reqs.append(Requirement(role="code_reviewer", members=[AGENT], people=[AGENT],
                                    approved_by=approved_by))  # fmt: skip
        humans: list[Requirement] = []
        admins = await self._factory_admins(policy, files)
        if admins:  # `.factory/` isn't a package: its owners are the factory admins
            packages = [p for p in packages if p != ".factory" and not p.startswith(".factory/")]
        if notes or agent == "none":
            humans = requirements(policy, policy.gates.code.require, feature_owner=feature_owner,
                                  packages=packages, codeowners=codeowners)  # fmt: skip
        if admins:
            # The policy and config: `factory_admins` approve. A change to nothing else
            # needs only them, one that changes code too needs the code's owners as well.
            only = all(allowed(p, FACTORY_FILES) for p in _paths(files))
            humans = [admins] if only else [*humans, admins]
        verdict = await evaluate(
            humans, await self.approvals.for_item(item), subject=head_sha,
            solo_mode=policy.solo_mode, directory=self.directory(),
            excluded=[AGENT, *([author] if author else [])],
            last_resort=_self_ok(policy, author), notes=notes,
        )  # fmt: skip
        verdict.requirements = [*reqs, *verdict.requirements]
        return verdict, policy

    async def _factory_admins(
        self, policy: Policy, files: list[dict[str, Any]]
    ) -> Requirement | None:
        """The `factory_admins` requirement of a change to `.factory/`, judged by the
        policy on main (a change never approves itself). If its admins match nobody, the
        factory's admin users decide, so the change can still be approved."""
        if not any(allowed(p, FACTORY_FILES) for p in _paths(files)):
            return None
        members = list(policy.roles.factory_admins)
        directory = self.directory()
        if not [m for m in members if await directory.members(m)]:
            members = [FACTORY_ADMINS]
        return Requirement(role="factory_admins", members=members)

    async def report(
        self, repo_name: str, sha: str, verdict: Verdict, *, merged: bool = False,
        url: str | None = None,
    ) -> None:  # fmt: skip
        """The `sf/gate` check on a head commit: pending while waiting (never failed, so a
        PR isn't red for waiting on people), success once the gate passes. A merge the
        gate didn't allow (the ruleset missing) finishes as `neutral`."""
        conclusion = "success" if verdict.approved else ("neutral" if merged else None)
        title = verdict.title()
        if merged and not verdict.approved:
            title = f"Merged without the factory's approval ({title[0].lower()}{title[1:]})"
        summary = verdict.summary() + (f"\n\nReview it in the factory: {url}" if url else "")
        try:
            await self.repos(repo_name).report_check_run(
                name=CHECK_NAME, sha=sha, conclusion=conclusion, title=title, summary=summary
            )
        except Exception:  # the check mirrors the gate; it must never block it
            log.warning("couldn't report %s on %s", CHECK_NAME, sha[:7], exc_info=True)

    async def merge(
        self,
        repo_name: str,
        pr: dict[str, Any],
        verdict: Verdict,
        *,
        kind: GateKind | Literal["task", "pull"],
        feature: int | None = None,
        task_key: str | None = None,
        url: str | None = None,
    ) -> MergeOutcome:
        """The merge path (§6.1): the verdict must be for this head; `sf/gate` goes green on
        it; the merge is pinned to it; the merge log records it."""
        if not verdict.approved:
            return MergeOutcome(merged=False, blocked=verdict.title())
        if self.guard and (why := await self.guard(repo_name)):
            return MergeOutcome(merged=False, blocked=why)
        head = pr["head"]["sha"]
        await self.report(repo_name, head, verdict, url=url)
        merge_sha, error = await self.repos(repo_name).merge_at(pr["number"], head)
        if merge_sha is None:
            log.info("#%s: not merged yet: %s", pr["number"], error)
            return MergeOutcome(merged=False, error=error or "no merge commit")
        approvers = sorted({r.approved_by for r in verdict.requirements
                            if r.approved_by and r.approved_by != AGENT})  # fmt: skip
        await self.merges.record(
            repo_name, pr["number"], kind=str(kind), head_sha=head, merge_sha=merge_sha,
            approvers=approvers, gate=verdict.summary(), feature=feature, task_key=task_key,
        )  # fmt: skip
        log.info("#%s merged at %s as %s", pr["number"], head[:7], merge_sha[:7])
        return MergeOutcome(merged=True, merge_sha=merge_sha)


def _paths(files: list[dict[str, Any]]) -> list[str]:
    return [f["filename"] for f in files] + [
        f["previous_filename"] for f in files if f.get("previous_filename")
    ]


def _self_ok(policy: Policy, author: str | None) -> list[str]:
    """Solo mode's self-approval rule: the author may approve their own change for a
    role nobody else holds. With a second person in that role, they never may."""
    return [author] if policy.solo_mode and author else []
