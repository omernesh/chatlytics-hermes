"""What hermes-agent's guides for plugins and platforms ask for (adding-platform-adapters.md, plugins/index.md)."""

from __future__ import annotations

import ast
import json
import logging
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, List

import pytest

from chatlytics_hermes import host_uses, log_ids, small_files
from chatlytics_hermes import loaded as loaded_mod
from chatlytics_hermes.log_ids import log_id
from tests.test_media_coalesce import _adapter as _holding_adapter
from tests.test_media_coalesce import _env, _settle
from tests.test_stream import TOKEN_A, FakeServer, _adapter, server  # noqa: F401

SRC = Path(small_files.__file__).parent
CHAT = "12025550151@c.us"


# --- the log ----------------------------------------------------------------------------------------------------------

#: How the plugin's code calls an id that can hold a phone number.
_IDS = {"chat_id", "session_key", "message_id", "target", "sender", "entity_jid", "sender_jid", "chat_raw", "owner"}


def _names_an_id(node: ast.AST) -> bool:
    if isinstance(node, ast.Name):
        return node.id in _IDS
    if isinstance(node, ast.Attribute):
        return node.attr in _IDS
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get" and node.args:
        return isinstance(node.args[0], ast.Constant) and node.args[0].value in _IDS | {"messageId", "chatId"}
    return False


def test_no_line_above_debug_names_a_chat() -> None:
    """A direct chat's id is a phone number."""
    found: List[str] = []
    for file in SRC.glob("*.py"):
        for call in ast.walk(ast.parse(file.read_text("utf-8"))):
            if (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
                    and call.func.attr in ("info", "warning", "error", "exception", "critical")
                    and isinstance(call.func.value, ast.Name) and call.func.value.id == "logger"):
                found += [f"{file.name}:{arg.lineno}" for arg in call.args[1:] if _names_an_id(arg)]
    assert found == [], "use log_ids.log_id()"


def test_the_same_chat_has_the_same_hash_and_debug_says_which(caplog: pytest.LogCaptureFixture) -> None:
    log_ids._told.clear()
    with caplog.at_level(logging.INFO, logger="chatlytics_hermes"):
        first = log_id(CHAT)
    assert first == log_id(CHAT) != log_id("12025550152@c.us") and "0151" not in first and caplog.text == ""
    with caplog.at_level(logging.DEBUG, logger="chatlytics_hermes"):
        log_id(CHAT), log_id(CHAT)
    assert [r.getMessage() for r in caplog.records] == [f"{first} in the log is {CHAT}"]


# --- one gateway for each token ---------------------------------------------------------------------------------------

_OTHER_GATEWAY = """
import sys, time
from gateway import status
status._build_pid_record = (lambda make: lambda: {**make(), "kind": "hermes-gateway"})(status._build_pid_record)
ok, _ = status.acquire_scoped_lock("chatlytics-bot-token", sys.argv[1], metadata={"platform": "chatlytics", "owner_kind": "process"})
print("locked" if ok else "refused", flush=True)
sys.stdin.read()
"""


@pytest.mark.parametrize("home", ["another", "own"])  # its own: the old process after a restart
async def test_a_second_gateway_with_the_same_token_says_so(server: FakeServer, tmp_path: Any, monkeypatch: Any, home: str) -> None:  # noqa: F811
    monkeypatch.setenv("HERMES_GATEWAY_LOCK_DIR", str(tmp_path / "locks"))
    env = {**os.environ, **({"HERMES_HOME": str(tmp_path / "other")} if home == "another" else {})}
    other = subprocess.Popen(
        [sys.executable, "-c", _OTHER_GATEWAY, TOKEN_A], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=env)
    try:
        assert other.stdout.readline().strip() == "locked"
        adapter, _ = _adapter(server)
        assert await adapter.connect() is False
        assert not adapter.is_connected and adapter.has_fatal_error and "Chatlytics bot token" in adapter.fatal_error_message
        # hermes-agent has to try again. It takes a code that ends in "_lock" as final when it starts.
        assert adapter.fatal_error_retryable and adapter.fatal_error_code == "chatlytics_token_in_use"
        assert adapter._client is None and adapter._poll_task is None
        await adapter.disconnect()
    finally:
        other.communicate("")
    # It is gone, so the next try works, and a clean end lets the next one in.
    for _ in range(2):
        adapter, _ = _adapter(server)
        assert await adapter.connect() is True
        assert adapter.is_connected and not adapter.has_fatal_error
        await adapter.disconnect()
        assert not adapter.is_connected and adapter._platform_lock_identity is None


# --- the life of a connection -----------------------------------------------------------------------------------------


