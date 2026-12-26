"""Test runners beyond pytest (roadmap 4.3): JS/TS workspaces, `covers:` markers in more
languages, and `tests:` in `.factory/config.yaml` for any repo."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from sf.models.config import TestsConfig
from sf.repo import DirectoryGraph, GraphError, load_repo_graph
from sf.repo.graph import shown
from sf.repo.js import JsWorkspaceGraph, install_command, package_manager
from sf.repo.markers import find_markers


def write(root: Path, path: str, text: str) -> None:
    (root / path).parent.mkdir(parents=True, exist_ok=True)
    (root / path).write_text(text)


def manifest(root: Path, path: str, **data: Any) -> None:
    write(root, f"{path}/package.json" if path else "package.json", json.dumps(data))


@pytest.fixture
def js(tmp_path: Path) -> Path:
    """A pnpm workspace: core (Vitest), web (Jest, uses core), docs (no tests), legacy
    (excluded), and a stray package inside node_modules."""
    manifest(tmp_path, "", name="demo", private=True, scripts={"lint": "eslint .",
             "typecheck": "tsc -b"})  # fmt: skip
    write(tmp_path, "pnpm-workspace.yaml", 'packages:\n  - "packages/*"\n  - "apps/*"\n'
          '  - "!apps/legacy"\n')  # fmt: skip
    write(tmp_path, "pnpm-lock.yaml", "lockfileVersion: '9.0'\n")
    manifest(tmp_path, "packages/core", name="@demo/core", description="The core",
             scripts={"test": "vitest"})  # fmt: skip
    manifest(tmp_path, "apps/web", name="@demo/web", scripts={"test": "jest --ci"},
             dependencies={"@demo/core": "workspace:*", "react": "^19"},
             sf={"deploy_targets": ["production"]})  # fmt: skip
    manifest(tmp_path, "apps/docs", name="@demo/docs", sf={"deployable": False},
             scripts={"test": 'echo "Error: no test specified" && exit 1'})  # fmt: skip
    manifest(tmp_path, "apps/legacy", name="@demo/legacy")
    manifest(tmp_path, "packages/core/node_modules/x", name="x")
    return tmp_path


def test_a_js_workspace_s_packages_and_how_its_tests_run(js: Path) -> None:
    graph = load_repo_graph(js)
    assert isinstance(graph, JsWorkspaceGraph) and graph.manager == "pnpm"
    assert [(p.path, p.name, p.depends_on, p.deployable, p.deploy_targets)
            for p in graph.packages()] == [
        ("apps/docs", "@demo/docs", [], False, []),
        ("apps/web", "@demo/web", ["packages/core"], True, ["production"]),
        ("packages/core", "@demo/core", [], False, []),
    ]  # fmt: skip
    assert graph.affected(["packages/core/src/a.ts"]) == {"packages/core", "apps/web"}
    assert graph.affected(["pnpm-lock.yaml"]) == {"apps/docs", "apps/web", "packages/core"}
    assert graph.deploy_targets(["packages/core/src/a.ts"]) == ["production"]

    command = graph.test_command({"packages/core", "apps/web", "apps/docs"})
    assert command[:2] == ["sh", "-c"]
    line = shown(command)
    assert line.startswith("export CI=true ") and "; pnpm install --frozen-lockfile " in line
    # docs has only npm's placeholder script: skipped
    assert line.endswith("|| exit 1; s=0; (cd apps/web && pnpm run test) || s=1; "
                         "(cd packages/core && pnpm run test) || s=1; exit $s")  # fmt: skip
    with pytest.raises(GraphError, match="no `test` script in apps/docs"):
        graph.test_command({"apps/docs"})
    assert [shown(c).rsplit("; ", 1)[1] for c in graph.check_commands()] == [
        "pnpm run lint", "pnpm run typecheck"]  # fmt: skip
    assert graph.check_commands([]) == []
    assert "pnpm" in graph.test_runner()


def test_single_tests_with_each_runner_and_the_package_s_tests_otherwise(js: Path) -> None:
    graph = load_repo_graph(js)
    line = shown(graph.node_test_command([
        "packages/core/src/add.test.ts::adds (two) numbers",
        "packages/core/src/add.test.ts::handles zero",
        "packages/core/src/whole.test.ts",
        "apps/web/src/page.test.tsx::renders",
    ]))  # fmt: skip
    assert "(cd apps/web && npx --no jest src/page.test.tsx -t renders) || s=1" in line
    assert ("(cd packages/core && npx --no vitest run src/add.test.ts -t "
            "'adds \\(two\\) numbers|handles zero') || s=1") in line  # fmt: skip
    assert "(cd packages/core && npx --no vitest run src/whole.test.ts) || s=1" in line

    manifest(js, "packages/core", name="@demo/core", scripts={"test": "node --test"})
    graph = load_repo_graph(js)
    assert "(cd packages/core && node --test --test-name-pattern=one src/a.test.js)" in shown(
        graph.node_test_command(["packages/core/src/a.test.js::one"]))  # fmt: skip
    manifest(js, "packages/core", name="@demo/core", scripts={"test": "mocha"})
    fallback = shown(load_repo_graph(js).node_test_command(["packages/core/src/a.test.js::one"]))
    assert fallback.endswith("(cd packages/core && pnpm run test) || s=1; exit $s")


@pytest.mark.parametrize(
    ("files", "manager", "install"),
    [
        ({"pnpm-workspace.yaml": "packages: []"}, "pnpm",
         "pnpm install --config.lockfile=false --store-dir=/tmp/pnpm-store"),
        ({"yarn.lock": ""}, "yarn", "yarn install --frozen-lockfile"),
        ({"yarn.lock": "", ".yarnrc.yml": ""}, "yarn", "yarn install --immutable"),
        ({"package-lock.json": "{}"}, "npm", "npm ci --no-audit --no-fund"),
        ({}, "npm", "npm install --no-package-lock --no-audit --no-fund"),
        ({"package.json": '{"packageManager": "yarn@4.5.0"}'}, "yarn",
         "yarn install --no-lockfile"),
    ],
)  # fmt: skip
def test_the_package_manager_and_an_install_that_writes_no_lockfile(
    tmp_path: Path, files: dict[str, str], manager: str, install: str
) -> None:
    for name, text in files.items():
        write(tmp_path, name, text)
    assert package_manager(tmp_path) == manager
    assert install_command(tmp_path, manager) == install


def test_npm_and_yarn_workspaces(tmp_path: Path) -> None:
    manifest(tmp_path, "", name="r", workspaces={"packages": ["libs/*"]})
    manifest(tmp_path, "libs/a", name="a", devDependencies={"b": "*"}, scripts={"test": "jest"})
    manifest(tmp_path, "libs/b", name="b")
    manifest(tmp_path, "libs/c")  # no name: its path
    graph = load_repo_graph(tmp_path)
    assert [(p.path, p.name, p.depends_on) for p in graph.packages()] == [
        ("libs/a", "a", ["libs/b"]), ("libs/b", "b", []), ("libs/c", "libs/c", [])]  # fmt: skip
    assert "(cd libs/a && npm run test)" in shown(graph.test_command({"libs/a"}))
    manifest(tmp_path, "", name="r")  # no workspaces: not a JS workspace
    assert isinstance(load_repo_graph(tmp_path), DirectoryGraph)


def test_markers_in_javascript_typescript_and_go(tmp_path: Path) -> None:
    write(
        tmp_path,
        "web/src/a.test.ts",
        """\
