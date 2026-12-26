"""The policy editor (roadmap 5.7): `.factory/policy.yaml` and `config.yaml` from a form.

Governance stays in the repo: the editor only proposes a change, as a pull request that
`factory_admins` approve in the factory (§6.3). This module is the text side of it:
- the form's values from the files, with the policy's defaults where a key is missing;
- the form applied to the files line by line, so every comment, blank line and column
  people wrote stays, and the PR's diff shows only what changed. Each change is read back
  to make sure it landed: a file laid out in a way the editor can't follow is refused,
  and the YAML tab is the way to edit it;
- checks before a PR: the schema, plus the people and teams the factory knows;
- what changed, in words, for the preview and the PR's description.
"""

from __future__ import annotations

import difflib
import json
import re
from collections.abc import Iterable
from datetime import timedelta
from typing import Any

import yaml
from pydantic import ValidationError

from sf.models.config import FactoryConfig
from sf.models.policy import Policy
from sf.policy import POLICY_PATH
from sf.templates import read_template

CONFIG_PATH = ".factory/config.yaml"

MEMBER_LISTS = ("factory_admins", "product_approvers", "release_approvers")
LIMITS = (
    ("max_review_rounds", "Review rounds", "code review rounds before a person is asked"),
    ("max_task_attempts", "Task attempts", "coder attempts per task"),
    ("max_tasks_per_feature", "Tasks per feature", "the most a plan may have"),
    ("budget_usd_per_feature", "Budget per feature, $", "agent spending a feature may reach"),
    ("budget_usd_per_day", "Budget per day, $", "this repo's agent runs a day; empty: no cap"),
    ("max_followup_rounds", "Follow-up rounds", "plans a failed verification starts by itself"),
    ("max_critic_rounds", "Critic rounds", "revisions a critic asks for before people review"),
)
FLOATS = frozenset({"budget_usd_per_feature", "budget_usd_per_day"})
OPTIONAL = frozenset({"budget_usd_per_day"})
REMOVE = object()  # a value that deletes its key


class EditError(ValueError):
    """The file can't be edited from the form: use the YAML tab."""


# ---- reading ------------------------------------------------------------------------------


def starting_texts(policy: str | None, config: str | None) -> tuple[str, str, list[str]]:
    """The texts to edit: the repo's, else the templates. Also notes for the page."""
    notes = []
    if policy is None:
        notes.append(f"The repo has no `{POLICY_PATH}`: the form starts from the template, "
                     "and the pull request adds the file.")  # fmt: skip
    if config is None:
        notes.append(f"The repo has no `{CONFIG_PATH}`: the pull request adds it if you "
                     "change a setting in it.")  # fmt: skip
    policy_text = policy if policy is not None else read_template("factory/policy.yaml")
    config_text = config if config is not None else read_template("factory/config.yaml")
    return policy_text, config_text, notes


def _duration(value: timedelta) -> str:
    seconds = int(value.total_seconds())
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds % size == 0:
            return f"{seconds // size}{unit}"
    return f"{seconds}s"


def _number(value: float | int | None) -> str:
    if value is None:
        return ""
    return str(int(value)) if float(value).is_integer() else str(value)


def form_values(policy_text: str, config_text: str) -> dict[str, str]:
    """The form's fields from the files. Raises ValueError if a file doesn't parse."""
    policy = Policy.from_yaml(policy_text)
    config = FactoryConfig.from_yaml(config_text)
    raw = yaml.safe_load(policy_text) or {}
    reminders = raw.get("reminders") or {}
    values = {f"roles.{k}": ", ".join(getattr(policy.roles, k)) for k in MEMBER_LISTS}
    values["owners"] = "\n".join(f"{glob}: {', '.join(m)}" for glob, m in policy.owners.items())
    values["solo_mode"] = "1" if policy.solo_mode else ""
    values["forbid_self_approval"] = "1" if policy.forbid_self_approval else ""
    for key, *_ in LIMITS:
        values[f"limits.{key}"] = _number(getattr(policy.limits, key))
    for key in ("remind_after", "escalate_after"):
        given = reminders.get(key)
        values[f"reminders.{key}"] = (str(given) if isinstance(given, str) else
                                      _duration(getattr(policy.reminders, key)))  # fmt: skip
    values["main_protection"] = config.main_protection
    values["write_workflows"] = "1" if config.cd.write_workflows else ""
    return values


