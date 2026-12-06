"""The `sf/approvals` check run (ARCHITECTURE.md §6.3).

It resolves the gate's roles to people and passes only when every required role
has an approval of the latest commit. The policy and CODEOWNERS are read from the
base branch, never from the PR: a PR can't loosen its own gate.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Literal

from pydantic import BaseModel

from sf.github.errors import GitHubError
from sf.github.repo import Repo
from sf.models.common import Risk
from sf.models.policy import Policy
from sf.models.spec import SpecParseError, parse_spec
from sf.orchestrator.feature import Feature
from sf.policy import POLICY_PATH, load_policy
from sf.policy.approvals import (
    Requirement,
    Verdict,
    code_review_reasons,
    evaluate,
    gate_roles,
    requirements,
)
from sf.repo.codeowners import LOCATIONS, CodeOwners
from sf.workspace import RepoMirror

CHECK_NAME = "sf/approvals"
REVIEW_CHECK = "sf/review"  # the reviewer agent's verdict on a task PR's head commit

AgentReview = Literal["approved", "pending", "changes_requested", "exhausted"]


class SpecGate(BaseModel):
    policy: Policy
    verdict: Verdict
    reviews: list[dict[str, Any]]


def feature_owners(issue: dict[str, Any], feature: Feature) -> list[str]:
    """Assignees, else the author; a bot author (we opened the issue) falls back to
    whoever started the feature."""
    assignees = [a["login"] for a in issue.get("assignees") or [] if a.get("type") != "Bot"]
    if assignees:
        return assignees
    author = (issue.get("user") or {}).get("login", "")
    if author and not author.endswith("[bot]"):
        return [author]
    return [feature.started_by] if feature.started_by else []


class ApprovalsCheck:
    def __init__(self, repos: Callable[[str], Repo], mirrors: dict[str, RepoMirror]) -> None:
        self.repos = repos
        self.mirrors = mirrors

    async def base_policy(self, repo_name: str, base: str) -> tuple[Policy, CodeOwners]:
        mirror = self.mirrors[repo_name]
        await mirror.sync()
        policy = load_policy(await mirror.show(f"refs/heads/{base}", POLICY_PATH))
        for location in LOCATIONS:
            text = await mirror.show(f"refs/heads/{base}", location)
            if text is not None:
                return policy, CodeOwners.parse(text, location)
        return policy, CodeOwners([], None)

    async def spec_gate(
        self,
        repo_name: str,
        pr: dict[str, Any],
        feature: Feature,
        issue: dict[str, Any],
        kind: str = "spec",
    ) -> SpecGate:
        """The gate of a spec PR (`kind="spec"`) or a plan PR (`kind="plan"`).

        Risk and packages come from the spec: the PR's own version for a spec PR, the
        merged one on the base branch for a plan PR.
        """
        repo = self.repos(repo_name)
        sha = pr["head"]["sha"]
        policy, codeowners = await self.base_policy(repo_name, pr["base"]["ref"])
        path = feature.data["spec_draft"]["path"]
        ref = sha if kind == "spec" else f"refs/heads/{pr['base']['ref']}"
        text = await self.mirrors[repo_name].show(ref, path)
        try:
            spec = parse_spec(text or "")
            risk, packages = spec.front.risk, spec.front.packages
        except SpecParseError:
            risk, packages = Risk.HIGH, []  # unreadable: ask for the stricter gate
        reqs = requirements(
            policy,
            gate_roles(policy.gates.plan if kind == "plan" else policy.gates.spec, risk),
            feature_owners=feature_owners(issue, feature),
            packages=packages,
            codeowners=codeowners,
        )
        reviews = await repo.reviews(pr["number"])
        excluded = [pr["user"]["login"]]  # the PR's author (our App) never approves
        if policy.forbid_self_approval:
            excluded.append((issue.get("user") or {}).get("login", ""))
        verdict = await evaluate(
            reqs,
            reviews,
            head_sha=sha,
            solo_mode=policy.solo_mode,
            is_member=self._membership(repo),
            excluded=excluded,
        )
        return SpecGate(policy=policy, verdict=verdict, reviews=reviews)

    async def code_gate(
        self,
        repo_name: str,
        pr: dict[str, Any],
        feature: Feature,
        issue: dict[str, Any],
        *,
        packages: list[str],
        files: list[dict[str, Any]],
        agent: AgentReview,
    ) -> SpecGate:
        """The gate of a task PR (§6.2 gate 3): the reviewer agent's pass on the head
        commit, plus the code gate's roles when the policy asks for a human, or when
        the agent's findings weren't resolved within the review rounds."""
        repo = self.repos(repo_name)
        sha = pr["head"]["sha"]
        policy, codeowners = await self.base_policy(repo_name, pr["base"]["ref"])
        notes = [f"A human must review: the change {r}." for r in code_review_reasons(
            policy.gates.code, files)]  # fmt: skip
        reqs: list[Requirement] = []
        if agent == "exhausted":
            notes.append(
                "A human must review: the code reviewer still requests changes after "
                f"{policy.limits.max_review_rounds} rounds (see the `{REVIEW_CHECK}` check)."
            )
        else:
            reqs.append(Requirement(
                role="code_reviewer", members=[REVIEW_CHECK],
                approved_by=REVIEW_CHECK if agent == "approved" else None,
            ))  # fmt: skip
        humans = []
        if len(notes) > 0:
            humans = requirements(
                policy, policy.gates.code.require, feature_owners=feature_owners(issue, feature),
                packages=packages, codeowners=codeowners,
            )  # fmt: skip
        reviews = await repo.reviews(pr["number"])
        verdict = await evaluate(
            humans,
            reviews,
            head_sha=sha,
            solo_mode=policy.solo_mode,
            is_member=self._membership(repo),
            excluded=[pr["user"]["login"]],
        )
        verdict.requirements = [*reqs, *verdict.requirements]
        verdict.notes = notes
        return SpecGate(policy=policy, verdict=verdict, reviews=reviews)

    async def report(
        self, repo_name: str, sha: str, verdict: Verdict, *, merged: bool = False
    ) -> dict[str, Any]:
        """Pending stays `in_progress`. Once the PR is merged the run must finish:
        `neutral` records a merge the gate didn't allow (e.g. the check wasn't required)."""
        conclusion = "success" if verdict.approved else ("neutral" if merged else None)
        title = verdict.title()
        if merged and not verdict.approved:
            title = f"Merged without the factory's approval ({title[0].lower()}{title[1:]})"
        return await self.repos(repo_name).report_check_run(
            name=CHECK_NAME, sha=sha, conclusion=conclusion, title=title, summary=verdict.summary()
        )

    @staticmethod
    def _membership(repo: Repo) -> Callable[[str, str], Any]:
        cache: dict[tuple[str, str], bool] = {}

        async def is_member(login: str, member: str) -> bool:
            name = member.removeprefix("@")
            if "/" not in name:
                return login.lower() == name.lower()
            key = (login.lower(), name.lower())
            if key not in cache:
                org, team = name.split("/", 1)
                try:
                    page = await repo.gh.get(f"/orgs/{org}/teams/{team}/memberships/{login}")
                    cache[key] = page.data.get("state") == "active"
                except GitHubError as exc:
                    if exc.status != 404:
                        raise
                    cache[key] = False
            return cache[key]

        return is_member
