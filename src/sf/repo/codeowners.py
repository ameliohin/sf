"""CODEOWNERS parsing and matching, with GitHub's rules.

- The file is the first of `.github/CODEOWNERS`, `CODEOWNERS`, `docs/CODEOWNERS`.
- The last matching line wins; a line with a pattern and no owners clears ownership.
- Patterns follow gitignore anchoring: a slash at the start or in the middle anchors
  the pattern to the repo root, otherwise it matches at any depth. A trailing slash
  matches a directory's contents. `docs/*` matches files directly in `docs/` only.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

LOCATIONS = (".github/CODEOWNERS", "CODEOWNERS", "docs/CODEOWNERS")


@dataclass(frozen=True)
class Rule:
    pattern: str
    owners: tuple[str, ...]
    regex: re.Pattern[str]
    line: int


def _compile(pattern: str) -> re.Pattern[str]:
    dir_only = pattern.endswith("/")
    core = pattern.strip("/") if dir_only else pattern.lstrip("/")
    anchored = pattern.startswith("/") or "/" in core
    out, i = [], 0
    while i < len(core):
        if core.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif core.startswith("**", i):
            out.append(".*")
            i += 2
        elif core[i] == "*":
            out.append("[^/]*")
            i += 1
        elif core[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(core[i]))
            i += 1
    body = "".join(out)
    prefix = "^" if anchored else "^(?:.*/)?"
    if dir_only:
        suffix = "/.*$"
    elif core.endswith("/*"):
        suffix = "$"  # direct children only
    else:
        suffix = "(?:/.*)?$"  # the file itself, or everything under a directory
    return re.compile(prefix + body + suffix)


class CodeOwners:
    def __init__(self, rules: list[Rule], source: str | None = None) -> None:
        self.rules = rules
        self.source = source

    @classmethod
    def parse(cls, text: str, source: str | None = None) -> CodeOwners:
        rules = []
        for number, raw in enumerate(text.splitlines(), start=1):
            line = raw.split(" #", 1)[0].strip()
            if not line or line.startswith("#"):
                continue
            pattern, *owners = line.split()
            rules.append(Rule(pattern, tuple(owners), _compile(pattern), number))
        return cls(rules, source)

    @classmethod
    def load(cls, root: Path) -> CodeOwners:
        for location in LOCATIONS:
            path = root / location
            if path.is_file():
                return cls.parse(path.read_text(), location)
        return cls([], None)

    def rule_for(self, path: str) -> Rule | None:
        path = path.strip("/")
        for rule in reversed(self.rules):
            if rule.regex.match(path):
                return rule
        return None

    def owners(self, path: str) -> list[str]:
        rule = self.rule_for(path)
        return list(rule.owners) if rule else []

    def directory_owners(self, directory: str) -> list[str]:
        """Who owns a file directly in `directory` (`/api/` matches only paths inside)."""
        return self.owners(f"{directory.strip('/')}/\0")
