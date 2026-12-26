"""JavaScript and TypeScript monorepos (ARCHITECTURE.md §7): npm, pnpm or yarn workspaces.

The packages are the workspace members, each a directory with a `package.json`; one
depends on another when it lists it among its dependencies (any kind). A package's tests
are its `test` script, run with the repo's package manager after installing from the
lockfile. A single test (a `covers:` marker's) runs with Vitest's, Jest's or Node's own
runner when the package's `test` script uses one; otherwise the package's tests run.

`"sf": {"deployable": true, "deploy_targets": ["production"]}` in a package's
`package.json` marks it deployable, as `[tool.sf]` does in a uv workspace.
"""

from __future__ import annotations

import json
import shlex
from pathlib import Path
from typing import Any

import yaml

from sf.repo.codeowners import CodeOwners
from sf.repo.graph import DEPLOYABLE_DIRS, BaseGraph, GraphError, Package, name_pattern
from sf.repo.markers import split_node

GLOBAL_FILES = frozenset({
    "package.json", "package-lock.json", "pnpm-lock.yaml", "pnpm-workspace.yaml", "yarn.lock",
    ".yarnrc.yml", ".npmrc", ".nvmrc", ".node-version", "tsconfig.json", "tsconfig.base.json",
    "turbo.json", "nx.json",
})  # fmt: skip
"""Root files whose change affects every package."""
PNPM_STORE = "--store-dir=/tmp/pnpm-store"
"""Outside the repo: pnpm would otherwise put its store at the root of the checkout's disk."""
DEP_FIELDS = ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies")
NPM_DEFAULT_TEST = "no test specified"  # `npm init`'s placeholder script, which only fails
CHECK_SCRIPTS = ("lint", "typecheck", "type-check", "format:check")
"""Root scripts SF runs as the lint and format checks, when the repo has them."""
ENV = (
    "export CI=true NO_COLOR=1 FORCE_COLOR=0 npm_config_update_notifier=false"
    " pnpm_config_update_notifier=false"
)
"""Watch-mode runners (Vitest, Jest) run once, and the output agents read stays plain."""


def _json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text())
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise GraphError(f"{path}: {exc}") from exc
    if not isinstance(data, dict):
        raise GraphError(f"{path}: not a JSON object")
    return data


def _patterns(root: Path) -> list[str] | None:
    """The workspace globs, from `pnpm-workspace.yaml` or `package.json` `workspaces`."""
    pnpm = root / "pnpm-workspace.yaml"
    if pnpm.is_file():
        try:
            data = yaml.safe_load(pnpm.read_text()) or {}
        except yaml.YAMLError as exc:
            raise GraphError(f"{pnpm}: {exc}") from exc
        packages = data.get("packages") if isinstance(data, dict) else None
        return [p for p in packages or [] if isinstance(p, str)]
    manifest = root / "package.json"
    if not manifest.is_file():
        return None
    workspaces = _json(manifest).get("workspaces")
    if isinstance(workspaces, dict):  # yarn's {"packages": [...], "nohoist": [...]}
        workspaces = workspaces.get("packages")
    if not isinstance(workspaces, list):
        return None
    return [p for p in workspaces if isinstance(p, str)]


def package_manager(root: Path) -> str:
    """npm, pnpm or yarn: `packageManager` in package.json, else the lockfile."""
    declared = ""
    if (root / "package.json").is_file():
        declared = str(_json(root / "package.json").get("packageManager") or "")
    for name in ("pnpm", "yarn", "npm"):
        if declared.startswith(f"{name}@"):
            return name
    if (root / "pnpm-lock.yaml").is_file() or (root / "pnpm-workspace.yaml").is_file():
        return "pnpm"
    return "yarn" if (root / "yarn.lock").is_file() else "npm"


def install_command(root: Path, manager: str) -> str:
    """Installing exactly what the lockfile says. It never writes a lockfile, which would
    otherwise end up in the coder's change."""
    if manager == "pnpm":
        if (root / "pnpm-lock.yaml").is_file():
            return f"pnpm install --frozen-lockfile {PNPM_STORE}"
        return f"pnpm install --config.lockfile=false {PNPM_STORE}"
    if manager == "yarn":
        if not (root / "yarn.lock").is_file():
            return "yarn install --no-lockfile"
        modern = (root / ".yarnrc.yml").is_file()
        return "yarn install --immutable" if modern else "yarn install --frozen-lockfile"
    if (root / "package-lock.json").is_file():
        return "npm ci --no-audit --no-fund"
    return "npm install --no-package-lock --no-audit --no-fund"


def _runner(script: str) -> str | None:
    words = script.replace("&&", " ").split()
    for runner in ("vitest", "jest"):
        if runner in words or any(w.endswith(f"/{runner}") for w in words):
            return runner
    return "node" if "node" in words and "--test" in words else None


