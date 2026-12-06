"""Who must approve a PR, and whether they have (ARCHITECTURE.md §6.2-6.3).

Pure logic: the caller supplies the policy, the people behind each role, the PR's
reviews and a team-membership lookup. `sf/approvals` reports the result.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable
from typing import Any

from pydantic import BaseModel

from sf.models.common import Risk
from sf.models.policy import ApprovalGate, CodeGate, Policy, RoleRef
from sf.repo.codeowners import CodeOwners
from sf.repo.paths import allowed

IsMember = Callable[[str, str], Awaitable[bool]]
"""(login, "@user" or "@org/team") → whether the login is that member."""


class Requirement(BaseModel):
    role: str
    scope: str | None = None  # a package path, or "any" for tech_owners:any
    members: list[str]  # "@user" or "@org/team"
    approved_by: str | None = None

    @property
    def label(self) -> str:
        return f"{self.role} ({self.scope})" if self.scope else self.role


class Verdict(BaseModel):
    requirements: list[Requirement]
    approvers: list[str]  # valid approvals on the head commit
    changes_requested: list[str]  # people whose latest review requests changes
    notes: list[str] = []  # why the gate needs what it needs (e.g. why a human must review)

    @property
    def approved(self) -> bool:
        return (
            bool(self.requirements)
            and all(r.approved_by for r in self.requirements)
            and not self.changes_requested
        )

    def title(self) -> str:
        if self.approved:
            return "Approved"
        if self.changes_requested:
            return f"Changes requested by {', '.join('@' + u for u in self.changes_requested)}"
        waiting = [r for r in self.requirements if not r.approved_by]
        return f"Waiting for {len(waiting)} of {len(self.requirements)} approvals"

    def summary(self) -> str:
        parts = []
        for r in self.requirements:
            if r.approved_by:
                who = r.approved_by if "/" in r.approved_by else f"@{r.approved_by}"
                parts.append(f"{r.label} ✅ {who}")
            else:
                parts.append(f"{r.label} ⏳ {' '.join(r.members) or '(nobody: fix the policy)'}")
        text = "Waiting for: " + " · ".join(parts) if not self.approved else " · ".join(parts)
        if self.notes:
            text += "\n\n" + "\n".join(f"- {n}" for n in self.notes)
        if self.changes_requested:
            text += "\n\nChanges requested by " + ", ".join(f"@{u}" for u in self.changes_requested)
        text += "\n\nOnly approvals of the latest commit count."
        return text


# Fixed rule (§6.4): config can't take these out of human review.
ALWAYS_HUMAN = (".github/workflows/**", ".factory/**")


def code_review_reasons(gate: CodeGate, files: list[dict[str, Any]]) -> list[str]:
    """Why a task PR needs human review besides the reviewer agent ([] if it doesn't).

    `files` are the PR's files from the API. Conditions about the feature (risk,
    labels) belong to the spec gate and don't apply here.
    """
    paths = [f["filename"] for f in files] + [
        f["previous_filename"] for f in files if f.get("previous_filename")
    ]
    reasons = []
    fixed = sorted(p for p in paths if allowed(p, ALWAYS_HUMAN))
    if fixed:
        reasons.append(f"changes {', '.join(f'`{p}`' for p in fixed)}, which always needs a human")
    for cond in gate.human_required_if:
        ((key, value),) = cond.items()
        if key == "touches_paths":
            hit = sorted(p for p in paths if allowed(p, value) and p not in fixed)
            if hit:
                reasons.append(f"touches {', '.join(f'`{p}`' for p in hit)}")
        elif key == "diff_lines_gt":
            size = sum(f.get("additions", 0) + f.get("deletions", 0) for f in files)
            if size > value:
                reasons.append(f"changes {size} lines (more than {value})")
    return reasons


def gate_roles(gate: ApprovalGate, risk: Risk) -> list[RoleRef]:
    if risk == Risk.LOW and gate.low_risk_require is not None:
        return gate.low_risk_require
    return gate.require


def requirements(
    policy: Policy,
    roles: list[RoleRef],
    *,
    feature_owners: list[str],
    packages: list[str],
    codeowners: CodeOwners,
) -> list[Requirement]:
    """Resolve a gate's roles to the people who can fill them."""
    out: list[Requirement] = []
    admins = list(policy.roles.factory_admins)
    for ref in roles:
        if ref.role == "feature_owner":
            out.append(Requirement(role=ref.role, members=[f"@{u}" for u in feature_owners]))
        elif ref.role == "tech_owners":
            # A package nobody owns falls to the factory admins, so the gate stays passable.
            owners = {p: codeowners.directory_owners(p) or admins for p in packages or ["."]}
            if ref.any_package:
                members = sorted({m for ms in owners.values() for m in ms})
                out.append(Requirement(role=ref.role, scope="any", members=members))
            else:
                for pkg, members in sorted(owners.items()):
                    out.append(Requirement(role=ref.role, scope=pkg, members=list(members)))
        else:
            members = list(getattr(policy.roles, ref.role))
            if members:  # an empty list means the role isn't used (§6.4)
                out.append(Requirement(role=ref.role, members=members))
    return out


def latest_reviews(reviews: Iterable[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Each reviewer's latest review that expresses a decision (comments don't)."""
    latest: dict[str, dict[str, Any]] = {}
    for review in reviews:
        user = (review.get("user") or {}).get("login")
        if not user or review.get("state") not in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
            continue
        latest[user] = review  # the API lists reviews oldest first
    return latest


async def evaluate(
    reqs: list[Requirement],
    reviews: Iterable[dict[str, Any]],
    *,
    head_sha: str,
    solo_mode: bool,
    is_member: IsMember,
    excluded: Iterable[str] = (),
) -> Verdict:
    """Match approvals of `head_sha` to requirements.

    In solo mode one approval fills every requirement its author can fill. Otherwise
    each requirement needs a different person (a bipartite matching).
    """
    skip = {u.lower() for u in excluded}
    latest = {
        u: r for u, r in latest_reviews(reviews).items()
        if not u.endswith("[bot]") and u.lower() not in skip
    }  # fmt: skip
    approvers = sorted(
        u for u, r in latest.items() if r["state"] == "APPROVED" and r.get("commit_id") == head_sha
    )
    changes = sorted(u for u, r in latest.items() if r["state"] == "CHANGES_REQUESTED")

    can: dict[int, list[str]] = {}
    for i, req in enumerate(reqs):
        can[i] = [u for u in approvers if any([await is_member(u, m) for m in req.members])]

    result = [r.model_copy() for r in reqs]
    if solo_mode:
        for i, req in enumerate(result):
            req.approved_by = can[i][0] if can[i] else None
    else:
        owner: dict[str, int] = {}

        def assign(i: int, seen: set[str]) -> bool:
            for u in can[i]:
                if u in seen:
                    continue
                seen.add(u)
                if u not in owner or assign(owner[u], seen):
                    owner[u] = i
                    return True
            return False

        for i in range(len(result)):
            assign(i, set())
        for u, i in owner.items():
            result[i].approved_by = u
    return Verdict(requirements=result, approvers=approvers, changes_requested=changes)
