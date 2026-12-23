"""The repo graph (ARCHITECTURE.md §7): packages, their dependencies and owners.

Packages are identified by their repo-relative path (`apps/notes-cli`), which is
what specs and plans name. Providers read a checkout on disk; `load_repo_graph`
picks the first that recognises the repo, falling back to one package per
top-level directory.
"""

from __future__ import annotations

import re
import shlex
import tomllib
from collections.abc import Iterable
from pathlib import Path, PurePosixPath
from typing import Any, Protocol

from pydantic import BaseModel

from sf.repo.codeowners import CodeOwners

DEPLOYABLE_DIRS = frozenset({"services", "apps"})
# Top-level directories that are never packages in the fallback.
NOT_PACKAGES = frozenset({"docs", "specs", "scripts", "tools", "node_modules"})


class Package(BaseModel):
    path: str  # repo-relative, posix; the id specs and plans use
    name: str  # distribution name (the directory name in the fallback)
    description: str = ""
    depends_on: list[str] = []  # paths of workspace packages this one depends on
    owners: list[str] = []  # CODEOWNERS owners of the package directory
    deployable: bool = False
    # GitHub environments the repo's CD deploys this package to (`[tool.sf] deploy_targets`).
    # A merged change to it counts as deployed once every one of them has it.
    deploy_targets: list[str] = []


class RepoGraph(Protocol):
    kind: str

    def packages(self) -> list[Package]: ...
    def package(self, path: str) -> Package | None: ...
    def dependents(self, pkg: str) -> set[str]: ...
    def owners(self, path: str) -> list[str]: ...
    def affected(self, changed: Iterable[str]) -> set[str]: ...
    def deploy_targets(self, changed: Iterable[str]) -> list[str]: ...
    def test_command(self, pkgs: set[str]) -> list[str]: ...
    def node_test_command(self, nodes: list[str]) -> list[str]: ...
    def check_commands(self, files: list[str] | None = None) -> list[list[str]]: ...
    def describe(self) -> str: ...


class GraphError(ValueError):
    pass


class BaseGraph:
    """Everything derivable from the package list and CODEOWNERS."""

    kind = "base"

    def __init__(self, root: Path, packages: list[Package], codeowners: CodeOwners) -> None:
        self.root = root
        self.codeowners = codeowners
        self._packages = {p.path: p for p in sorted(packages, key=lambda p: p.path)}
        for pkg in self._packages.values():
            pkg.owners = self.codeowners.directory_owners(pkg.path)

    def packages(self) -> list[Package]:
        return list(self._packages.values())

    def package(self, path: str) -> Package | None:
        return self._packages.get(path.strip("/"))

    def owner_of(self, path: str) -> Package | None:
        """The package containing `path` (the deepest, if packages nest)."""
        parts = PurePosixPath(path.strip("/")).parts
        for depth in range(len(parts), 0, -1):
            pkg = self._packages.get("/".join(parts[:depth]))
            if pkg:
                return pkg
        return None

    def dependents(self, pkg: str) -> set[str]:
        """Packages that depend on `pkg`, directly or transitively."""
        reverse: dict[str, set[str]] = {}
        for p in self._packages.values():
            for dep in p.depends_on:
                reverse.setdefault(dep, set()).add(p.path)
        found: set[str] = set()
        todo = [pkg]
        while todo:
            for parent in reverse.get(todo.pop(), set()):
                if parent not in found:
                    found.add(parent)
                    todo.append(parent)
        return found

    def owners(self, path: str) -> list[str]:
        return self.codeowners.owners(path)

    def touched(self, changed: Iterable[str]) -> tuple[set[str], list[str]]:
        """Packages containing the changed paths, and the paths outside any package."""
        pkgs, outside = set(), []
        for path in changed:
            pkg = self.owner_of(path)
            if pkg:
                pkgs.add(pkg.path)
            else:
                outside.append(path)
        return pkgs, outside

    def affected(self, changed: Iterable[str]) -> set[str]:
        """Packages whose behaviour these changes can alter: the touched ones and
        everything depending on them. Root-level build files affect everything."""
        pkgs, outside = self.touched(changed)
        if any(self.is_global(p) for p in outside):
            return set(self._packages)
        for pkg in list(pkgs):
            pkgs |= self.dependents(pkg)
        return pkgs

    def deploy_targets(self, changed: Iterable[str]) -> list[str]:
        """The environments a change must reach: the deploy targets of every affected
        package (ARCHITECTURE.md §4.3 merged). Empty when no CD applies."""
        found = {t for p in self.affected(changed) for t in self._packages[p].deploy_targets}
        return sorted(found)

    def is_global(self, path: str) -> bool:
        return False

    def test_command(self, pkgs: set[str]) -> list[str]:
        raise NotImplementedError

    def node_test_command(self, nodes: list[str]) -> list[str]:
        """A command that runs exactly these tests (`path::name` node IDs)."""
        raise GraphError(f"single tests can't be run in a repo of {self.kind} yet")

    def check_commands(self, files: list[str] | None = None) -> list[list[str]]:
        """The repo's lint and format checks that CI runs besides the tests: over
        `files` (repo-relative) when given, else over the whole repo."""
        return []

    def describe(self) -> str:
        """A Markdown table of the packages, for agent prompts and comments."""
        lines = [
            f"Repo graph ({self.kind}, {len(self._packages)} packages):",
            "",
            "| Package | Name | Depends on | Owners | Deployable | Description |",
            "| --- | --- | --- | --- | --- | --- |",
        ]
        for p in self._packages.values():
            lines.append(
                f"| `{p.path}` | {p.name} | {', '.join(f'`{d}`' for d in p.depends_on) or '—'} "
                f"| {' '.join(p.owners) or '—'} | {_deploys(p)} "
                f"| {p.description or '—'} |"
            )
        return "\n".join(lines)


