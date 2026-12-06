from __future__ import annotations

import json
from pathlib import Path

import pytest

from sf.pipelines.planning.spec_validation import validate_spec
from sf.repo import CodeOwners, DirectoryGraph, GraphError, UvWorkspaceGraph, load_repo_graph
from sf.repo.graph import requirement_name

# ---- CODEOWNERS ------------------------------------------------------------------------

CODEOWNERS = """\
# Default owner
*                   @lead
*.md                @docs-team   # docs anywhere
/specs/             @org/product
apps/               @org/frontend
/services/api/      @api-dev @org/backend
docs/*              @writer
/vendor/
**/migrations/**    @dba
"""


@pytest.mark.parametrize(
    ("path", "owners"),
    [
        ("pyproject.toml", ["@lead"]),
        ("README.md", ["@docs-team"]),
        ("packages/core/NOTES.md", ["@docs-team"]),
        ("specs/12-tags/spec.md", ["@org/product"]),  # later rule beats *.md
        ("apps/web/main.py", ["@org/frontend"]),
        ("tools/apps/x.py", ["@org/frontend"]),  # unanchored: any depth
        ("services/api/app.py", ["@api-dev", "@org/backend"]),
        ("lib/services/api/app.py", ["@lead"]),  # anchored: root only
        ("docs/intro.txt", ["@writer"]),
        ("docs/guide/intro.txt", ["@lead"]),  # docs/* is direct children only
        ("vendor/lib.py", []),  # no owners: ownership cleared
        ("services/api/migrations/0001.sql", ["@dba"]),
    ],
)
def test_codeowners_last_match_wins(path: str, owners: list[str]) -> None:
    assert CodeOwners.parse(CODEOWNERS).owners(path) == owners


def test_codeowners_location_order(tmp_path: Path) -> None:
    assert CodeOwners.load(tmp_path).owners("x") == []
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs/CODEOWNERS").write_text("* @c\n")
    (tmp_path / "CODEOWNERS").write_text("* @b\n")
    assert CodeOwners.load(tmp_path).source == "CODEOWNERS"
    (tmp_path / ".github").mkdir()
    (tmp_path / ".github/CODEOWNERS").write_text("* @a\n")
    assert CodeOwners.load(tmp_path).owners("x") == ["@a"]


# ---- uv workspace ----------------------------------------------------------------------


def write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def member(root: Path, path: str, name: str, deps: list[str], **extra: str) -> None:
    sections = "".join(f"\n{k}\n{v}\n" for k, v in extra.items())
    write(
        root,
        f"{path}/pyproject.toml",
        f'[project]\nname = "{name}"\nversion = "0.1.0"\ndescription = "{name} package"\n'
        f"dependencies = {json.dumps(deps)}\n{sections}",
    )


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    """The playground's layout, plus a chain and an excluded member."""
    write(
        tmp_path,
        "pyproject.toml",
        '[project]\nname = "root"\nversion = "0"\n[tool.uv]\npackage = false\n'
        '[tool.uv.workspace]\nmembers = ["packages/*", "services/*", "apps/*"]\n'
        'exclude = ["packages/scratch"]\n',
    )
    write(tmp_path, ".github/CODEOWNERS", "* @ameliohin\n/services/ @org/backend\n")
    member(tmp_path, "packages/notes-core", "notes-core", [])
    member(tmp_path, "packages/notes_search", "Notes.Search", ["notes-core>=0.1"])
    member(tmp_path, "services/notes-api", "notes-api", ["notes-core", "fastapi[standard]>=0.115"])
    member(
        tmp_path,
        "apps/notes-cli",
        "notes-cli",
        [],
        **{"[project.optional-dependencies]": "search = [\"notes-search ; python_version>'3'\"]"},
    )
    member(
        tmp_path,
        "apps/admin",
        "admin",
        ["notes-api"],
        **{"[tool.sf]": "deployable = false"},
    )
    member(tmp_path, "packages/scratch", "scratch", [])
    (tmp_path / "apps/README-only").mkdir()  # matched by the glob, but no pyproject
    return tmp_path


def test_uv_workspace_packages(workspace: Path) -> None:
    graph = load_repo_graph(workspace)
    assert isinstance(graph, UvWorkspaceGraph)
    assert [(p.path, p.name, p.depends_on, p.owners, p.deployable) for p in graph.packages()] == [
        ("apps/admin", "admin", ["services/notes-api"], ["@ameliohin"], False),
        ("apps/notes-cli", "notes-cli", ["packages/notes_search"], ["@ameliohin"], True),
        ("packages/notes-core", "notes-core", [], ["@ameliohin"], False),
        ("packages/notes_search", "Notes.Search", ["packages/notes-core"], ["@ameliohin"], False),
        ("services/notes-api", "notes-api", ["packages/notes-core"], ["@org/backend"], True),
    ]