# ---- from the form -------------------------------------------------------------------------


def _members(text: str) -> list[str]:
    return [m for m in re.split(r"[\s,]+", text.strip()) if m]


def parse_owners(text: str) -> dict[str, list[str]]:
    """`glob: member, member` lines (blank lines and `#` comments skipped)."""
    owners: dict[str, list[str]] = {}
    for n, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        glob, sep, members = line.partition(":")
        glob = glob.strip().strip("\"'")
        if not sep or not glob:
            raise ValueError(f"owners, line {n}: write it as `glob: member, member`")
        owners[glob] = _members(members)
    return owners


def wanted(form: dict[str, str]) -> tuple[dict[tuple[str, ...], Any], dict[tuple[str, ...], Any]]:
    """The form as (policy values, config values) by key path. Raises ValueError for a
    field that isn't a number where one is needed."""
    policy: dict[tuple[str, ...], Any] = {}
    for k in MEMBER_LISTS:
        policy[("roles", k)] = _members(form.get(f"roles.{k}", ""))
    policy[("owners",)] = parse_owners(form.get("owners", ""))
    policy[("solo_mode",)] = bool(form.get("solo_mode"))
    policy[("forbid_self_approval",)] = bool(form.get("forbid_self_approval"))
    for key, label, _ in LIMITS:
        text = form.get(f"limits.{key}", "").strip()
        if not text and key in OPTIONAL:
            policy[("limits", key)] = REMOVE
            continue
        try:
            number = float(text) if key in FLOATS else int(text)
        except ValueError:
            raise ValueError(f"{label}: {'a number' if key in FLOATS else 'a whole number'}, "
                             f"not {text!r}") from None  # fmt: skip
        policy[("limits", key)] = int(number) if float(number).is_integer() else number
    for key in ("remind_after", "escalate_after"):
        policy[("reminders", key)] = form.get(f"reminders.{key}", "").strip()
    config: dict[tuple[str, ...], Any] = {
        ("main_protection",): form.get("main_protection", "ruleset"),
        ("cd", "write_workflows"): bool(form.get("write_workflows")),
    }
    return policy, config


_PLAIN = re.compile(r"^[A-Za-z0-9_./][A-Za-z0-9_./*-]*$")
_SPECIAL = frozenset({"true", "false", "yes", "no", "on", "off", "null", "~"})


def _scalar(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float):
        return _number(value)
    text = str(value)
    if _PLAIN.match(text) and text.lower() not in _SPECIAL and not _is_number(text):
        return text
    return json.dumps(text)


def _is_number(text: str) -> bool:
    try:
        float(text)
    except ValueError:
        return False
    return True


def render(value: Any) -> str:
    """A value as one line of YAML, lists in flow style: `["alexander", "team:ops"]`."""
    if isinstance(value, list):
        return "[" + ", ".join(json.dumps(str(v)) for v in value) + "]"  # pyright: ignore[reportUnknownVariableType, reportUnknownArgumentType]
    return _scalar(value)


_KEY = re.compile(r"^(?P<indent>[ \t]*)(?P<key>\"[^\"]*\"|'[^']*'|[^\s#:][^:#]*?):(?P<rest>.*)$")
_VALUE = re.compile(
    r"^(?P<sp>\s*)(?P<val>(?:\"[^\"]*\"|'[^']*'|[^#\"'])*?)(?P<pad>\s*)(?P<comment>#.*)?$"
)


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" \t"))


