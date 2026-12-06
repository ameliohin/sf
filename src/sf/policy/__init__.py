"""Policy evaluation: loading `.factory/policy.yaml` and resolving approvals (§6)."""

from __future__ import annotations

import logging

from sf.models.policy import Policy
from sf.templates import read_template

log = logging.getLogger(__name__)

POLICY_PATH = ".factory/policy.yaml"


def load_policy(text: str | None) -> Policy:
    """The repo's policy, or the bundled default when the repo has none yet."""
    if text is None:
        return Policy.from_yaml(read_template("factory/policy.yaml"))
    return Policy.from_yaml(text)
