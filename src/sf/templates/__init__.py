"""Files `sf init` installs into a target repo."""

from __future__ import annotations

from importlib.resources import files


def read_template(relative_path: str) -> str:
    """Read a bundled template, e.g. `factory/policy.yaml`."""
    return files(__package__).joinpath(relative_path).read_text(encoding="utf-8")