def _blank(line: str) -> bool:
    s = line.strip()
    return not s or s.startswith("#")


def _key_of(line: str) -> str | None:
    m = _KEY.match(line.rstrip("\n"))
    return m["key"].strip().strip("\"'") if m else None


def _block(lines: list[str], start: int, indent: int) -> int:
    """The index after the lines that belong to the key on `start` (deeper-indented ones,
    and blank or comment lines between them)."""
    end, i = start + 1, start + 1
    while i < len(lines):
        if _blank(lines[i]):
            i += 1
            continue
        if _indent(lines[i]) > indent or (lines[i].lstrip().startswith("- ") and
                                          _indent(lines[i]) == indent and indent > 0):  # fmt: skip
            i += 1
            end = i
            continue
        break
    return end


def _find(lines: list[str], key: str, lo: int, hi: int, indent: int) -> int | None:
    for i in range(lo, hi):
        if not _blank(lines[i]) and _indent(lines[i]) == indent and _key_of(lines[i]) == key:
            return i
    return None


def _replace_line(line: str, value_text: str) -> str:
    m = _KEY.match(line.rstrip("\n"))
    assert m is not None
    v = _VALUE.match(m["rest"])
    assert v is not None
    head = f"{m['indent']}{m['key']}:{v['sp'] or ' '}"
    if not v["comment"]:
        return f"{head}{value_text}\n"
    column = len(m["indent"]) + len(m["key"]) + 1 + len(v["sp"]) + len(v["val"]) + len(v["pad"])
    pad = max(1, column - len(head) - len(value_text))
    return f"{head}{value_text}{' ' * pad}{v['comment']}\n"


def _child_indent(lines: list[str], start: int, end: int, parent: int) -> int:
    for i in range(start + 1, end):
        if not _blank(lines[i]):
            return _indent(lines[i])
    return parent + 2


def set_value(text: str, path: tuple[str, ...], value: Any) -> str:
    """`text` with the key at `path` (one or two levels) set to `value` on one line, or
    removed (`REMOVE`), everything else kept as written."""
    lines = text.splitlines(keepends=True)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    lo, hi, indent = 0, len(lines), 0
    for depth, key in enumerate(path):
        at = _find(lines, key, lo, hi, indent)
        last = depth == len(path) - 1
        if at is None:
            if value is REMOVE:
                return "".join(lines)
            if last:
                new = f"{' ' * indent}{key}: {render(value)}\n"
                scan = hi  # and the comment lines right after the section
                while scan < len(lines) and _blank(lines[scan]) and lines[scan].strip():
                    scan += 1
                for i in range(lo, scan):  # a commented-out placeholder: uncomment it
                    m = re.match(rf"^[ \t]*#[ \t]?(?P<line>{re.escape(key)}:.*)$", lines[i])
                    if m and _indent(lines[i]) == indent:
                        line = _replace_line(" " * indent + m["line"] + "\n", render(value))
                        gap = len(lines[i]) - len(lines[i].lstrip(" \t#")) - indent
                        if (cut := line.find(" #", indent)) > 0:  # keep the comment's column
                            line = line[:cut] + " " * gap + line[cut:]
                        lines[i] = line
                        return "".join(lines)
                insert = hi
                while insert > lo and _blank(lines[insert - 1]):
                    insert -= 1
                lines.insert(insert, new)
                return "".join(lines)
            # A missing section (only top-level ones are edited): add it at the end.
            assert depth == 0 and len(path) == 2, path
            prefix = "" if not lines or lines[-1].strip() == "" else "\n"
            lines.append(f"{prefix}{key}:\n  {path[1]}: {render(value)}\n")
            return "".join(lines)
        end = _block(lines, at, indent)
        if last:
            if value is REMOVE:
                del lines[at:end]
            else:
                # A value written over several lines (a block list) becomes one line.
                kept = [ln for ln in lines[at + 1 : end] if _blank(ln) and ln.strip()]
                lines[at:end] = [_replace_line(lines[at], render(value)), *kept]
            return "".join(lines)
        lo, hi = at + 1, end
        indent = _child_indent(lines, at, end, indent)
    return "".join(lines)


