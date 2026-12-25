"""Deterministic spec checks, run as part of `sf/validate` on spec PRs (ARCHITECTURE.md §5.2)."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Collection

from sf.markdown import is_blank
from sf.models.common import ValidationIssue
from sf.models.smoke import SECTION as SMOKE_SECTION
from sf.models.smoke import parse_smoke
from sf.models.spec import Spec
from sf.supersede import planned

_GWT = {kw: re.compile(rf"\b{kw}\b", re.IGNORECASE) for kw in ("given", "when", "then")}


def validate_spec(
    spec: Spec,
    *,
    known_packages: Collection[str] | None = None,
    previous: Spec | None = None,
) -> list[ValidationIssue]:
    """Return every problem found. An empty list means the spec passes.

    `known_packages` comes from the repo graph; when None the package check is skipped.
    `previous` is the last merged version of this spec, used to check that AC IDs are stable.
    """
    issues: list[ValidationIssue] = []

    def add(code: str, message: str, ref: str | None = None) -> None:
        issues.append(ValidationIssue(code=code, message=message, ref=ref))

    if not spec.active_acs:
        add("spec.no_acs", "the spec has no active acceptance criteria")

    counts = Counter(ac.id for ac in spec.acceptance_criteria)
    for ac_id, n in counts.items():
        if n > 1:
            add("spec.duplicate_ac", f"{ac_id} appears {n} times", ac_id)

    for ac in spec.active_acs:
        missing = [kw.capitalize() for kw, rx in _GWT.items() if not rx.search(ac.body)]
        if missing:
            add(
                "spec.ac_format",
                f"missing {'/'.join(missing)} (each AC needs Given/When/Then)",
                ac.id,
            )

    if not is_blank(spec.sections.get("open questions", "")):
        add("spec.open_questions", "open questions must be resolved before approval")

    if known_packages is not None:
        for pkg in spec.front.packages:
            if pkg not in known_packages:
                add("spec.unknown_package", f"package {pkg!r} is not in the repo graph", pkg)

    if previous is not None:
        current_ids = set(counts)
        for old in previous.acceptance_criteria:
            if old.id not in current_ids:
                add(
                    "spec.ac_renumbered",
                    "AC IDs are stable: strike the AC through, don't delete or renumber it",
                    old.id,
                )
        if spec.front.version <= previous.front.version:
            add(
                "spec.version",
                f"version must go up from {previous.front.version}, got {spec.front.version}",
            )

    issues += planned(spec)[1]
    issues += parse_smoke(spec.sections.get(SMOKE_SECTION))[1]

    if previous is None and spec.front.version != 1:
        add("spec.version", f"a new spec starts at version 1, got {spec.front.version}")

    return issues