describe("totals", () => {
  // covers: F-4/AC-1
  it.only("sums the 'rows'", async () => {
    expect(1).toBe(1);
  });
  test(`keeps order`, () => {
    // covers: F-4/AC-2
  });
});
""",
    )
    write(
        tmp_path,
        "svc/a_test.go",
        "package a\n\n// covers: F-4/AC-1\nfunc TestSum(t *testing.T) {}\n",
    )
    write(tmp_path, "web/src/b.test.js", "// covers: F-4/AC-3\nconst x = 1;\n")
    write(tmp_path, "web/node_modules/lib/x.test.js", "// covers: F-4/AC-1\ntest('x', () => {})\n")
    write(tmp_path, "web/dist/a.test.js", "// covers: F-4/AC-1\ntest('built', () => {})\n")
    assert find_markers(tmp_path, 4) == {
        "AC-1": ["svc/a_test.go::TestSum", "web/src/a.test.ts::sums the 'rows'"],
        "AC-2": ["web/src/a.test.ts::keeps order"],  # a marker inside the test
        "AC-3": ["web/src/b.test.js"],  # no test call: the whole file
    }


# ---- `tests:` in .factory/config.yaml --------------------------------------------------


def config(root: Path, text: str) -> None:
    write(root, ".factory/config.yaml", text)


def test_a_repo_says_how_its_tests_run(tmp_path: Path) -> None:
    for d in ("api", "web"):
        (tmp_path / d).mkdir()
    graph = load_repo_graph(tmp_path)
    with pytest.raises(GraphError, match=r"set `tests\.command` in \.factory/config\.yaml"):
        graph.test_command({"api"})
    config(
        tmp_path,
        """\
