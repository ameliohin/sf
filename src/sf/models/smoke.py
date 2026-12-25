"""Smoke checks: HTTP requests SF makes against a deployed environment once a feature's
tasks are deployed (ARCHITECTURE.md §5.6).

They live in the spec's optional `## Smoke checks` section, approved with the spec, as one
fenced YAML list:

```yaml
- id: SC-1
  title: DB status answers
  request: GET /db/status
  expect:
    status: 200
    json: {db: ok}          # these fields, with these values (a subset of the body)
- id: SC-2
  title: Home page shows the new link
  request: GET /
  expect:
    contains: Favorites     # in the body's text
  envs: [staging]           # only there; every environment the feature deploys to if left out
```

A request names a method and a path; the environment's address comes from the repo's
`.factory/config.yaml` or the deployment's URL, never from the spec.
"""

from __future__ import annotations

import re
import textwrap
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from sf.models.common import ValidationIssue

SECTION = "smoke checks"
METHODS = ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE")
SC_ID_RE = re.compile(r"^SC-[1-9]\d*$")
_FENCE = re.compile(
    r"^[ \t]*(```+|~~~+)[ \t]*(?:ya?ml)?[ \t]*\n(?P<body>.*?)^[ \t]*\1[ \t]*$", re.M | re.S
)
_PATH = re.compile(r"^/[^\s]*$")


class SmokeExpect(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: int = Field(default=200, ge=100, le=599)
    json_: dict[str, Any] | None = Field(default=None, alias="json")
    contains: str | None = None


class SmokeCheck(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    id: str
    title: str = Field(min_length=1)
    request: str
    body: Any = None  # sent as JSON
    headers: dict[str, str] = Field(default_factory=dict[str, str])
    expect: SmokeExpect = Field(default_factory=SmokeExpect)
    envs: list[str] = Field(default_factory=list[str])

    @field_validator("id")
    @classmethod
    def _id(cls, value: str) -> str:
        if not SC_ID_RE.match(value):
            raise ValueError("must look like SC-1")
        return value

    @field_validator("request")
    @classmethod
    def _request(cls, value: str) -> str:
        parts = value.split()
        if len(parts) != 2 or parts[0].upper() not in METHODS:
            raise ValueError(f"must be '<method> <path>', the method one of {', '.join(METHODS)}")
        if not _PATH.match(parts[1]) or "://" in parts[1]:
            raise ValueError("the path starts with / and holds no address: the environment's comes"
                             " from the repo's config")  # fmt: skip
        return f"{parts[0].upper()} {parts[1]}"

    @property
    def method(self) -> str:
        return self.request.split()[0]

    @property
    def path(self) -> str:
        return self.request.split()[1]


def parse_smoke(section: str | None) -> tuple[list[SmokeCheck], list[ValidationIssue]]:
    """The smoke checks of a spec's `## Smoke checks` section, and what is wrong with it.
    No section, or an empty one: none."""
    if section is None or not section.strip():
        return [], []

    def issue(message: str, ref: str | None = None) -> ValidationIssue:
        return ValidationIssue(code="spec.smoke", message=message, ref=ref)

    blocks = [m["body"] for m in _FENCE.finditer(section)]
    if len(blocks) != 1:
        return [], [issue("`## Smoke checks` holds one fenced ```yaml list of checks")]
    try:
        data = yaml.safe_load(textwrap.dedent(blocks[0]))
    except yaml.YAMLError as exc:
        return [], [issue(f"the smoke checks aren't valid YAML: {exc}")]
    if data is None:
        return [], []
    if not isinstance(data, list):
        return [], [issue("the smoke checks are a YAML list, one item per check")]
    checks: list[SmokeCheck] = []
    issues: list[ValidationIssue] = []
    for i, item in enumerate(data, 1):
        ref = item.get("id") if isinstance(item, dict) and isinstance(item.get("id"), str) else None
        try:
            checks.append(SmokeCheck.model_validate(item))
        except ValidationError as exc:
            for e in exc.errors():
                where = ".".join(str(p) for p in e["loc"]) or "check"
                issues.append(issue(f"smoke check {ref or i}: {where}: {e['msg']}", ref))
    seen: set[str] = set()
    for c in checks:
        if c.id in seen:
            issues.append(issue(f"{c.id} appears more than once", c.id))
        seen.add(c.id)
    return checks, issues