async def test_the_status_file_and_other_plugins_hear_of_the_connection(server: FakeServer, monkeypatch: Any) -> None:  # noqa: F811
    adapter, _ = _adapter(server)
    said: List[str] = []
    monkeypatch.setattr(adapter, "_write_runtime_status_safe", lambda context, **_kw: said.append(context))
    monkeypatch.setattr(adapter, "_wire_plugin_handlers", lambda native: said.append(f"handlers {native}"), raising=False)
    await adapter.connect()
    await adapter.disconnect()
    assert said == ["connected", "handlers None", "disconnected"]


async def test_a_held_message_keeps_the_host_from_stopping() -> None:
    adapter = _holding_adapter()

    async def _take(_event: Any) -> None:
        return None

    adapter.handle_message = _take  # type: ignore[assignment]
    assert adapter.holds_unadmitted_input() is False
    await adapter._dispatch_envelope(_env("[media] video", media=True))
    assert adapter.holds_unadmitted_input() is True
    await _settle()
    assert adapter.holds_unadmitted_input() is False


# --- the plugin's files -----------------------------------------------------------------------------------------------


@pytest.fixture
def old_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    return tmp_path


def _own_folder(home: Path) -> Path:
    pytest.importorskip("plugins.plugin_storage")
    return home / "plugin-data" / "chatlytics"


def test_a_file_from_before_moves_to_the_plugins_own_folder(old_home: Path) -> None:
    own = _own_folder(old_home)
    (old_home / "x.json").write_text('{"a": 1}')
    path = small_files.data_file("x.json")
    assert path == own / "x.json" and json.loads(path.read_text()) == {"a": 1} and not (old_home / "x.json").exists()
    (old_home / "x.json").write_text('{"old": 1}')  # an older version ran once more
    assert json.loads(small_files.data_file("x.json").read_text()) == {"a": 1}


def test_a_host_without_plugin_folders_keeps_them_in_the_home(old_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "plugins.plugin_storage", None)
    assert small_files.data_file("x.json") == old_home / "x.json"


def test_the_doctor_knows_a_gateway_that_wrote_to_the_home(old_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _own_folder(old_home)
    monkeypatch.setattr(loaded_mod, "_folders", small_files.folders)
    (old_home / loaded_mod._name(77)).write_text('{"pid": 77, "code": "abc"}')
    assert loaded_mod._written_down(77)["code"] == "abc"


# --- what isn't in the guides -----------------------------------------------------------------------------------------


@pytest.fixture
def _not_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(host_uses, "_reported", False)


def test_this_host_still_has_everything(_not_reported: None) -> None:
    """It fails on a new hermes-agent that dropped something. Look for a documented way, then change USES."""
    assert host_uses.missing(_holding_adapter()) == []


def test_something_gone_is_said_once(_not_reported: None, monkeypatch: Any, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setattr("chatlytics_hermes.diagnostics.installed_hermes_agent_version", lambda: "1.2.0")
    monkeypatch.setattr(host_uses, "USES", (("os:no_such_name", "nothing works"), ("no_such_module:x", "nor this"), ("os:getpid", "-")))
    with caplog.at_level(logging.WARNING, logger="chatlytics_hermes"):
        host_uses.report(None)
        host_uses.report(None)
    assert [r.getMessage() for r in caplog.records] == [
        "chatlytics: this hermes-agent has no os.no_such_name any more, so nothing works. Update the chatlytics plugin.",
        "chatlytics: this hermes-agent has no no_such_module.x any more, so nor this. Update the chatlytics plugin.",
    ]


def test_a_reload_by_the_host_keeps_open_questions() -> None:
    """An update reloads the plugin in the running gateway. A question asked before it is still answered after it."""
    from types import SimpleNamespace

    from chatlytics_hermes import adapter as adapter_mod

    loader = pytest.importorskip("hermes_cli.plugins_loader").PluginLoaderMixin
    manifest = SimpleNamespace(path=str(SRC.parents[1]), key="chatlytics", name="chatlytics")
    adapter_mod._LEFT_QUESTIONS["q-reload"] = {"kind": "approval"}
    before = {name: mod for name, mod in sys.modules.items() if name.split(".")[0] == "hermes_plugins"}
    try:
        first = loader._load_directory_module(None, manifest, module_name="hermes_plugins.chatlytics")
        second = loader._load_directory_module(None, manifest, module_name="hermes_plugins.chatlytics")
        assert first is not second, "the host really loaded it again"
        assert sys.modules[second.register.__module__].__name__.startswith("chatlytics_hermes")
        assert sys.modules["chatlytics_hermes.adapter"]._LEFT_QUESTIONS is adapter_mod._LEFT_QUESTIONS
        assert "q-reload" in adapter_mod._LEFT_QUESTIONS
    finally:
        adapter_mod._LEFT_QUESTIONS.pop("q-reload", None)
        for name in [n for n in sys.modules if n.split(".")[0] == "hermes_plugins"]:
            del sys.modules[name]
        sys.modules.update(before)