class JsWorkspaceGraph(BaseGraph):
    kind = "JS workspace"

    def __init__(self, root: Path, packages: list[Package], codeowners: CodeOwners,
                 scripts: dict[str, dict[str, str]], manager: str) -> None:  # fmt: skip
        super().__init__(root, packages, codeowners)
        self.scripts = scripts  # package path → its scripts ("." for the root)
        self.manager = manager
        self.install = install_command(root, manager)

    @classmethod
    def detect(cls, root: Path) -> bool:
        return _patterns(root) is not None

    @classmethod
    def load(cls, root: Path, codeowners: CodeOwners | None = None) -> JsWorkspaceGraph:
        patterns = _patterns(root) or []
        excluded = {d for p in patterns if p.startswith("!") for d in root.glob(p[1:])}
        dirs = sorted({
            d for p in patterns if not p.startswith("!") for d in root.glob(p)
            if d.is_dir() and d not in excluded and d != root and (d / "package.json").is_file()
            and "node_modules" not in d.relative_to(root).parts
        })  # fmt: skip
        manifests = {d: _json(d / "package.json") for d in dirs}
        by_name = {str(m.get("name") or d.relative_to(root).as_posix()): d.relative_to(root)
                   .as_posix() for d, m in manifests.items()}  # fmt: skip
        packages, scripts = [], {}
        for d, m in manifests.items():
            path = d.relative_to(root).as_posix()
            deps = {by_name[n] for f in DEP_FIELDS if isinstance(m.get(f), dict)
                    for n in m[f] if n in by_name} - {path}  # fmt: skip
            sf_conf = m.get("sf")
            sf: dict[str, Any] = sf_conf if isinstance(sf_conf, dict) else {}
            targets = sf.get("deploy_targets", [])
            if not isinstance(targets, list) or not all(isinstance(t, str) for t in targets):
                raise GraphError(f"{d / 'package.json'}: sf.deploy_targets must list names")
            packages.append(Package(
                path=path, name=str(m.get("name") or path),
                description=str(m.get("description") or ""), depends_on=sorted(deps),
                deployable=bool(sf.get("deployable", path.split("/")[0] in DEPLOYABLE_DIRS)),
                deploy_targets=sorted({t.strip() for t in targets if t.strip()}),
            ))  # fmt: skip
            scripts[path] = m.get("scripts") if isinstance(m.get("scripts"), dict) else {}
        root_scripts = _json(root / "package.json").get("scripts") if (
            root / "package.json").is_file() else None  # fmt: skip
        scripts["."] = root_scripts if isinstance(root_scripts, dict) else {}
        return cls(root, packages, codeowners or CodeOwners.load(root), scripts,
                   package_manager(root))  # fmt: skip

    def is_global(self, path: str) -> bool:
        return path in GLOBAL_FILES

    def _script(self, pkg: str, name: str = "test") -> str | None:
        script = self.scripts.get(pkg, {}).get(name)
        if not isinstance(script, str) or NPM_DEFAULT_TEST in script:
            return None
        return script

    def _each(self, steps: list[str]) -> list[str]:
        """Install, then every step even when one fails; failing if any did."""
        body = "; ".join(f"{step} || s=1" for step in steps)
        return ["sh", "-c", f"{ENV}; {self.install} || exit 1; s=0; {body}; exit $s"]

    def _tests(self, pkgs: set[str]) -> list[str]:
        chosen = sorted(pkgs) if pkgs else sorted(self._packages)
        tested = [p for p in chosen if self._script(p)]
        if not tested:
            raise GraphError(f"no `test` script in {', '.join(chosen) or 'any package'}")
        return self._each([f"(cd {shlex.quote(p)} && {self.manager} run test)" for p in tested])

    def _single(self, nodes: list[str]) -> list[str]:
        """Per package: its runner over the marked files, picking the named tests."""
        grouped: dict[str, dict[str, set[str]]] = {}
        for node in nodes:
            file, name = split_node(node)
            pkg = self.owner_of(file)
            if pkg is None:
                raise GraphError(f"{file} isn't in a workspace package")
            grouped.setdefault(pkg.path, {}).setdefault(file, set())
            if name:
                grouped[pkg.path][file].add(name)
        steps = []
        for pkg, files in sorted(grouped.items()):
            runner = _runner(self._script(pkg) or "")
            if runner is None:
                raise GraphError(f"{pkg}'s test script uses no runner SF can pick tests with")
            prefix = len(pkg) + 1
            named = {f[prefix:]: n for f, n in files.items() if n}
            whole = [f[prefix:] for f, n in files.items() if not n]
            groups: list[tuple[list[str], list[str]]] = []
            if named:  # one run over these files, picking the names
                groups.append((list(named), sorted(set[str]().union(*named.values()))))
            if whole:  # markers on whole files
                groups.append((whole, []))
            for rel, names in groups:
                run = self._run_files(runner, rel, names)
                steps.append(f"(cd {shlex.quote(pkg)} && {run})")
        return self._each(steps)

    @staticmethod
    def _run_files(runner: str, files: list[str], names: list[str]) -> str:
        quoted = shlex.join(sorted(files))
        pattern = shlex.quote(name_pattern(names)) if names else ""
        if runner == "vitest":
            return f"npx --no vitest run {quoted}" + (f" -t {pattern}" if names else "")
        if runner == "jest":
            return f"npx --no jest {quoted}" + (f" -t {pattern}" if names else "")
        return "node --test" + (f" --test-name-pattern={pattern}" if names else "") + f" {quoted}"

    def _checks(self, files: list[str] | None) -> list[list[str]]:
        if files is not None and not files:
            return []
        scripts = [s for s in CHECK_SCRIPTS if self._script(".", s)]
        if not scripts:
            return []
        return [["sh", "-c", f"{ENV}; {self.install} || exit 1; {self.manager} run {s}"]
                for s in scripts]  # fmt: skip

    def _runner(self) -> str:
        return f"each package's `test` script, with {self.manager} (`{self.install}` first)"
