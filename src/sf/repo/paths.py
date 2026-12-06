"""Path globs: what a task may change, and whether two tasks may run together.

A task's `touches` (plan.md) are globs such as `apps/cli/src/**` or a plain file
path. They decide which changed files SF accepts from the coder, and two tasks
whose globs could match the same file never run at the same time (path locks).
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from functools import lru_cache

_WILDCARDS = "*?["


@lru_cache(maxsize=512)
def _compile(pattern: str) -> re.Pattern[str]:
    pattern = pattern.strip().strip("/")
    out, i = [], 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    # A pattern without wildcards also covers everything below it (a directory).
    tail = "(?:/.*)?" if not any(c in pattern for c in _WILDCARDS) else ""
    return re.compile("".join(out) + tail + r"\Z")


def matches(path: str, pattern: str) -> bool:
    return _compile(pattern).match(path.strip("/")) is not None


def allowed(path: str, patterns: Iterable[str]) -> bool:
    return any(matches(path, p) for p in patterns)


def _literal_prefix(pattern: str) -> str:
    """The directory part a glob is anchored to: `apps/cli/src/**` → `apps/cli/src`."""
    pattern = pattern.strip().strip("/")
    cut = min((pattern.find(c) for c in _WILDCARDS if c in pattern), default=-1)
    if cut == -1:
        return pattern
    return pattern[:cut].rsplit("/", 1)[0] if "/" in pattern[:cut] else ""


def overlap(a: Iterable[str], b: Iterable[str]) -> bool:
    """Whether two sets of globs could match a common file (conservatively)."""
    for x in a:
        for y in b:
            px, py = _literal_prefix(x), _literal_prefix(y)
            if not px or not py:
                return True  # anchored at the root: could be anything
            if px == py or px.startswith(py + "/") or py.startswith(px + "/"):
                return True
    return False
