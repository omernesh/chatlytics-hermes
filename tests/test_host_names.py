"""chatlytics-hermes#48: hermes-agent names that moved to another module."""

from __future__ import annotations

import importlib
import sys
from types import ModuleType
from typing import Any

import pytest

from chatlytics_hermes import host_names
from chatlytics_hermes.host_names import APPROVAL, CLARIFY, MCP_TOOL_NAME, host_attr
from tests._host_modules import host_module

NAMES = [
    (MCP_TOOL_NAME, "mcp_prefixed_tool_name"),
    (APPROVAL, "resolve_gateway_approval"),
    (CLARIFY, "resolve_gateway_clarify"),
]


@pytest.mark.parametrize("modules, attr", NAMES)
def test_the_host_has_it(modules: tuple[str, ...], attr: str) -> None:
    if modules is MCP_TOOL_NAME:
        host_module(*modules)  # an older host has neither
    assert callable(host_attr(modules, attr))


@pytest.mark.parametrize("gone", [0, 1])
@pytest.mark.parametrize("modules, attr", NAMES)
def test_one_of_the_two_names_is_enough(modules: tuple[str, ...], attr: str, gone: int, monkeypatch: pytest.MonkeyPatch) -> None:
    try:
        importlib.import_module(modules[1 - gone])
    except ImportError:
        pytest.skip("a host from before the move")
    monkeypatch.setitem(sys.modules, modules[gone], None)  # what a host without that module does
    assert callable(host_attr(modules, attr))


def test_the_documented_names_come_first() -> None:
    assert (APPROVAL[0], CLARIFY[0]) == ("tools.approval", "tools.clarify_gateway")


def test_the_order_and_the_error(monkeypatch: pytest.MonkeyPatch) -> None:
    old: Any = ModuleType("moved_old")
    old.thing = "old"
    monkeypatch.setitem(sys.modules, "moved_old", old)
    assert host_attr(("moved_new", "moved_old"), "thing") == "old"
    new: Any = ModuleType("moved_new")
    monkeypatch.setitem(sys.modules, "moved_new", new)
    assert host_attr(("moved_new", "moved_old"), "thing") == "old"  # there, but without the name
    new.thing = "new"
    assert host_attr(("moved_new", "moved_old"), "thing") == "new"
    with pytest.raises(ImportError, match="no other in moved_new or moved_old"):
        host_attr(("moved_new", "moved_old"), "other")


def test_no_module_is_imported_by_a_name_the_host_moved() -> None:
    """Read from the host's own list, so the next move that matters here fails this test."""
    from pathlib import Path
    import re

    moves = pytest.importorskip("hermes_agent.compat.moves").MOVES
    src = Path(host_names.__file__).parent
    text = "\n".join(p.read_text(encoding="utf-8") for p in src.glob("*.py") if p.name != "host_names.py")
    imported = set(re.findall(r"^\s*(?:from|import) ([\w.]+)", text, re.M))
    assert sorted(imported & set(moves)) == []
