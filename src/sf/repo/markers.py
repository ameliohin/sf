"""`covers:` markers (ARCHITECTURE.md §5.6): which tests check which acceptance criterion.

A test carries a comment naming the criteria it checks, `# covers: F-21/AC-2` in Python,
`// covers: F-21/AC-2` in JavaScript, TypeScript or Go. A marker belongs to the test that
follows it within a few lines (decorators and other comments in between), else to the test
around it, else to the whole file. A test is named `file::name`: in Python the pytest node
(`tests/test_x.py::TestY::test_z`), in JavaScript and TypeScript the name given to
`test(...)` or `it(...)`, in Go the `TestXxx` function.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Iterator
from pathlib import Path

COVERS = re.compile(r"covers:(.*)", re.IGNORECASE)
REF = re.compile(r"F-(\d+)/(AC-\d+)", re.IGNORECASE)
LOOK_AHEAD = 6  # lines between a marker and its test (decorators, more comments)
SKIP_DIRS = frozenset({"node_modules", "__pycache__", "dist", "build", "target", "vendor"})
"""Directories of installed or built code, never searched (nor hidden ones: `.venv`)."""

_PY_DEF = re.compile(r"^(\s*)(?:async\s+)?def\s+(test\w*)")
_PY_CLASS = re.compile(r"^(\s*)class\s+(\w+)")
_JS_TEST = re.compile(
    r"""^(\s*)(?:test|it)(?:\.(?:only|skip|todo|concurrent|failing))*\s*\(\s*(['"`])(.+?)(?<!\\)\2"""
)
_GO_TEST = re.compile(r"^()func\s+(Test\w+)\s*\(")
JS_SUFFIXES = (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs")


Finder = Callable[[list[str], int], tuple[int, str] | None]


def _find(pattern: re.Pattern[str], name: int) -> Finder:
    """The test a marker on line `at` belongs to, as (line, name)."""

    def found(lines: list[str], at: int) -> tuple[int, str] | None:
        for i in range(at, min(at + LOOK_AHEAD + 1, len(lines))):
            if m := pattern.match(lines[i]):
                return i, m[name]
        indent = len(lines[at]) - len(lines[at].lstrip())
        for i in range(at - 1, -1, -1):
            m = pattern.match(lines[i])
            if m and len(m[1]) < indent:
                return i, m[name]
        return None

    return found


_py_test = _find(_PY_DEF, 2)
_js_test = _find(_JS_TEST, 3)
_go_test = _find(_GO_TEST, 2)


def _python(path: str, lines: list[str], at: int) -> str:
    hit = _py_test(lines, at)
    if hit is None:
        return path
    line, name = hit
    indent = len(lines[line]) - len(lines[line].lstrip())
    if indent:
        for i in range(line - 1, -1, -1):
            m = _PY_CLASS.match(lines[i])
            if m and len(m[1]) < indent:
                return f"{path}::{m[2]}::{name}"
    return f"{path}::{name}"


def _named(find: Finder) -> Callable[[str, list[str], int], str]:
    def node(path: str, lines: list[str], at: int) -> str:
        hit = find(lines, at)
        return f"{path}::{hit[1]}" if hit else path

    return node


NODES: dict[str, Callable[[str, list[str], int], str]] = {
    ".py": _python,
    ".go": _named(_go_test),
    **{s: _named(_js_test) for s in JS_SUFFIXES},
}


def find_markers(root: Path, feature: int) -> dict[str, list[str]]:
    """AC ID → the tests marked as covering it, for this feature, in the repo's sources."""
    found: dict[str, set[str]] = {}
    for file in sources(root):
        node_of = NODES[file.suffix]
        rel = file.relative_to(root).as_posix()
        try:
            lines = file.read_text(encoding="utf-8").splitlines()
        except (UnicodeDecodeError, OSError):
            continue
        for i, line in enumerate(lines):
            if "covers:" not in line.lower() or not (m := COVERS.search(line)):
                continue
            for number, ac in REF.findall(m[1]):
                if int(number) == feature:
                    found.setdefault(ac.upper(), set()).add(node_of(rel, lines, i))
    return {ac: sorted(nodes) for ac, nodes in found.items()}


def sources(root: Path) -> Iterator[Path]:
    """The files markers can be in, in a stable order, without entering installed code."""
    for here, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d not in SKIP_DIRS)
        for name in sorted(files):
            if Path(name).suffix in NODES:
                yield Path(here) / name


def split_node(node: str) -> tuple[str, str | None]:
    """`file::name` → (file, the test's last name part), `file` → (file, None)."""
    file, _, rest = node.partition("::")
    return file, rest.split("::")[-1] if rest else None
