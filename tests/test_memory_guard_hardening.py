"""The follow-ups to the memory guard's review (chatlytics-hermes#50), against the host's real memory store."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from chatlytics_hermes import memory_strip, read_scope
from chatlytics_hermes.memory_strip import CHAT_LIMIT_MARKER
from tests.test_memory_strip import KEEPS_MEMORY, _chat_request, _fp3_hook, _prompt, _stripped_turn
from tests.test_trigger_context import ENVELOPES

LIMIT = 200
CONTEXT_LINE = "memory_entry_holds_a_context_line"


def _reason(ret: Optional[Dict[str, str]]) -> Optional[str]:
    return None if ret is None else ret["message"].split("(", 1)[1].split(")", 1)[0]


# --- 1: a call that can't be checked, inside the wrapper -------------------------------------------


@pytest.mark.parametrize("tool", ["memory", "tool_call"])
def test_a_memory_write_too_deep_to_check_is_refused(tool: str) -> None:
    content: List[Any] = []
    for _ in range(200_000):
        content = [content]
    args: Dict[str, Any] = {"action": "add", "content": content}
    try:
        ret = _fp3_hook(tool, args if tool == "memory" else {"calls": [{"name": "memory", "arguments": args}]})
        assert _reason(ret) == CONTEXT_LINE
    finally:
        while content:  # taken apart by hand: freeing it whole can exhaust the C stack
            content = content.pop()


# --- 2a: a marker behind JSON escapes ---------------------------------------------------------------


ESCAPED = "".join(f"\\u{ord(c):04x}" for c in CHAT_LIMIT_MARKER)


@pytest.mark.parametrize("operations", [
    f'[{{"action": "add", "content": "{ESCAPED} x"}}]',
    f'{{"action": "add", "content": "{ESCAPED} x"}}',
    [f'{{"action": "add", "content": "{ESCAPED} x"}}'],
])
def test_a_marker_behind_json_escapes_is_refused(operations: Any) -> None:
    assert CHAT_LIMIT_MARKER not in json.dumps(operations, ensure_ascii=False)  # the control
    assert _reason(_fp3_hook("memory", {"target": "memory", "operations": operations})) == CONTEXT_LINE


def test_plain_operations_as_a_string_still_run() -> None:
    assert _fp3_hook("memory", {"operations": '[{"action": "add", "content": "likes tea"}]'}) is None
    assert _fp3_hook("memory", {"operations": "not json"}) is None  # the host's to refuse


# --- the store ---------------------------------------------------------------------------------------


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """``store(entries)``: the host's own store on a fresh home, with small limits."""
    memory_tool = pytest.importorskip("tools.memory_tool")
    if not hasattr(memory_tool, "load_on_disk_store"):
        pytest.skip("this host's store can't be read from here")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "config.yaml").write_text(f"memory:\n  memory_char_limit: {LIMIT}\n  user_char_limit: {LIMIT}\n", "utf-8")

    def fill(entries: List[str], target: str = "memory") -> Any:
        loaded = memory_tool.load_on_disk_store()
        assert (loaded.memory_char_limit, loaded.user_char_limit) == (LIMIT, LIMIT)
        for entry in entries:
            assert loaded.add(target, entry)["success"] is True
        return loaded

    yield fill
    read_scope._bound.clear()
    read_scope._scopes.clear()


async def _owner_turn() -> None:
    owner = await _prompt(KEEPS_MEMORY["owner DMs the bot"])
    memory_strip.llm_request_middleware(request=_chat_request(owner), turn_id="t", session_id="s-own", task_id="s-own")


def _own(args: Dict[str, Any]) -> Optional[str]:
    return _reason(_fp3_hook("memory", args, "s-own"))


# --- 2b: a marker spliced from clean pieces ---------------------------------------------------------


HALF = CHAT_LIMIT_MARKER.replace("Chat", "Chaq", 1)


@pytest.mark.parametrize("shape", ["one change", "a batch", "in the wrapper", "add and patch in one batch", "two patches"])
async def test_a_patch_that_completes_a_marker_is_refused(store: Any, shape: str) -> None:
    assert HALF != CHAT_LIMIT_MARKER
    await _owner_turn()
    if shape != "add and patch in one batch":
        store([f"{HALF} only"])
    patch = {"action": "patch", "old_text": "Chaq", "content": "Chat"}
    if shape == "one change":
        assert _own({"target": "memory", **patch}) == CONTEXT_LINE
    elif shape == "a batch":
        assert _own({"target": "memory", "operations": [patch]}) == CONTEXT_LINE
    elif shape == "in the wrapper":
        call = {"calls": [{"name": "memory", "arguments": {"target": "memory", "operations": [patch]}}]}
        assert _reason(_fp3_hook("tool_call", call, "s-own")) == CONTEXT_LINE
    elif shape == "two patches":
        steps = [{"action": "patch", "old_text": "Chaq", "content": "ChZ"}, {"action": "patch", "old_text": "ChZ", "content": "Chat"}]
        assert _own({"target": "memory", "operations": steps[:1]}) is None
        assert _own({"target": "memory", "operations": steps}) == CONTEXT_LINE
    else:
        assert _own({"target": "memory", "operations": [{"action": "add", "content": f"{HALF} only"}, patch]}) == CONTEXT_LINE


