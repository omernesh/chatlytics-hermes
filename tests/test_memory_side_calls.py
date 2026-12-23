"""MoA and compaction through the host's own code: no owner memory on a turn without it (chatlytics-hermes#49).

Only the model call is replaced. Skips on a host without ``llm_request`` middleware, where such turns are refused.
"""

from __future__ import annotations

import contextvars
import json
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional

import pytest

from chatlytics_hermes import memory_strip, read_scope
from tests.test_memory_strip_real_agent import host  # noqa: F401 -- a fixture

CHAT, PROFILE = "120363000000000101@g.us", ""
SECRETS = ("probe-memory-entry", "probe-user-entry", "probe-recalled-entry")
STORED, NOTES = "SEC-STORED", "SEC-NOTES"


def _answer(text: str) -> Any:
    message = SimpleNamespace(content=text, tool_calls=None, reasoning_content=None, reasoning=None)
    return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="stop")], usage=None, model="m")


@pytest.fixture(autouse=True)
def _guarded(host: Any) -> None:  # noqa: F811
    assert memory_strip.guard_side_calls() is None


# --- MoA ---------------------------------------------------------------------------


@pytest.fixture
def moa(monkeypatch: pytest.MonkeyPatch) -> Any:
    from agent import moa_loop

    sent: List[str] = []

    def call_llm(**kwargs: Any) -> Any:
        sent.append(json.dumps(kwargs.get("messages"), ensure_ascii=False))
        return _answer("advice")

    preset = {"reference_models": [{"provider": "openrouter", "model": "a/b"}],
              "aggregator": {"provider": "openrouter", "model": "c/d"}}
    monkeypatch.setattr(moa_loop, "call_llm", call_llm)
    monkeypatch.setattr(moa_loop, "_resolve_preset_cached", lambda _name: (preset, {}))
    monkeypatch.setattr(moa_loop, "_slot_runtime", lambda slot: {
        **slot, "base_url": "https://x.test", "api_key": "k", "api_mode": "chat_completions"})
    return SimpleNamespace(completions=moa_loop.MoAClient("p").chat.completions, sent=sent)


def _moa_messages(summoned: bool) -> List[Dict[str, Any]]:
    messages = [dict(m) for m in memory_strip._probe_request()["messages"]]
    if not summoned:
        lines = messages[0]["content"].splitlines()
        messages[0]["content"] = "\n".join(l for l in lines if not l.startswith(memory_strip.TURN_CONTEXT_MARKER))
    return messages


def test_moa_reference_and_aggregator_calls_get_no_memory(moa: Any) -> None:
    prepared = moa.completions.prepare(_moa_messages(True))
    moa.completions.create(messages=prepared["messages"], _moa_prepared_request=prepared)
    assert len(moa.sent) >= 2  # A reference model and the aggregator.
    text = "\n".join(moa.sent)
    assert "probe-user-text" in text and not [s for s in SECRETS if s in text]


def test_a_rebased_moa_request_gets_no_memory(moa: Any) -> None:
    prepared = moa.completions.prepare(_moa_messages(True))
    rebased = json.dumps(moa.completions.rebase_prepared_request(prepared, _moa_messages(True))["messages"])
    assert "probe-user-text" in rebased and not [s for s in SECRETS if s in rebased]


def test_moa_keeps_the_memory_of_any_other_turn(moa: Any) -> None:
    messages = _moa_messages(False)
    prepared = moa.completions.prepare(messages)
    assert "probe-memory-entry" in json.dumps(prepared["messages"])


