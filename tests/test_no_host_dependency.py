"""Guard for issue #4: the package must never declare hermes-agent (the host).

A declared ``hermes-agent`` requirement lets ``pip install`` / ``uv pip
install`` resolve the host DOWN (v4.1.1 did this to production; 2026-10-09 it
broke ``hermes update`` on a production host). The floor is enforced at runtime instead.
Runtime deps are also lower-bound only: an upper cap can force a downgrade of
a package the host already provides.
"""
from __future__ import annotations

import ast
import re
try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
PYPROJECT = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))


def _name(req: str) -> str:
    return re.split(r"[\s<>=!~;\[@(]", req.strip(), maxsplit=1)[0].lower().replace("_", "-")


def _all_requirements() -> list[str]:
    project = PYPROJECT["project"]
    reqs = list(project.get("dependencies", []))
    for extra in project.get("optional-dependencies", {}).values():
        reqs.extend(extra)
    return reqs


def test_hermes_agent_not_in_runtime_dependencies() -> None:
    deps = PYPROJECT["project"]["dependencies"]
    assert not [d for d in deps if _name(d) in {"hermes-agent", "hermes"}], (
        "hermes-agent is the HOST and must not be a runtime dependency (#4)"
    )


def test_hermes_agent_not_in_any_extra() -> None:
    assert not [r for r in _all_requirements() if _name(r).startswith("hermes")]


def test_the_installer_has_no_packages_to_ask_about() -> None:
    """#137: hermes-agent 1.x asks, with no as the default, about a build-system block and about packages it doesn't bring."""
    assert "build-system" not in PYPROJECT
    assert {_name(d) for d in PYPROJECT["project"]["dependencies"]} == {"httpx", "aiohttp"}


def test_the_host_agrees_that_there_is_nothing_to_install() -> None:
    declarations = pytest.importorskip("pm.plugin_declarations")
    if not hasattr(declarations, "assess_workspace_membership"):
        pytest.skip("this host always asks")
    declaration = declarations.read_python_declaration(REPO_ROOT)
    assert declarations.assess_workspace_membership(declaration).reasons == ()


def test_the_code_imports_no_other_package() -> None:
    """``yaml`` only as the fallback for a host without ``hermes_yaml``, which brings it."""
    found = set()
    for path in (REPO_ROOT / "src/chatlytics_hermes").glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names = [a.name for a in node.names] if isinstance(node, ast.Import) else (
                [node.module or ""] if isinstance(node, ast.ImportFrom) and not node.level else [])
            found |= {(name.split(".")[0], path.name) for name in names}
    assert {f for f in found if f[0] in {"yaml", "ruamel", "jsonschema"}} == {("yaml", "host_yaml.py")}


def test_two_profiles_can_hold_two_versions() -> None:
    """hermes-agent 1.x builds one environment for all profiles. A package with a build-system block keeps its name there,
    so a second version of it stops every update."""
    assert "build-system" not in PYPROJECT


def test_runtime_dependencies_are_lower_bound_only() -> None:
    for dep in PYPROJECT["project"]["dependencies"]:
        assert not re.search(r"(<|==|~=|!=)", dep), (
            f"{dep!r}: runtime deps must be lower-bound only (>=) so the "
            "resolver can never downgrade a host package"
        )
        assert "@" not in dep, f"{dep!r}: no direct-URL requirements"