tests:
  setup: make deps
  command: make test PKGS="{packages}" NAMES='{names}' HOME=${HOME}
  single: go test -run {pattern} {files}
  checks: ["make lint", "make fmt-check"]
""",
    )
    graph = load_repo_graph(tmp_path)
    assert graph.test_command({"web", "api"}) == [
        "sh",
        "-c",
        "make deps && make test PKGS=\"api web\" NAMES='api web' HOME=${HOME}",
    ]
    assert graph.node_test_command(["api/a_test.go::TestA", "api/b_test.go::TestB (x)"]) == [
        "sh",
        "-c",
        "make deps && go test -run 'TestA|TestB \\(x\\)' api/a_test.go api/b_test.go",
    ]
    assert graph.check_commands(["api/x.go"]) == [
        ["sh", "-c", "make deps && make lint"],
        ["sh", "-c", "make deps && make fmt-check"],
    ]
    assert graph.check_commands([]) == []
    assert graph.test_runner().startswith("`make test")

    config(tmp_path, "tests:\n  command: make test {packages}\n")  # no `single`
    assert load_repo_graph(tmp_path).node_test_command(["api/a_test.go::TestA"]) == [
        "sh",
        "-c",
        "make test api",
    ]  # the package's tests


def test_setup_runs_before_a_provider_s_commands_too(tmp_path: Path) -> None:
    write(tmp_path, "pyproject.toml", '[project]\nname = "r"\n[tool.uv.workspace]\n'
          'members = ["libs/*"]\n')  # fmt: skip
    write(tmp_path, "libs/a/pyproject.toml", '[project]\nname = "a"\n')
    config(tmp_path, "tests:\n  setup: ./scripts/start-db\n")
    assert load_repo_graph(tmp_path).node_test_command(["libs/a/tests/t.py::test_x"]) == [
        "sh",
        "-c",
        "./scripts/start-db && uv run pytest libs/a/tests/t.py::test_x",
    ]


def test_a_broken_tests_config_is_named_where_tests_run(tmp_path: Path) -> None:
    (tmp_path / "api").mkdir()
    config(tmp_path, "tests:\n  command: make {target}\n")
    graph = load_repo_graph(tmp_path)  # the graph itself still loads
    assert [p.path for p in graph.packages()] == ["api"]
    with pytest.raises(GraphError, match=r"tests.command: .*unknown placeholder \{target\}"):
        graph.test_command({"api"})
    config(tmp_path, "tests: [\n")
    with pytest.raises(GraphError, match="isn't valid YAML"):
        load_repo_graph(tmp_path).node_test_command(["api/x::y"])


def test_the_config_s_placeholders() -> None:
    assert TestsConfig(command="x {packages}", single="y {tests} {files} {pattern}")
    with pytest.raises(ValidationError, match=r"unknown placeholder \{tests\} \(here: "
                       r"\{names\}, \{packages\}\)"):  # fmt: skip
        TestsConfig(command="x {tests}")
    with pytest.raises(ValidationError, match="unknown placeholder"):
        TestsConfig(checks=["lint {files}"])
    with pytest.raises(ValidationError, match="an empty command"):
        TestsConfig(setup="  ")
    assert TestsConfig(setup="echo ${HOME}").setup == "echo ${HOME}"  # the shell's, kept