def set_owners(text: str, owners: dict[str, list[str]]) -> str:
    """The `owners` mapping replaced: an entry that didn't change keeps its line, comment
    lines inside the block stay, the rest is written one entry a line."""
    lines = text.splitlines(keepends=True)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    at = _find(lines, "owners", 0, len(lines), 0)
    if at is None:
        if not owners:
            return "".join(lines)
        added = "".join(f"  {json.dumps(g)}: {render(m)}\n" for g, m in owners.items())
        return "".join(lines).rstrip("\n") + "\n\nowners:\n" + added
    end = _block(lines, at, 0)
    indent = _child_indent(lines, at, end, 0)
    old: dict[str, str] = {}
    for ln in lines[at + 1 : end]:
        if not _blank(ln) and _indent(ln) == indent and (k := _key_of(ln)) is not None:
            old[k] = ln
    current = yaml.safe_load("".join(lines[at:end])) or {}
    current = current.get("owners") or {} if isinstance(current, dict) else {}
    entries = []
    for glob, members in owners.items():
        if glob in old and current.get(glob) == members:
            entries.append(old[glob])
        else:
            entries.append(f"{' ' * indent}{json.dumps(glob)}: {render(members)}\n")
    comments = [ln for ln in lines[at + 1 : end] if _blank(ln) and ln.strip()]
    header = lines[at]
    inline = header.split("#")[0].strip() != "owners:"
    if not owners:
        header, entries = _replace_line(header, "{}"), []
    elif inline:  # `owners: {}` with entries now: the value moves below the key
        header = _replace_line(header, "").rstrip() + "\n"
        header = header.replace("owners: ", "owners:", 1) if "#" not in header else header
    lines[at:end] = [header, *entries, *comments]
    return "".join(lines)


def _get(data: Any, path: tuple[str, ...]) -> Any:
    for key in path:
        if not isinstance(data, dict) or key not in data:
            return REMOVE
        data = data[key]  # pyright: ignore[reportUnknownVariableType]
    return data  # pyright: ignore[reportUnknownVariableType]


def _same(a: Any, b: Any) -> bool:
    if isinstance(a, int | float) and isinstance(b, int | float) and not isinstance(a, bool):
        return float(a) == float(b)
    return a == b


def apply(text: str, values: dict[tuple[str, ...], Any]) -> str:
    """`text` with `values` set where they differ from what it says, then read back."""
    before = yaml.safe_load(text) or {}
    out = text
    for path, value in values.items():
        if _same(_get(before, path), value) or (value is REMOVE and _get(before, path) is None):
            continue
        out = set_owners(out, value) if path == ("owners",) else set_value(out, path, value)
    try:
        after = yaml.safe_load(out) or {}
    except yaml.YAMLError as exc:
        raise EditError(f"the edited file doesn't parse ({exc}): edit it as YAML") from exc
    for path, value in values.items():
        got = _get(after, path)
        ok = got in (REMOVE, None) if value is REMOVE else _same(got, value)
        if not ok:
            raise EditError(f"couldn't set `{'.'.join(path)}` in this file's layout: edit it "
                            "as YAML")  # fmt: skip
    return out


def edit(policy_text: str, config_text: str, form: dict[str, str]) -> tuple[str, str]:
    """The files with the form applied: only the fields that differ from what the files
    say now (their values, or the policy's defaults where a key is missing), so a field
    left alone never adds a line. Raises ValueError (EditError: use the YAML tab)."""
    now_policy, now_config = wanted(form_values(policy_text, config_text))
    new_policy, new_config = wanted(form)

    def changed(new: dict[tuple[str, ...], Any],
                now: dict[tuple[str, ...], Any]) -> dict[tuple[str, ...], Any]:  # fmt: skip
        return {k: v for k, v in new.items() if not _same(v, now.get(k))}

    return (apply(policy_text, changed(new_policy, now_policy)),
            apply(config_text, changed(new_config, now_config)))  # fmt: skip


