from __future__ import annotations

from datetime import timedelta

import pytest
import yaml
from pydantic import ValidationError

from sf.models.config import AgentRole, Backend, FactoryConfig
from sf.models.policy import PlanningMode, Policy
from sf.templates import read_template


def policy_data() -> dict:
    return yaml.safe_load(read_template("factory/policy.yaml"))


def test_policy_template_loads() -> None:
    policy = Policy.from_yaml(read_template("factory/policy.yaml"))
    assert policy.planning.mode is PlanningMode.SEPARATE
    assert policy.solo_mode
    assert [r.role for r in policy.gates.spec.require] == [
        "feature_owner",
        "product_approvers",
        "tech_owners",
    ]
    low = policy.gates.plan.low_risk_require
    assert low is not None and low[0].role == "tech_owners" and low[0].any_package
    assert policy.reminders.escalate_after == timedelta(hours=72)


@pytest.mark.parametrize(
    ("path", "value", "message"),
    [
        (("gates", "spec", "require"), ["owners"], "unknown role"),
        (("gates", "spec", "require"), [], "at least 1"),
        (("gates", "plan", "low_risk_require"), [], "a human must always approve"),
        (("gates", "plan", "require"), ["feature_owner:any"], "only 'tech_owners:any'"),
        (("risk", "high_if"), [{"lines_gt": 5}], "unknown condition"),
        (("roles", "factory_admins"), ["Not Valid"], "is not a factory user"),
        (("owners",), {"apps/**": ["@"]}, "is not a factory user"),
        (("roles", "factory_admins"), [], "at least 1"),
        (("reminders", "escalate_after"), "1h", "later than remind_after"),
        (("typo_key",), True, "Extra inputs"),
    ],
)
def test_policy_rejects(path: tuple[str, ...], value: object, message: str) -> None:
    data = policy_data()
    node = data
    for key in path[:-1]:
        node = node[key]
    node[path[-1]] = value
    with pytest.raises(ValidationError, match=message):
        Policy.model_validate(data)


def test_config_template_loads() -> None:
    config = FactoryConfig.from_yaml(read_template("factory/config.yaml"))
    assert config.agents[AgentRole.SPEC_CRITIC] == [Backend.CODEX, Backend.AGY]
    assert config.backends_for(AgentRole.CODER) == [Backend.CLAUDE, Backend.CODEX, Backend.AGY]
    assert config.cross_model_issues() == []


def test_config_flags_same_backend_review() -> None:
    data = yaml.safe_load(read_template("factory/config.yaml"))
    data["agents"]["code_reviewer"] = "claude"
    issues = FactoryConfig.model_validate(data).cross_model_issues()
    assert [i.ref for i in issues] == ["code_reviewer"]


def test_config_requires_every_role() -> None:
    data = yaml.safe_load(read_template("factory/config.yaml"))
    del data["agents"]["verifier"]
    with pytest.raises(ValidationError, match="no backend for verifier"):
        FactoryConfig.model_validate(data)