def _deploys(p: Package) -> str:
    if p.deploy_targets:
        return f"yes ({', '.join(p.deploy_targets)})"
    return "yes" if p.deployable else "no"


# ---- uv workspace ----------------------------------------------------------------------

_REQ_NAME = re.compile(r"^\s*([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)")
UV_GLOBAL_FILES = frozenset({"pyproject.toml", "uv.lock", ".python-version"})
RUFF_CONFIGS = ("ruff.toml", ".ruff.toml")
PYTHON_SUFFIXES = (".py", ".pyi")


def _targets(d: Path, value: Any) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        raise GraphError(f"{d / 'pyproject.toml'}: [tool.sf] deploy_targets must list names")
    return sorted({v.strip() for v in value})


def normalize(name: str) -> str:
    """PEP 503 name normalisation."""
    return re.sub(r"[-_.]+", "-", name).lower()


def requirement_name(req: str) -> str | None:
    match = _REQ_NAME.match(req)
    return normalize(match.group(1)) if match else None


def _read_toml(path: Path) -> dict[str, Any]:
    try:
        return tomllib.loads(path.read_text())
    except tomllib.TOMLDecodeError as exc:
        raise GraphError(f"{path}: {exc}") from exc


def _requirements(data: dict[str, Any]) -> list[str]:
    project = data.get("project", {})
    reqs = list(project.get("dependencies", []))
    for extra in project.get("optional-dependencies", {}).values():
        reqs += extra
    for group in data.get("dependency-groups", {}).values():
        reqs += [r for r in group if isinstance(r, str)]  # skip {include-group = …}
    return reqs


