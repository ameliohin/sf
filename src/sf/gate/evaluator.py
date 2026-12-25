"""The gate evaluator (ARCHITECTURE.md §6.1-6.4): who must approve, and whether they have.

Pure logic: the caller supplies the policy, the approvals recorded in the factory, the
subject they must be pinned to (a revision's content hash, or a head commit SHA) and a
directory that resolves policy members to active factory users. Nothing here talks to
GitHub or the database, so every rule is tested directly.

It passes only when every required role has an approval **of the current subject** from
someone who fills it, nobody requested changes on that subject, and validation passed.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import datetime
from typing import Any, Literal, Protocol

from pydantic import BaseModel

from sf.models.common import Risk
from sf.models.policy import ApprovalGate, CodeGate, Policy, RoleRef
from sf.repo.paths import allowed

GateKind = Literal["spec", "plan", "code"]
AGENT = "sf:code_reviewer"
"""The member that stands for the reviewer agent's pass in a code gate."""

# Fixed rule (§6.4): config can't take these out of human review.
ALWAYS_HUMAN = (".github/workflows/**", ".factory/**")
FACTORY_FILES = (".factory/**",)  # the policy and config: `factory_admins` approve (§6.3)
FACTORY_ADMINS = "role:admins"
"""A member every directory resolves to the factory's admin users: who approves a policy
change when the policy's own `factory_admins` match nobody (a template's placeholder)."""


class Directory(Protocol):
    async def members(self, member: str) -> set[str]:
        """The active factory usernames a policy member stands for: a user, `team:<name>`
        or a linked `@login`. Unknown or disabled members resolve to nobody."""
        ...


class Approval(BaseModel):
    """One record of the append-only approvals log."""

    username: str
    verdict: Literal["approve", "request_changes", "withdraw"]
    subject: str  # content hash (spec, plan) or head commit SHA (code)
    created_at: datetime | None = None
    body: str = ""


class Requirement(BaseModel):
    role: str
    scope: str | None = None  # a package path, or "any" for tech_owners:any
    members: list[str]  # policy members, as written in the policy
    people: list[str] = []  # the active users they resolve to
    approved_by: str | None = None

    @property
    def label(self) -> str:
        return f"{self.role} ({self.scope})" if self.scope else self.role


class Verdict(BaseModel):
    requirements: list[Requirement]
    approvers: list[str]  # valid approvals of the current subject
    changes_requested: list[str]  # people whose latest word on this subject is "changes"
    problems: list[str] = []  # validation failures: they block, and no approval overrules them
    notes: list[str] = []  # why the gate needs what it needs

    @property
    def approved(self) -> bool:
        return (
            bool(self.requirements)
            and all(r.approved_by for r in self.requirements)
            and not self.changes_requested
            and not self.problems
        )

    @property
    def waiting(self) -> list[Requirement]:
        return [r for r in self.requirements if not r.approved_by]

    def title(self) -> str:
        if self.approved:
            return "Approved"
        if self.problems:
            return f"Blocked: {len(self.problems)} validation problem(s)"
        if self.changes_requested:
            return f"Changes requested by {', '.join(self.changes_requested)}"
        return f"Waiting for {len(self.waiting)} of {len(self.requirements)} approvals"

    def summary(self) -> str:
        """Markdown, as on the review screens and in the `sf/gate` check."""
        parts = []
        for r in self.requirements:
            if r.approved_by:
                parts.append(f"{r.label} ✅ {_who(r.approved_by)}")
            else:
                parts.append(f"{r.label} ⏳ {', '.join(r.people) or '(nobody: fix the policy)'}")
        text = ("Waiting for: " if not self.approved else "") + " · ".join(parts)
        if self.problems:
            text += "\n\nValidation failed (no approval overrules it):\n" + "\n".join(
                f"- {p}" for p in self.problems
            )
        if self.notes:
            text += "\n\n" + "\n".join(f"- {n}" for n in self.notes)
        if self.changes_requested:
            text += "\n\nChanges requested by " + ", ".join(self.changes_requested)
        return text


def _who(username: str) -> str:
    return "the code reviewer" if username == AGENT else username


def gate_roles(gate: ApprovalGate, risk: Risk) -> list[RoleRef]:
    if risk == Risk.LOW and gate.low_risk_require is not None:
        return gate.low_risk_require
    return gate.require


OwnersOf = Callable[[str], list[str]]
"""package path → policy members: CODEOWNERS, for policies that predate `owners`."""


