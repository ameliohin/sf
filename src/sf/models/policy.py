"""`.factory/policy.yaml`: planning mode, roles, gates, risk and limits (ARCHITECTURE.md §6.2-6.4).

This module only defines and validates the schema. Evaluating conditions and
resolving roles to people is the policy engine's job (roadmap item 1.2).
"""

from __future__ import annotations

import re
from datetime import timedelta
from enum import StrEnum
from typing import Annotated, Any, Literal, Self

import yaml
from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

ROLE_NAMES = frozenset(
    {"feature_owner", "product_approvers", "tech_owners", "factory_admins", "release_approvers"}
)
CONDITION_KEYS = frozenset(
    {
        "touches_paths",
        "changes_public_api",
        "packages_count_gt",
        "task_count_gt",
        "task_count_lte",
        "risk",
        "diff_lines_gt",
        "spec_has_label",
        "has_kind",
    }
)
_MEMBER_RE = re.compile(
    r"^(?:(?:team:)?[a-z0-9][a-z0-9_-]{0,38}"  # a factory user, or team:<name>
    r"|@[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)$"  # legacy: a linked GitHub login
)
"""Policy members are factory accounts (§3.4): `alexander`, `team:platform`. `@login` is
the GitHub-era form: it means the factory user linked to that GitHub login."""
_DURATION_RE = re.compile(r"^(\d+)\s*([smhd])$")
_DURATION_UNITS = {"s": "seconds", "m": "minutes", "h": "hours", "d": "days"}