def test_a_moa_request_that_cannot_be_stripped_is_locked_down(moa: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(_request: Any) -> Any:
        raise RuntimeError("drift")

    monkeypatch.setattr(memory_strip, "strip_summoned_request", broken)
    text = json.dumps(moa.completions.prepare(_moa_messages(True))["messages"]) + "".join(moa.sent)
    assert not [s for s in SECRETS if s in text] and "probe-persona" not in text


# --- compaction ----------------------------------------------------------------------

TURNS = [
    {"role": "user", "content": "please note the plan"},
    {"role": "assistant", "content": "", "tool_calls": [
        {"id": "c1", "type": "function", "function": {"name": "memory", "arguments": "{}"}}]},
    {"role": "tool", "tool_call_id": "c1", "content": json.dumps(
        {"success": False, "error": "x", "current_entries": [STORED]})},
    {"role": "assistant", "content": "", "tool_calls": [
        {"id": "c2", "type": "function", "function": {"name": "web_search", "arguments": "{}"}}]},
    {"role": "tool", "tool_call_id": "c2", "content": "public-result"},
    {"role": "assistant", "content": "noted"},
]


@pytest.fixture
def compressor(monkeypatch: pytest.MonkeyPatch) -> Any:
    from agent import context_compressor

    sent: List[str] = []

    def call_llm(**kwargs: Any) -> Any:
        sent.append(json.dumps(kwargs["messages"], ensure_ascii=False))
        return _answer("## Active Task\nnone")

    monkeypatch.setattr(context_compressor, "call_llm", call_llm)
    built = context_compressor.ContextCompressor(
        model="m", base_url="http://127.0.0.1:9/v1", api_key="x", provider="custom",
        config_context_length=128000, quiet_mode=True)
    return SimpleNamespace(engine=built, sent=sent)


def _in_chat(platform: Optional[str], scope: Any, run: Callable[[], Any], monkeypatch: pytest.MonkeyPatch) -> Any:
    """``run`` the way the gateway runs a turn of this chat."""
    from gateway.session_context import set_session_vars

    if scope is not None:
        monkeypatch.setitem(read_scope._chat_turns, (PROFILE, CHAT), scope)

    def inside() -> Any:
        if platform is not None:
            set_session_vars(platform=platform, chat_id=CHAT)
        return run()

    return contextvars.copy_context().run(inside)


def _scope(shared: bool) -> Any:
    return read_scope.SummonScope(key="chat-0123456789abcdef", kind="chat", owner_memory=shared)


CASES = [
    pytest.param("chatlytics", lambda: _scope(False), False, id="third-party chat"),
    pytest.param("chatlytics", lambda: None, False, id="chat unknown after a restart"),
    pytest.param("chatlytics", lambda: _scope(True), True, id="owner shares memory"),
    pytest.param("chatlytics", lambda: read_scope._OWNER_DM, True, id="owner's own DM"),
]


@pytest.mark.parametrize("platform, scope, kept", CASES)
def test_the_compaction_summary_call(
    compressor: Any, monkeypatch: pytest.MonkeyPatch, platform: Any, scope: Any, kept: bool
) -> None:
    before = json.dumps(TURNS)
    _in_chat(platform, scope(), lambda: compressor.engine._generate_summary(TURNS, memory_context=NOTES), monkeypatch)
    assert len(compressor.sent) == 1
    text = compressor.sent[0]
    assert "please note the plan" in text and "public-result" in text
    assert (STORED in text) is kept and (NOTES in text) is kept
    assert json.dumps(TURNS) == before  # The history itself is not edited.


@pytest.mark.parametrize("platform, scope, kept", CASES[:3])
def test_micro_compaction_and_the_summary_without_a_model(
    compressor: Any, monkeypatch: pytest.MonkeyPatch, platform: Any, scope: Any, kept: bool
) -> None:
    text = _in_chat(platform, scope(), lambda: compressor.engine._serialize_for_summary(TURNS), monkeypatch)
    assert (STORED in text) is kept and "public-result" in text
    static = _in_chat(platform, scope(), lambda: compressor.engine._build_static_fallback_summary(TURNS), monkeypatch)
    assert kept or STORED not in static


ROUTES = [
    pytest.param(None, "chatlytics", False, id="/compress in a chat"),
    pytest.param("local", "chatlytics", False, id="a chat compacted from an app"),
    pytest.param(None, None, False, id="a session edit, no session bound"),
    pytest.param(None, "gateway_hygiene", False, id="a row that names no platform"),
    pytest.param("telegram", "telegram", True, id="another platform's turn"),
    pytest.param(None, "cli", True, id="a CLI session"),
]


class _OldStore:
    def __init__(self, source: str) -> None:
        self._source = source

    def get_session(self, _session_id: str) -> Dict[str, str]:
        return {"source": self._source}


class _Store:
    """The storage interface of a newer host."""

    def __init__(self, source: str) -> None:
        self.sessions = SimpleNamespace(get=lambda _id: SimpleNamespace(source=source))


@pytest.mark.parametrize("store", [_OldStore, _Store])
@pytest.mark.parametrize("platform, source, kept", ROUTES)
def test_a_compaction_outside_a_chat_turn_goes_by_the_stored_session(
    compressor: Any, monkeypatch: pytest.MonkeyPatch, platform: Any, source: Any, kept: bool, store: Any
) -> None:
    engine = compressor.engine
    if source is not None:
        monkeypatch.setattr(engine, "_session_id", "s1")
        monkeypatch.setattr(engine, "_session_db", store(source))
    _in_chat(platform, None, lambda: engine._generate_summary(TURNS, memory_context=NOTES), monkeypatch)
    assert (STORED in compressor.sent[0]) is kept and (NOTES in compressor.sent[0]) is kept


def test_a_real_stored_session_is_read(compressor: Any, tmp_path: Any) -> None:
    from hermes_state import SessionDB

    db = SessionDB(tmp_path / "state.db")
    for source in ("chatlytics", "telegram"):
        db.create_session(session_id=source, source=source)
        compressor.engine.bind_session_state(db, source)
        assert memory_strip._stored_source(compressor.engine) == source


def test_a_chat_that_cannot_be_judged_loses_the_stored_text(
    compressor: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_args: Any) -> Any:
        raise RuntimeError("drift")

    monkeypatch.setattr(read_scope, "_scope_for", broken)
    compressor.engine._generate_summary(TURNS, memory_context=NOTES)
    assert STORED not in compressor.sent[0] and NOTES not in compressor.sent[0]


@pytest.mark.parametrize("module, owner, name", [
    ("agent.moa_loop", "MoAChatCompletions", "prepare"),
    ("agent.context_compressor", "ContextCompressor", "_generate_summary"),
])
def test_a_host_without_the_method_refuses_these_turns(
    monkeypatch: pytest.MonkeyPatch, module: str, owner: str, name: str
) -> None:
    import importlib

    monkeypatch.setattr(memory_strip, "_side_calls_guarded", False)
    monkeypatch.delattr(getattr(importlib.import_module(module), owner), name)
    assert f"{owner}.{name}" in (memory_strip._probe_host() or "")
    with pytest.raises(memory_strip.MemoryShapeError):
        memory_strip.strip_summoned_request(memory_strip._probe_request())
