"""Spec documents: `specs/<feature#>-<slug>/spec.md` (ARCHITECTURE.md §5.1)."""

from __future__ import annotations

import re
from enum import StrEnum

from pydantic import BaseModel, Field, ValidationError

from sf.markdown import MarkdownError, split_front_matter, split_sections
from sf.models.common import Risk

AC_ID_RE = re.compile(r"^AC-[1-9]\d*$")
_AC_HEADING_RE = re.compile(r"^(?P<strike>~~)?(?P<id>AC-\d+):\s*(?P<title>.+?)(?:~~)?$")


class SpecStatus(StrEnum):
    DRAFT = "draft"
    APPROVED = "approved"
    SUPERSEDED = "superseded"


class SpecFrontMatter(BaseModel):
    feature: int = Field(gt=0)
    version: int = Field(ge=1)
    status: SpecStatus
    risk: Risk
    packages: list[str] = Field(default_factory=list[str])


class AcceptanceCriterion(BaseModel):
    id: str
    title: str
    body: str
    removed: bool = False
    """Removed ACs stay in the spec, struck through, so their IDs are never reused."""

    @property
    def number(self) -> int:
        return int(self.id.removeprefix("AC-"))


class Spec(BaseModel):
    front: SpecFrontMatter
    title: str
    sections: dict[str, str]
    """Level-2 sections by lower-cased heading, e.g. `open questions`."""
    acceptance_criteria: list[AcceptanceCriterion]

    @property
    def active_acs(self) -> list[AcceptanceCriterion]:
        return [ac for ac in self.acceptance_criteria if not ac.removed]


class SpecParseError(ValueError):
    def __init__(self, problems: list[str]) -> None:
        super().__init__("; ".join(problems))
        self.problems = problems


def parse_spec(text: str) -> Spec:
    """Parse a spec.md. Raises SpecParseError if its structure is broken."""
    try:
        data, body = split_front_matter(text)
    except MarkdownError as exc:
        raise SpecParseError([str(exc)]) from exc
    try:
        front = SpecFrontMatter.model_validate(data)
    except ValidationError as exc:
        raise SpecParseError(
            [f"front-matter: {e['loc']}: {e['msg']}" for e in exc.errors()]
        ) from exc

    preamble, sections = split_sections(body, level=2)
    title = _first_h1(preamble)
    if title is None:
        raise SpecParseError(["missing '# <title>' heading before the first section"])

    by_name = {s.heading.lower(): s.body for s in sections}
    acs = _parse_acs(by_name.get("acceptance criteria", ""))
    return Spec(front=front, title=title, sections=by_name, acceptance_criteria=acs)


def _first_h1(text: str) -> str | None:
    for line in text.splitlines():
        if line.startswith("# "):
            return line[2:].strip()
    return None


def _parse_acs(section: str) -> list[AcceptanceCriterion]:
    _, subsections = split_sections(section, level=3)
    problems: list[str] = []
    acs: list[AcceptanceCriterion] = []
    for sub in subsections:
        match = _AC_HEADING_RE.match(sub.heading)
        if match is None or not AC_ID_RE.match(match["id"]):
            problems.append(
                f"acceptance criterion heading must look like 'AC-<n>: title': {sub.heading!r}"
            )
            continue
        acs.append(
            AcceptanceCriterion(
                id=match["id"],
                title=match["title"].strip(),
                body=sub.body,
                removed=match["strike"] is not None,
            )
        )
    if problems:
        raise SpecParseError(problems)
    return acs