Condition = dict[str, Any]
"""A one-key mapping such as `{"task_count_gt": 8}`."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _check_conditions(conditions: list[Condition]) -> list[Condition]:
    for cond in conditions:
        if len(cond) != 1:
            raise ValueError(f"each condition must have exactly one key, got {sorted(cond)}")
        (key,) = cond
        if key not in CONDITION_KEYS:
            raise ValueError(
                f"unknown condition {key!r}; known: {', '.join(sorted(CONDITION_KEYS))}"
            )
    return conditions


class RoleRef(_Strict):
    role: str
    any_package: bool = False
    """`tech_owners:any`: one approval from the owners of any affected package."""

    @classmethod
    def parse(cls, text: str) -> RoleRef:
        role, _, modifier = text.partition(":")
        if role not in ROLE_NAMES:
            raise ValueError(f"unknown role {role!r}; known: {', '.join(sorted(ROLE_NAMES))}")
        if modifier and (modifier != "any" or role != "tech_owners"):
            raise ValueError(f"{text!r}: only 'tech_owners:any' takes a modifier")
        return cls(role=role, any_package=modifier == "any")


def _parse_role_refs(value: Any) -> Any:
    if isinstance(value, list):
        return [RoleRef.parse(v) if isinstance(v, str) else v for v in value]
    return value


Conditions = Annotated[list[Condition], AfterValidator(_check_conditions)]
RoleRefs = Annotated[list[RoleRef], BeforeValidator(_parse_role_refs)]


class PlanningMode(StrEnum):
    SEPARATE = "separate"
    COMBINED = "combined"


class PlanningPolicy(_Strict):
    mode: PlanningMode = PlanningMode.SEPARATE
    combined_if: Conditions = Field(default_factory=list[Condition])


def _check_members(members: list[str]) -> list[str]:
    for m in members:
        if not _MEMBER_RE.match(m):
            raise ValueError(f"{m!r} is not a factory user, 'team:<name>' or a linked '@login'")
    return members


Members = Annotated[list[str], AfterValidator(_check_members)]


class Roles(_Strict):
    # The feature's owner field in the factory (§6.2). The issue-based values are from
    # before features left GitHub and mean the same now.
    feature_owner: Literal["feature_owner_field", "issue_assignee_or_author", "issue_author"] = (
        "feature_owner_field"
    )
    product_approvers: Members = Field(default_factory=list[str])
    # The policy's `owners` of the affected packages. The CODEOWNERS name is from before
    # owners moved into the policy; it reads CODEOWNERS only while `owners` is empty.
    tech_owners: Literal["owners_of_affected_packages", "codeowners_of_affected_packages"] = (
        "owners_of_affected_packages"
    )
    factory_admins: Members = Field(min_length=1)
    release_approvers: Members = Field(default_factory=list[str])


class ApprovalGate(_Strict):
    require: RoleRefs = Field(min_length=1)
    low_risk_require: Annotated[list[RoleRef] | None, BeforeValidator(_parse_role_refs)] = None
    """Used instead of `require` for low-risk features. None means the same as `require`."""

    @model_validator(mode="after")
    def _at_least_one_human(self) -> Self:
        # Fixed rule: spec and plan PRs always need at least one human approval.
        if self.low_risk_require is not None and not self.low_risk_require:
            raise ValueError("low_risk_require can't be empty: a human must always approve")
        return self


class CodeGate(_Strict):
    human_required_if: Conditions = Field(default_factory=list[Condition])
    require: RoleRefs = Field(default_factory=lambda: [RoleRef(role="tech_owners")])


class Gates(_Strict):
    spec: ApprovalGate
    plan: ApprovalGate
    code: CodeGate = Field(default_factory=CodeGate)


class RiskPolicy(_Strict):
    high_if: Conditions = Field(default_factory=list[Condition])


class Limits(_Strict):
    max_review_rounds: int = Field(default=3, ge=1)
    max_task_attempts: int = Field(default=3, ge=1)
    max_tasks_per_feature: int = Field(default=15, ge=1)
    budget_usd_per_feature: float = Field(default=40.0, gt=0)
    # What this repo's agent runs may cost in a day (the server's local day). None: no cap.
    budget_usd_per_day: float | None = Field(default=None, gt=0)
    # Rounds of follow-up tasks a failed verification plans by itself; then a person decides.
    max_followup_rounds: int = Field(default=2, ge=0)
    # Revisions a spec or plan critic may send back to the writer before people review it.
    max_critic_rounds: int = Field(default=2, ge=0)


class Reminders(_Strict):
    remind_after: timedelta = timedelta(hours=24)
    escalate_after: timedelta = timedelta(hours=72)

    @field_validator("remind_after", "escalate_after", mode="before")
    @classmethod
    def _duration(cls, value: Any) -> Any:
        if isinstance(value, str) and (m := _DURATION_RE.match(value.strip())):
            return timedelta(**{_DURATION_UNITS[m[2]]: int(m[1])})
        return value


def _check_owners(owners: dict[str, list[str]]) -> dict[str, list[str]]:
    for glob, members in owners.items():
        if not members:
            raise ValueError(f"owners[{glob!r}] is empty: name at least one owner")
        _check_members(members)
    return owners


class Policy(_Strict):
    planning: PlanningPolicy = Field(default_factory=PlanningPolicy)
    roles: Roles
    owners: Annotated[dict[str, list[str]], AfterValidator(_check_owners)] = Field(
        default_factory=dict[str, list[str]]
    )
    """Package path globs → factory users or teams: the `tech_owners` of what they match.
    The last matching glob wins. Replaces CODEOWNERS (§6.4)."""
    solo_mode: bool = False
    gates: Gates
    risk: RiskPolicy = Field(default_factory=RiskPolicy)
    forbid_self_approval: bool = False
    limits: Limits = Field(default_factory=Limits)
    reminders: Reminders = Field(default_factory=Reminders)

    @model_validator(mode="after")
    def _reminders_order(self) -> Self:
        if self.reminders.escalate_after <= self.reminders.remind_after:
            raise ValueError("reminders.escalate_after must be later than remind_after")
        return self

    @classmethod
    def from_yaml(cls, text: str) -> Policy:
        return cls.model_validate(yaml.safe_load(text) or {})
