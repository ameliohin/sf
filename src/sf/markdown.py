"""Small Markdown helpers shared by spec and plan parsing."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

import yaml

_FRONT_MATTER_RE = re.compile(r"\A---\n(.*?)\n---[ \t]*(?:\n|\Z)", re.DOTALL)
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_FENCE_RE = re.compile(r"^\s*(```|~~~)")


class MarkdownError(ValueError):
    """The document does not have the expected structure."""


def split_front_matter(text: str) -> tuple[dict[str, Any], str]:
    """Return the YAML front-matter as a dict, and the body after it."""
    match = _FRONT_MATTER_RE.match(text)
    if match is None:
        raise MarkdownError("missing YAML front-matter (--- ... ---) at the top of the file")
    try:
        data = yaml.safe_load(match.group(1)) or {}
    except yaml.YAMLError as exc:
        raise MarkdownError(f"front-matter is not valid YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise MarkdownError("front-matter must be a YAML mapping")
    return data, text[match.end() :]


def dump_front_matter(data: dict[str, Any]) -> str:
    """Render a dict as a front-matter block. Strings that look like numbers are quoted."""
    return "---\n" + yaml.safe_dump(data, sort_keys=False, allow_unicode=True) + "---\n"


def strip_html_comments(text: str) -> str:
    return _HTML_COMMENT_RE.sub("", text)


@dataclass(frozen=True)
class Section:
    heading: str
    """Heading text with HTML comments removed and whitespace stripped."""
    body: str
    line: int
    """1-based line number of the heading within the text that was split."""


def split_sections(text: str, level: int) -> tuple[str, list[Section]]:
    """Split text on headings of exactly `level` (e.g. 2 for `## `).

    Headings inside fenced code blocks are ignored. Returns the text before the
    first heading, and the sections in order.
    """
    prefix = "#" * level + " "
    preamble: list[str] = []
    sections: list[tuple[str, int, list[str]]] = []
    in_fence = False
    for number, line in enumerate(text.splitlines(), start=1):
        if _FENCE_RE.match(line):
            in_fence = not in_fence
        if not in_fence and line.startswith(prefix):
            heading = strip_html_comments(line[len(prefix) :]).strip()
            sections.append((heading, number, []))
            continue
        if sections:
            sections[-1][2].append(line)
        else:
            preamble.append(line)
    return "\n".join(preamble), [
        Section(heading=h, body="\n".join(body).strip("\n"), line=n) for h, n, body in sections
    ]


def is_blank(text: str) -> bool:
    """True if the text is empty once HTML comments, whitespace and 'none' markers are removed."""
    cleaned = strip_html_comments(text).strip()
    return cleaned.lower() in {"", "none", "none.", "-", "—", "n/a"}
