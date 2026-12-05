from __future__ import annotations

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from sf.models.plan import PlannedTask, TaskPlan
from sf.models.spec import Spec, parse_spec

SPEC_SHA = "a1b2c3d4e5f6"

SPEC_MD = """\
---
feature: 123
version: 1
status: approved
risk: low
packages: [apps/web, services/export]
---

# Bulk export

## Problem
Users can't get their data out.

## Acceptance criteria
### AC-1: Export up to 10k rows as CSV
Given a table with 10k rows
When the user clicks Export
Then a CSV with 10k rows is downloaded

### AC-2: Large exports run in the background
Given a table with 1M rows
When the user clicks Export
Then the export runs as a job and the user is notified

### AC-3: Export button
Given any table
When the page loads
Then an Export button is visible

## Contracts
```
## Not a section: this heading is inside a code fence
```

## Open questions
<!-- must be empty before approval -->
"""


@pytest.fixture
def spec_md() -> str:
    return SPEC_MD


@pytest.fixture
def spec() -> Spec:
    return parse_spec(SPEC_MD)


def task(key: str, **overrides: object) -> PlannedTask:
    data: dict[str, object] = {
        "key": key,
        "title": f"Task {key}",
        "kind": "code",
        "package": "services/export",
        "touches": ["services/export/**"],
        "implements": ["AC-1"],
        "size": "S",
    }
    data.update(overrides)
    return PlannedTask.model_validate(data)


def make_plan(*tasks: PlannedTask, **overrides: object) -> TaskPlan:
    data: dict[str, object] = {
        "feature": 123,
        "title": "Bulk export",
        "spec_version": 1,
        "spec_sha": SPEC_SHA,
        "revision": 1,
        "tasks": list(tasks),
    }
    data.update(overrides)
    return TaskPlan.model_validate(data)


@pytest.fixture
def good_plan() -> TaskPlan:
    return make_plan(
        task(
            "T1",
            kind="contract",
            title="Export job API contract",
            touches=["services/export/api/**"],
        ),
        task(
            "T2",
            implements=["AC-1", "AC-2"],
            depends_on=["T1"],
            size="M",
            acceptance=["Writes CSV in chunks"],
            tests=["test_csv_writer_limits"],
        ),
        task(
            "T3",
            package="apps/web",
            touches=["apps/web/src/export/**"],
            implements=["AC-3"],
            depends_on=["T1"],
        ),
        task(
            "T4",
            kind="pipeline",
            implements=[],
            reason="services/export has no deploy workflow",
            touches=[".github/workflows/export.yml"],
        ),
    )


@pytest.fixture(scope="session")
def key_pair() -> tuple[str, str]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    public = (
        key.public_key()
        .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        .decode()
    )
    return private, public


from .db_fixtures import database_url, pool  # noqa: E402, F401  (fixtures)
