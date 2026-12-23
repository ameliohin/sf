from __future__ import annotations

import pytest

from sf.models.spec import SpecParseError, SpecStatus, parse_spec
from sf.pipelines.planning.spec_validation import validate_spec


def codes(issues: list) -> list[str]:
    return [i.code for i in issues]


def test_parse_spec(spec_md: str) -> None:
    spec = parse_spec(spec_md)
    assert spec.front.feature == 123
    assert spec.front.status is SpecStatus.APPROVED
    assert spec.title == "Bulk export"
    assert [ac.id for ac in spec.acceptance_criteria] == ["AC-1", "AC-2", "AC-3"]
    assert spec.acceptance_criteria[0].title == "Export up to 10k rows as CSV"
    # A '## ' line inside a code fence is not a section.
    assert "not a section: this heading is inside a code fence" not in spec.sections
    assert "contracts" in spec.sections


def test_valid_spec_passes(spec_md: str) -> None:
    spec = parse_spec(spec_md)
    assert validate_spec(spec, known_packages={"apps/web", "services/export"}) == []


def test_struck_through_ac_is_removed(spec_md: str) -> None:
    text = spec_md.replace("### AC-3: Export button", "### ~~AC-3: Export button~~")
    spec = parse_spec(text)
    assert spec.acceptance_criteria[2].removed
    assert [ac.id for ac in spec.active_acs] == ["AC-1", "AC-2"]


def test_missing_front_matter() -> None:
    with pytest.raises(SpecParseError, match="front-matter"):
        parse_spec("# Title\n")


def test_bad_front_matter(spec_md: str) -> None:
    with pytest.raises(SpecParseError, match="risk"):
        parse_spec(spec_md.replace("risk: low", "risk: medium"))


def test_bad_ac_heading(spec_md: str) -> None:
    with pytest.raises(SpecParseError, match="AC-<n>"):
        parse_spec(spec_md.replace("### AC-3: Export button", "### Export button"))


def test_ac_without_given_when_then(spec_md: str) -> None:
    spec = parse_spec(spec_md.replace("Given any table\n", ""))
    issues = validate_spec(spec)
    assert codes(issues) == ["spec.ac_format"]
    assert issues[0].ref == "AC-3"


def test_open_questions_block_approval(spec_md: str) -> None:
    spec = parse_spec(spec_md + "- Should we support XLSX?\n")
    assert codes(validate_spec(spec)) == ["spec.open_questions"]


def test_unknown_package(spec) -> None:
    assert codes(validate_spec(spec, known_packages={"apps/web"})) == ["spec.unknown_package"]


def test_no_acs() -> None:
    text = "---\nfeature: 1\nversion: 1\nstatus: draft\nrisk: low\n---\n# T\n## Problem\nx\n"
    assert codes(validate_spec(parse_spec(text))) == ["spec.no_acs"]


def test_ac_ids_must_stay_stable(spec_md: str) -> None:
    previous = parse_spec(spec_md)
    deleted = spec_md.split("### AC-3")[0].replace("version: 1", "version: 2")
    assert codes(validate_spec(parse_spec(deleted), previous=previous)) == ["spec.ac_renumbered"]

    struck = spec_md.replace("### AC-3: Export button", "### ~~AC-3: Export button~~")
    struck = struck.replace("version: 1", "version: 2")
    assert validate_spec(parse_spec(struck), previous=previous) == []


def test_version_must_increase(spec_md: str) -> None:
    previous = parse_spec(spec_md)
    assert codes(validate_spec(parse_spec(spec_md), previous=previous)) == ["spec.version"]
    new_spec_v2 = parse_spec(spec_md.replace("version: 1", "version: 2"))
    assert codes(validate_spec(new_spec_v2)) == ["spec.version"]


def test_ac_changes_between_versions(spec_md: str) -> None:
    from sf.models.spec import ac_changes

    assert spec_md.count("\n## Contracts") == 1
    new = (
        spec_md.replace("Then a CSV with 10k rows", "Then a CSV with 50k rows")
        .replace("Given a table with 1M rows", "Given a table with  1M rows")  # spacing only
        .replace("### AC-3: Export button", "### ~~AC-3: Export button~~")
        .replace(
            "\n## Contracts",
            "### AC-4: Export as JSON\nGiven a table\nWhen the user "
            "picks JSON\nThen a JSON file is downloaded\n\n## Contracts",
        )
    )
    changes = ac_changes(parse_spec(spec_md), parse_spec(new))
    assert [(c.id, c.change, c.title) for c in changes] == [
        ("AC-1", "changed", "Export up to 10k rows as CSV"),
        ("AC-3", "removed", "Export button"),
        ("AC-4", "added", "Export as JSON"),
    ]
    assert changes[0].old_body and "10k rows is downloaded" in changes[0].old_body