def package_owners(policy: Policy, package: str, fallback: OwnersOf | None = None) -> list[str]:
    """The policy members owning a package path: the last matching `owners` glob.
    `fallback` applies only when the policy names no owners at all."""
    if not policy.owners:
        return fallback(package) if fallback else []
    found: list[str] = []
    for glob, members in policy.owners.items():
        if _covers(glob, package):
            found = members
    return found


def _covers(glob: str, package: str) -> bool:
    """Whether a glob matches a package directory: the path itself, or files in it."""
    glob = glob.strip().strip("/") or "**"
    if glob in ("*", "**"):
        return True
    return allowed(package, [glob]) or allowed(f"{package}/x", [glob])


def requirements(
    policy: Policy,
    roles: list[RoleRef],
    *,
    feature_owner: str | None,
    packages: list[str],
    codeowners: OwnersOf | None = None,
) -> list[Requirement]:
    """Resolve a gate's roles to policy members (people come later, from the directory)."""
    out: list[Requirement] = []
    admins = list(policy.roles.factory_admins)
    for ref in roles:
        if ref.role == "feature_owner":
            # No owner (or one who left): the admins decide, so the gate stays passable.
            out.append(Requirement(role=ref.role, members=[feature_owner] if feature_owner
                                   else admins))  # fmt: skip
        elif ref.role == "tech_owners":
            # A package nobody owns falls to the factory admins.
            owners = {p: package_owners(policy, p, codeowners) or admins for p in packages or ["."]}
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


def code_review_reasons(gate: CodeGate, files: list[dict[str, Any]]) -> list[str]:
    """Why a code change needs a human besides the reviewer agent ([] if it doesn't).
    `files` are the PR's files: `filename`, optional `previous_filename`, line counts."""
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


def latest(approvals: Iterable[Approval], subject: str) -> dict[str, Approval]:
    """Each person's latest word on this subject (the log is oldest first)."""
    out: dict[str, Approval] = {}
    for a in approvals:
        if a.subject == subject:
            out[a.username] = a
    return {u: a for u, a in out.items() if a.verdict != "withdraw"}


async def evaluate(
    reqs: list[Requirement],
    approvals: Iterable[Approval],
    *,
    subject: str,
    solo_mode: bool,
    directory: Directory,
    excluded: Iterable[str] = (),
    last_resort: Iterable[str] = (),
    problems: Iterable[str] = (),
    notes: Iterable[str] = (),
) -> Verdict:
    """Match approvals of `subject` to requirements.

    In solo mode one approval fills every requirement its author can fill. Otherwise
    each requirement needs a different person (a bipartite matching). `excluded` people
    (the author) never count, except those also in `last_resort`: they may fill a
    requirement that nobody else can (the solo-mode self-approval rule), and the verdict
    says so in a note.
    """
    skip = set(excluded)
    spare = set(last_resort) & skip - {AGENT}
    words = {u: a for u, a in latest(approvals, subject).items() if u not in skip - spare}
    approvers = sorted(u for u, a in words.items() if a.verdict == "approve")
    changes = sorted(u for u, a in words.items() if a.verdict == "request_changes")

    result = [r.model_copy(deep=True) for r in reqs]
    can: dict[int, list[str]] = {}
    notes = list(notes)
    for i, req in enumerate(result):
        people: set[str] = set()
        for m in req.members:
            people |= {AGENT} if m == AGENT else await directory.members(m)
        allowed = people - (skip - {AGENT})  # who can still approve it
        if not allowed and people & spare:
            allowed = people & spare
            who = ", ".join(sorted(allowed))
            notes.append(f"Solo mode: {who} may approve their own change for {req.label}: "
                         "nobody else holds that role.")  # fmt: skip
        req.people = sorted(allowed)
        can[i] = [u for u in approvers if u in allowed]

    if solo_mode:
        for i, req in enumerate(result):
            req.approved_by = can[i][0] if can[i] else None
    else:
        holder: dict[str, int] = {}

        def assign(i: int, seen: set[str]) -> bool:
            for u in can[i]:
                if u in seen:
                    continue
                seen.add(u)
                if u not in holder or assign(holder[u], seen):
                    holder[u] = i
                    return True
            return False

        for i in range(len(result)):
            assign(i, set())
        for u, i in holder.items():
            result[i].approved_by = u
    return Verdict(
        requirements=result,
        approvers=[u for u in approvers if u != AGENT],
        changes_requested=[u for u in changes if u != AGENT],
        problems=list(problems),
        notes=notes,
    )