class UvWorkspaceGraph(BaseGraph):
    kind = "uv workspace"

    @classmethod
    def detect(cls, root: Path) -> bool:
        path = root / "pyproject.toml"
        return path.is_file() and "workspace" in _read_toml(path).get("tool", {}).get("uv", {})

    @classmethod
    def load(cls, root: Path, codeowners: CodeOwners | None = None) -> UvWorkspaceGraph:
        workspace = _read_toml(root / "pyproject.toml")["tool"]["uv"]["workspace"]
        excluded = {p for pattern in workspace.get("exclude", []) for p in root.glob(pattern)}
        dirs = sorted(
            {
                d
                for pattern in workspace.get("members", [])
                for d in root.glob(pattern)
                if d.is_dir() and d not in excluded and (d / "pyproject.toml").is_file()
            }
        )
        manifests = {d: _read_toml(d / "pyproject.toml") for d in dirs}
        by_name: dict[str, str] = {}
        for d, data in manifests.items():
            name = data.get("project", {}).get("name")
            if not name:
                raise GraphError(f"{d / 'pyproject.toml'}: no [project] name")
            by_name[normalize(name)] = d.relative_to(root).as_posix()

        packages = []
        for d, data in manifests.items():
            path = d.relative_to(root).as_posix()
            deps = {
                by_name[n] for r in _requirements(data) if (n := requirement_name(r)) in by_name
            }
            deps.discard(path)
            sf_conf = data.get("tool", {}).get("sf", {})
            packages.append(
                Package(
                    path=path,
                    name=data["project"]["name"],
                    description=data["project"].get("description", ""),
                    depends_on=sorted(deps),
                    deployable=sf_conf.get("deployable", path.split("/")[0] in DEPLOYABLE_DIRS),
                    deploy_targets=_targets(d, sf_conf.get("deploy_targets", [])),
                )
            )
        return cls(root, packages, codeowners or CodeOwners.load(root))

    def is_global(self, path: str) -> bool:
        return path in UV_GLOBAL_FILES

    def test_command(self, pkgs: set[str]) -> list[str]:
        unknown = pkgs - set(self._packages)
        if unknown:
            raise GraphError(f"unknown packages: {', '.join(sorted(unknown))}")
        return ["uv", "run", "pytest", *sorted(pkgs)] if pkgs else ["uv", "run", "pytest"]

    def node_test_command(self, nodes: list[str]) -> list[str]:
        return ["uv", "run", "pytest", *nodes]

    def check_commands(self, files: list[str] | None = None) -> list[list[str]]:
        """`[tool.sf] checks` in the root pyproject.toml (commands run over the whole
        repo), else ruff's lint and format checks when the repo configures ruff."""
        root = _read_toml(self.root / "pyproject.toml")
        configured = root.get("tool", {}).get("sf", {}).get("checks")
        if configured is not None:
            return [shlex.split(c) for c in configured]
        if "ruff" not in root.get("tool", {}) and not any(
            (self.root / c).is_file() for c in RUFF_CONFIGS
        ):
            return []
        if files is None:
            targets: list[str] = []
        else:
            targets = sorted(f for f in files if f.endswith(PYTHON_SUFFIXES))
            if not targets:
                return []
        # --force-exclude: files named explicitly still honour ruff's excludes.
        return [
            ["uv", "run", "ruff", "check", "--force-exclude", *targets],
            ["uv", "run", "ruff", "format", "--check", "--force-exclude", *targets],
        ]


# ---- fallback --------------------------------------------------------------------------


class DirectoryGraph(BaseGraph):
    """No workspace format recognised: each top-level directory is a package."""

    kind = "top-level directories"

    @classmethod
    def load(cls, root: Path, codeowners: CodeOwners | None = None) -> DirectoryGraph:
        packages = [
            Package(path=d.name, name=d.name, deployable=False)
            for d in root.iterdir()
            if d.is_dir() and not d.name.startswith((".", "_")) and d.name not in NOT_PACKAGES
        ]
        return cls(root, packages, codeowners or CodeOwners.load(root))

    def test_command(self, pkgs: set[str]) -> list[str]:
        raise GraphError("no test command known for a repo without a workspace format")


PROVIDERS: list[type[UvWorkspaceGraph]] = [UvWorkspaceGraph]


def load_repo_graph(root: Path) -> BaseGraph:
    codeowners = CodeOwners.load(root)
    for provider in PROVIDERS:
        if provider.detect(root):
            return provider.load(root, codeowners)
    return DirectoryGraph.load(root, codeowners)