async def test_an_ordinary_patch_runs_and_a_planted_entry_can_be_cleaned_up(store: Any) -> None:
    store(["likes tea", f"{CHAT_LIMIT_MARKER} planted"])
    await _owner_turn()
    assert _own({"target": "memory", "action": "patch", "old_text": "tea", "content": "coffee"}) is None
    assert _own({"target": "memory", "action": "patch", "old_text": "planted", "content": "old"}) is None
    assert _own({"target": "memory", "action": "patch", "old_text": CHAT_LIMIT_MARKER, "content": "gone"}) is None
    assert _own({"target": "memory", "action": "remove", "old_text": "planted"}) is None


async def test_a_turn_that_may_not_patch_gets_one_answer_whatever_the_entry_holds(store: Any) -> None:
    store([f"{HALF} only"])
    await _stripped_turn(ENVELOPES["third_party_dm"])
    answers = [_fp3_hook("memory", {"target": "memory", "action": "patch", "old_text": old, "content": "Chat"})
               for old in ("Chaq", "not there")]
    assert answers[0] == answers[1] and _reason(answers[0]) == "memory_change_not_on_this_turn"


# --- 3: a full store must not tell which entries it holds -------------------------------------------


STORED = "s" * 90
NEW = "n" * 90


def _add_calls(content: str) -> Dict[str, Any]:
    add = {"action": "add", "content": content}
    return {
        "one add": ("memory", {"target": "memory", **add}),
        "a batch": ("memory", {"target": "memory", "operations": [add]}),
        "in the wrapper": ("tool_call", {"calls": [{"name": "memory", "arguments": {"target": "memory", **add}}]}),
    }


@pytest.mark.parametrize("shape", list(_add_calls("")))
async def test_a_full_store_answers_the_same_for_a_stored_and_a_new_entry(store: Any, shape: str) -> None:
    loaded = store([STORED, "x" * 90])
    # The control: the host tells them apart.
    assert loaded.add("memory", STORED)["success"] is True and loaded.add("memory", NEW)["success"] is False
    await _stripped_turn(ENVELOPES["third_party_dm"])
    answers = [_fp3_hook(*_add_calls(content)[shape]) for content in (STORED, NEW)]
    assert answers[0] == answers[1] and _reason(answers[0]) == "memory_has_no_room"
    # The other file has room, and the owner's own turn keeps the host's answers.
    assert _fp3_hook("memory", {"target": "user", "action": "add", "content": NEW}) is None
    await _owner_turn()
    assert _own({"target": "memory", "action": "add", "content": NEW}) is None


async def test_adds_that_fit_alone_but_not_together_are_refused(store: Any) -> None:
    store([STORED])
    await _stripped_turn(ENVELOPES["third_party_dm"])
    adds = [{"action": "add", "content": c * 60} for c in "ab"]
    assert _fp3_hook("memory", {"target": "memory", "operations": adds[:1]}) is None
    wrapped = {"calls": [{"name": "memory", "arguments": {"target": "memory", **add}} for add in adds]}
    for name, args in (("memory", {"target": "memory", "operations": adds}), ("tool_call", wrapped)):
        assert _reason(_fp3_hook(name, args)) == "memory_has_no_room"


async def test_an_add_that_fits_exactly_runs(store: Any) -> None:
    store([STORED])
    await _stripped_turn(ENVELOPES["third_party_dm"])
    room = LIMIT - len(STORED) - len("\n§\n")
    assert _fp3_hook("memory", {"target": "memory", "action": "add", "content": f" {'a' * room} "}) is None
    assert _reason(_fp3_hook("memory", {"target": "memory", "action": "add", "content": "a" * (room + 1)})) == "memory_has_no_room"


async def test_a_store_that_cannot_be_read_refuses_the_change(store: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    await _stripped_turn(ENVELOPES["third_party_dm"])

    def broken() -> Any:
        raise OSError("no store")

    monkeypatch.setattr("tools.memory_tool.load_on_disk_store", broken)
    assert _reason(_fp3_hook("memory", {"target": "memory", "action": "add", "content": "tea"})) == "memory_change_not_checked"
    assert _fp3_hook("web_search", {"query": "tea"}) is None


# --- 4: a broken config.yaml is said out loud -------------------------------------------------------


@pytest.mark.parametrize("text, told", [
    ("agent:\n  system_prompt: ok\n  token: hunter2: [\n", "not valid YAML at line 3"),
    ("- just\n- hunter2\n", "not a mapping"),
    ("", None), ("agent:\n  system_prompt: ok\n", None), (None, None),
])
def test_a_broken_config_gives_a_warning_without_its_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, text: Optional[str], told: Optional[str],
) -> None:
    run = pytest.importorskip("gateway.run")
    if told is None:
        pytest.importorskip("hermes_cli.personality")  # a host without it always warns
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(run, "_hermes_home", tmp_path)
    monkeypatch.delenv("HERMES_EPHEMERAL_SYSTEM_PROMPT", raising=False)
    if text is not None:
        (tmp_path / "config.yaml").write_text(text, "utf-8")
    with caplog.at_level(logging.WARNING, logger="chatlytics_hermes.memory_strip"):
        assert memory_strip.check_operator_prompts(None) == []
    lines = [r.getMessage() for r in caplog.records if r.name == "chatlytics_hermes.memory_strip"]
    if told is None:
        assert lines == []
    else:
        assert len(lines) == 1 and told in lines[0] and "hunter2" not in lines[0]