# ---- checks and changes ------------------------------------------------------------------


def _errors(exc: ValidationError) -> list[str]:
    return [f"{'.'.join(str(p) for p in e['loc']) or 'file'}: {e['msg']}" for e in exc.errors()]


def check(policy_text: str, config_text: str, *, users: Iterable[str],
          teams: Iterable[str]) -> list[str]:  # fmt: skip
    """What stops these files from being proposed: the schema, and members the factory
    doesn't know (a user that doesn't exist or is disabled, a team that doesn't exist)."""
    problems: list[str] = []
    policy: Policy | None = None
    try:
        policy = Policy.from_yaml(policy_text)
    except yaml.YAMLError as exc:
        problems.append(f"policy.yaml isn't valid YAML: {exc}")
    except ValidationError as exc:
        problems += [f"policy.yaml: {e}" for e in _errors(exc)]
    try:
        FactoryConfig.from_yaml(config_text)
    except yaml.YAMLError as exc:
        problems.append(f"config.yaml isn't valid YAML: {exc}")
    except ValidationError as exc:
        problems += [f"config.yaml: {e}" for e in _errors(exc)]
    if policy is None:
        return problems
    known_users, known_teams = set(users), set(teams)
    named: list[tuple[str, str]] = [(f"roles.{k}", m) for k in MEMBER_LISTS
                                    for m in getattr(policy.roles, k)]  # fmt: skip
    named += [(f"owners[{g!r}]", m) for g, ms in policy.owners.items() for m in ms]
    for where, m in named:
        if m.startswith("@"):
            continue  # a linked GitHub login: resolved when someone approves
        if m.startswith("team:"):
            if m[5:] not in known_teams:
                problems.append(f"{where}: no team {m[5:]!r} in the factory")
        elif m not in known_users:
            problems.append(f"{where}: no active user {m!r} in the factory")
    return problems


def _flat(data: Any, prefix: str = "") -> dict[str, Any]:
    if isinstance(data, dict) and data:
        out: dict[str, Any] = {}
        for k, v in data.items():  # pyright: ignore[reportUnknownVariableType]
            out |= _flat(v, f"{prefix}.{k}" if prefix else str(k))  # pyright: ignore[reportUnknownArgumentType]
        return out
    return {prefix: data}


def changes(old: str, new: str) -> list[str]:
    """What changed between two versions of a YAML file, one line per key."""
    try:
        a, b = _flat(yaml.safe_load(old) or {}), _flat(yaml.safe_load(new) or {})
    except yaml.YAMLError:
        return ["the file was rewritten"]
    out = []
    for key in sorted(set(a) | set(b)):
        if key not in b:
            out.append(f"`{key}` removed (was {render(a[key])})")
        elif key not in a:
            out.append(f"`{key}` added: {render(b[key])}")
        elif not _same(a[key], b[key]):
            out.append(f"`{key}`: {render(a[key])} → {render(b[key])}")
    return out


def diff(old: str | None, new: str, path: str) -> str:
    return "".join(difflib.unified_diff(
        (old or "").splitlines(keepends=True), new.splitlines(keepends=True),
        fromfile=f"a/{path}" if old is not None else "/dev/null", tofile=f"b/{path}",
    ))  # fmt: skip


def diff_rows(text: str) -> list[tuple[str, str]]:
    """A unified diff as (kind, line) for the page: add, del, hunk or ctx."""
    rows = []
    for line in text.splitlines():
        if line.startswith(("+++", "---")):
            continue
        kind = ("hunk" if line.startswith("@@") else "add" if line.startswith("+") else
                "del" if line.startswith("-") else "ctx")  # fmt: skip
        rows.append((kind, line if kind == "hunk" else line[1:]))
    return rows
