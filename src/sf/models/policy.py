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
_MEMBER_RE = re.compile(r"^@[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:/[A-Za-z0-9._-]+)?$")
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


class Roles(_Strict):
    feature_owner: Literal["issue_assignee_or_author", "issue_author"] = "issue_assignee_or_author"
    product_approvers: list[str] = Field(default_factory=list[str])
    tech_owners: Literal["codeowners_of_affected_packages"] = "codeowners_of_affected_packages"
    factory_admins: list[str] = Field(min_length=1)
    release_approvers: list[str] = Field(default_factory=list[str])

    @field_validator("product_approvers", "factory_admins", "release_approvers")
    @classmethod
    def _members(cls, members: list[str]) -> list[str]:
        for m in members:
            if not _MEMBER_RE.match(m):
                raise ValueError(f"{m!r} is not '@user' or '@org/team'")
        return members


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


class Reminders(_Strict):
    remind_after: timedelta = timedelta(hours=24)
    escalate_after: timedelta = timedelta(hours=72)

    @field_validator("remind_after", "escalate_after", mode="before")
    @classmethod
    def _duration(cls, value: Any) -> Any:
        if isinstance(value, str) and (m := _DURATION_RE.match(value.strip())):
            return timedelta(**{_DURATION_UNITS[m[2]]: int(m[1])})
        return value


class Policy(_Strict):
    planning: PlanningPolicy = Field(default_factory=PlanningPolicy)
    roles: Roles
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