def test_dependents_and_affected(workspace: Path) -> None:
    graph = load_repo_graph(workspace)
    assert graph.dependents("packages/notes-core") == {
        "packages/notes_search", "apps/notes-cli", "services/notes-api", "apps/admin",
    }  # fmt: skip
    assert graph.dependents("apps/admin") == set()
    assert graph.affected(["services/notes-api/src/app.py"]) == {
        "services/notes-api", "apps/admin",
    }  # fmt: skip
    assert graph.affected(["README.md", "specs/1-x/spec.md"]) == set()
    assert graph.affected(["uv.lock"]) == {p.path for p in graph.packages()}
    assert graph.owner_of("apps/notes-cli/src/notes_cli/main.py").name == "notes-cli"  # type: ignore[union-attr]


def test_test_command_and_description(workspace: Path) -> None:
    graph = load_repo_graph(workspace)
    assert graph.test_command({"apps/admin", "packages/notes-core"}) == [
        "uv", "run", "pytest", "apps/admin", "packages/notes-core",
    ]  # fmt: skip
    with pytest.raises(GraphError, match="unknown packages: nope"):
        graph.test_command({"nope"})
    text = graph.describe()
    assert text.startswith("Repo graph (uv workspace, 5 packages):")
    assert (
        "| `services/notes-api` | notes-api | `packages/notes-core` | @org/backend | yes "
        "| notes-api package |" in text
    )


def test_check_commands(workspace: Path) -> None:
    assert load_repo_graph(workspace).check_commands(["a.py"]) == []  # no ruff configured
    root = workspace / "pyproject.toml"
    root.write_text(root.read_text() + "[tool.ruff]\nline-length = 100\n")
    graph = load_repo_graph(workspace)
    assert graph.check_commands(["b.py", "README.md", "a.pyi"]) == [
        ["uv", "run", "ruff", "check", "--force-exclude", "a.pyi", "b.py"],
        ["uv", "run", "ruff", "format", "--check", "--force-exclude", "a.pyi", "b.py"],
    ]
    assert graph.check_commands(["README.md"]) == []
    assert graph.check_commands() == [
        ["uv", "run", "ruff", "check", "--force-exclude"],
        ["uv", "run", "ruff", "format", "--check", "--force-exclude"],
    ]
    root.write_text(
        root.read_text() + '[tool.sf]\nchecks = ["make lint", "npm run \'fmt check\'"]\n'
    )
    assert load_repo_graph(workspace).check_commands(["a.py"]) == [
        ["make", "lint"], ["npm", "run", "fmt check"],
    ]  # fmt: skip


def test_spec_validation_uses_graph_paths(workspace: Path, spec_md: str) -> None:
    from sf.models.spec import parse_spec

    graph = load_repo_graph(workspace)
    spec = parse_spec(spec_md.replace("[apps/web, services/export]", "[apps/notes-cli, x/y]"))
    issues = validate_spec(spec, known_packages={p.path for p in graph.packages()})
    assert [(i.code, i.ref) for i in issues if i.code == "spec.unknown_package"] == [
        ("spec.unknown_package", "x/y")
    ]


def test_requirement_names() -> None:
    assert requirement_name("Foo_Bar.baz[extra]>=1 ; python_version>'3'") == "foo-bar-baz"
    assert requirement_name("  x") == "x"
    assert requirement_name("") is None


def test_broken_manifest_is_a_graph_error(workspace: Path) -> None:
    write(workspace, "apps/admin/pyproject.toml", "[project\n")
    with pytest.raises(GraphError, match=r"apps/admin/pyproject\.toml"):
        load_repo_graph(workspace)


# ---- fallback --------------------------------------------------------------------------


def test_fallback_is_top_level_directories(tmp_path: Path) -> None:
    for d in ("web", "api", "docs", ".github", "specs"):
        (tmp_path / d).mkdir()
    write(tmp_path, "CODEOWNERS", "* @me\n/api/ @backend\n")
    graph = load_repo_graph(tmp_path)
    assert isinstance(graph, DirectoryGraph)
    assert [(p.path, p.owners) for p in graph.packages()] == [
        ("api", ["@backend"]),
        ("web", ["@me"]),
    ]
    assert graph.affected(["api/x.go", "README.md"]) == {"api"}


def test_deploy_targets(workspace: Path) -> None:
    api = workspace / "services/notes-api/pyproject.toml"
    api.write_text(api.read_text() + '[tool.sf]\ndeploy_targets = ["staging", "production"]\n')
    cli = workspace / "apps/notes-cli/pyproject.toml"
    cli.write_text(cli.read_text() + '[tool.sf]\ndeploy_targets = ["staging"]\n')
    graph = load_repo_graph(workspace)
    api_pkg = graph.package("services/notes-api")
    assert api_pkg and api_pkg.deploy_targets == ["production", "staging"]
    # A core change reaches everything that depends on it: the API and, via search, the CLI.
    assert graph.deploy_targets(["packages/notes-core/src/x.py"]) == ["production", "staging"]
    assert graph.deploy_targets(["apps/notes-cli/src/main.py"]) == ["staging"]
    assert graph.deploy_targets(["docs/x.md"]) == []  # no CD applies
    assert "| yes (production, staging) |" in graph.describe()

    cli.write_text(cli.read_text().replace('["staging"]', '"staging"'))
    with pytest.raises(GraphError, match="deploy_targets"):
        load_repo_graph(workspace)
