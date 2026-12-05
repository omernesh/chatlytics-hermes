"""Hermes modules the plugin imports that moved upstream.

Hermes v0.23.6 moved ``tools.mcp_tool_schema`` to ``tools.mcp.schema``. The old name still resolves only
through the host's compat finder (``hermes_agent.compat``), which the gateway's bootstrap installs and which
upstream keeps through v0.26. Upstream's own tests run that finder with ``strict=True`` so an old name fails
to import; these tests do the same, so the plugin can't fall back on an alias that a later Hermes removes.
"""
from __future__ import annotations

import importlib
import importlib.abc
import sys
import types
from typing import Any

import pytest

from chatlytics_hermes import read_scope
from tests._fixtures import host_mcp_tool_name

OLD = "tools.mcp_tool_schema"


class _RefuseOld(importlib.abc.MetaPathFinder):
    """What ``hermes_agent.compat.finder.Finder(MOVES, strict=True)`` does to a moved name."""

    def find_spec(self, fullname: str, path: Any = None, target: Any = None) -> None:
        if fullname == OLD:
            raise ImportError(f"{fullname} has moved: import tools.mcp.schema", name=fullname)
        return None


def _strict_finder() -> importlib.abc.MetaPathFinder:
    try:
        from hermes_agent.compat.finder import Finder
        from hermes_agent.compat.moves import MOVES
    except ImportError:
        return _RefuseOld()
    return Finder(MOVES, strict=True)


@pytest.fixture
def old_names_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delitem(sys.modules, OLD, raising=False)
    monkeypatch.setattr(sys, "meta_path", [_strict_finder(), *sys.meta_path])
    try:
        importlib.import_module(OLD)
    except ImportError:
        return
    pytest.skip(f"host predates the move: {OLD} is still a real module here")


def _fake(monkeypatch: pytest.MonkeyPatch, name: str, fn: Any) -> None:
    module = types.ModuleType(name)
    module.mcp_prefixed_tool_name = fn  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, name, module)


def _new_name(server: str, tool: str) -> str:
    return f"new:{server}:{tool}"


def _old_name(server: str, tool: str) -> str:
    return f"old:{server}:{tool}"


def test_the_moved_module_is_read_first(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "tools.mcp", types.ModuleType("tools.mcp"))
    _fake(monkeypatch, "tools.mcp.schema", _new_name)
    _fake(monkeypatch, OLD, _old_name)
    assert read_scope.host_mcp_tool_name() is _new_name


def test_a_host_before_the_move_still_resolves(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "tools.mcp.schema", None)  # what an import of a missing module sees
    _fake(monkeypatch, OLD, _old_name)
    assert read_scope.host_mcp_tool_name() is _old_name


def test_a_host_with_neither_raises_import_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "tools.mcp.schema", None)
    monkeypatch.setitem(sys.modules, OLD, None)
    with pytest.raises(ImportError):
        read_scope.host_mcp_tool_name()


def test_the_real_host_resolves_without_the_old_name(old_names_refused: None) -> None:
    tool_name = host_mcp_tool_name()  # skips on a host older than the move: only the old name exists there
    assert tool_name("lextrove", "list_messages") == "mcp__lextrove__list_messages"


def test_a_cut_name_that_is_not_a_hub_write_is_read_without_the_old_name(old_names_refused: None) -> None:
    tool_name = host_mcp_tool_name()
    registry = pytest.importorskip("tools.registry").registry
    server = "an_operator_chosen_server_with_a_very_long_name_indeed"
    cut = tool_name(server, "list_messages_with_a_long_name")
    assert read_scope._CUT_MCP_NAME.fullmatch(cut), cut
    registry.register(name=cut, toolset=f"mcp-{server}", handler=lambda *_a, **_k: "{}", schema={
        "name": cut, "description": "x", "parameters": {"type": "object", "properties": {}},
    })
    try:
        # With the host's name function unreachable this fell into the except and read as a hub write.
        assert read_scope._hub_write_tool(cut) is False
    finally:
        registry.deregister(cut)
