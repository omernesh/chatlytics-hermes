"""chatlytics-hermes#65 -- texts sent in quick succession are ONE turn."""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List

import pytest

from chatlytics_hermes import adapter as adapter_mod
from chatlytics_hermes.adapter import _BotConn
from chatlytics_hermes.trigger_context import FROM_ME
from tests.test_media_coalesce import OTHER, OWNER, _adapter as _base, _env, _record

WINDOW_MS = 80


def _adapter(**extra: Any) -> Any:
    return _base(**{"text_coalesce_ms": WINDOW_MS, **extra})


def _texts(events: List[Any]) -> List[str]:
    return [e if isinstance(e, str) else e.text for e in events]


async def _settle() -> None:
    await asyncio.sleep(WINDOW_MS / 1000 * 2.5)


async def _run(*envs: Dict[str, Any], **extra: Any) -> List[str]:
    a = _adapter(**extra)
    events = _record(a)
    for env in envs:
        await a._dispatch_envelope(env)
    await _settle()
    return _texts(events)


async def test_quick_texts_are_one_turn() -> None:
    a = _adapter()
    events = _record(a)
    for i, text in enumerate(("look at this", "FYI", "what do you think?")):
        await a._dispatch_envelope({**_env(text), "message_id": f"T{i}"})
    assert events == []
    await _settle()
    assert _texts(events) == ["look at this\nFYI\nwhat do you think?"]


async def test_a_lone_text_goes_out_after_the_wait() -> None:
    assert await _run(_env("hello")) == ["hello"]


async def test_texts_further_apart_are_two_turns() -> None:
    a = _adapter()
    events = _record(a)
    await a._dispatch_envelope(_env("one"))
    await _settle()
    await a._dispatch_envelope(_env("two"))
    await _settle()
    assert _texts(events) == ["one", "two"]


async def test_another_sender_in_the_chat_keeps_the_order() -> None:
    assert await _run(_env("a1"), _env("b1", sender=OTHER), _env("a2")) == ["a1", "b1", "a2"]


async def test_other_chats_and_other_bots_do_not_mix() -> None:
    a = _adapter()
    events = _record(a)
    c1, c2 = _BotConn("tok-a", index=0), _BotConn("tok-b", index=1)
    await a._dispatch_envelope(_env("group"), c1)
    await a._dispatch_envelope(_env("dm", chat=OWNER), c1)
    await a._dispatch_envelope(_env("other bot"), c2)
    await _settle()
    assert sorted(_texts(events)) == ["dm", "group", "other bot"]


async def test_two_sessions_that_see_the_same_message_are_two_turns() -> None:
    assert await _run(_env("hello"), {**_env("hello"), "session_id": "another"}) == ["hello", "hello"]


@pytest.mark.parametrize("command", ["/model gpt-x", "restart gateway"])
async def test_a_command_neither_waits_nor_merges(command: str) -> None:
    a = _adapter()
    events = _record(a)
    await a._dispatch_envelope(_env("hello", chat=OWNER))
    await a._dispatch_envelope(_env(command, chat=OWNER))
    assert _texts(events) == ["hello", command]


@pytest.mark.parametrize(
    "second",
    [{"edited": True, "message_id": "E1"}, {"channel_prompt": "other rules"}],
)
async def test_what_is_not_a_plain_follow_up_is_its_own_turn(second: Dict[str, Any]) -> None:
    assert await _run(_env("first"), {**_env("second"), **second}) == ["first", "second"]


async def test_a_summon_neither_waits_nor_merges() -> None:
    from types import SimpleNamespace

    a = _adapter()
    events = _record(a)
    await a._dispatch_envelope(_env("first"))
    summon = SimpleNamespace(text="summoned", channel_prompt=None)
    await a._handle_or_coalesce(summon, {**_env("summoned"), "trigger_source": FROM_ME}, None)
    assert _texts(events) == ["first", "summoned"]


async def test_media_text_and_more_text_are_one_turn() -> None:
    got = await _run(_env("[media] video", media=True), _env("forward this"), _env("to the X group"))
    assert got == ["forward this\n[media] video\nto the X group"]


async def test_media_after_a_text_releases_it_first() -> None:
    assert await _run(_env("text"), _env("[media] video", media=True)) == ["text", "[media] video"]


async def test_a_stream_of_texts_is_not_held_for_ever(monkeypatch) -> None:
    monkeypatch.setattr(adapter_mod, "_TEXT_BURST_MAX_S", 0.1)
    a = _adapter()
    events = _record(a)
    for i in range(8):
        await a._dispatch_envelope(_env(str(i)))
        await asyncio.sleep(0.03)
    assert events
    await _settle()
    assert "\n".join(_texts(events)).split("\n") == [str(i) for i in range(8)]


async def test_retry_repeats_all_of_the_turn() -> None:
    a = _adapter()
    events = _record(a)
    await a._dispatch_envelope({**_env("one"), "agent_text": "one (agent)"})
    await a._dispatch_envelope(_env("two"))
    await _settle()
    await a._dispatch_envelope(dict(a._last_message_memo[_env("")["entity_jid"]]), replay=True)
    assert _texts(events) == ["one (agent)\ntwo"] * 2  # and the replay didn't wait


async def test_a_control_and_disconnect_release_a_held_text() -> None:
    a = _adapter()
    events = _record(a)

    async def _ctl(env: Dict[str, Any]) -> None:
        events.append("CONTROL")

    a._handle_control_envelope = _ctl  # type: ignore[assignment]
    await a._dispatch_envelope(_env("one"))
    await a._dispatch_envelope({**_env(""), "kind": "control", "action": "interrupt"})
    await a._dispatch_envelope(_env("two"))
    await a.disconnect()
    assert _texts(events) == ["one", "CONTROL", "two"]


async def test_the_sender_tag_is_kept_once() -> None:
    a = _adapter(inject_sender_ids=True)
    events = _record(a)
    await a._dispatch_envelope(_env("one"))
    await a._dispatch_envelope(_env("two"))
    await _settle()
    assert _texts(events) == [f"[{OWNER}] one\ntwo"]


async def test_the_setting(monkeypatch) -> None:
    assert _adapter(text_coalesce_ms=None).text_coalesce_s == 0.8
    assert _adapter(text_coalesce_ms=99_999).text_coalesce_s == 5.0
    monkeypatch.setenv("CHATLYTICS_TEXT_COALESCE_MS", "0")
    a = _adapter()
    events = _record(a)
    await a._dispatch_envelope(_env("one"))
    assert _texts(events) == ["one"]
