"""chatlytics-hermes#21: a turn replies through the bot whose message started it.

The turns run through the host's own ``handle_message``, since that is where the task of a turn is made.
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List

import pytest

from tests.test_multibot import EXTRA_CHAT, EXTRA_TOKEN, _make_adapter, _wire_two_bots


def _env(text: str, message_id: str, chat: str = EXTRA_CHAT) -> Dict[str, Any]:
    return {
        "kind": "message", "entity_jid": chat, "chat_type": "group", "session_id": "bot_session",
        "sender_jid": "15550001111@c.us", "message_id": message_id, "text": text, "ts": 1,
    }


def _sent(client: Any) -> List[str]:
    return [p["json"]["text"] for p in client.posts if p["path"] == "/api/v1/send"]


async def _until(check: Any) -> None:
    for _ in range(300):
        if check():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("timed out")


@pytest.fixture
def bots(monkeypatch: pytest.MonkeyPatch) -> Any:
    # Without this, messages of a chat are not let in by a host with no allow-list.
    monkeypatch.setenv("GATEWAY_ALLOW_ALL_USERS", "true")
    adapter = _make_adapter(extra_bot_tokens=[EXTRA_TOKEN])
    primary, extra, econn = _wire_two_bots(adapter)
    return adapter, primary, extra, adapter._conns[0], econn


async def test_the_second_bots_copy_does_not_take_over_the_running_reply(bots: Any) -> None:
    adapter, primary, extra, pconn, econn = bots
    started, go = asyncio.Event(), asyncio.Event()

    async def turn(event: Any) -> str:
        if "first" in event.text:
            started.set()
            await go.wait()
            # Sent here, not returned: hermes-agent 0.14.0 drops a returned answer once a message is waiting.
            await adapter.send(EXTRA_CHAT, "answer to first")
            return ""
        return "answer to second"

    adapter.set_message_handler(turn)
    await adapter._dispatch_envelope(_env("first", "m1"), pconn)
    await asyncio.wait_for(started.wait(), 5)
    await adapter._dispatch_envelope(_env("second", "m2"), econn)
    assert adapter._conn_for_chat(EXTRA_CHAT) is econn  # outside a turn: the latest, as before
    go.set()
    await _until(lambda: len(_sent(primary)) + len(_sent(extra)) >= 2)
    # The queued message runs after the first, and is the extra bot's.
    assert _sent(primary) == ["answer to first"]
    assert _sent(extra) == ["answer to second"]


async def test_a_turn_writing_to_another_chat_uses_that_chats_bot(bots: Any) -> None:
    adapter, primary, extra, pconn, econn = bots
    other = "120363000000000001@g.us"
    adapter._bind_chat_bot(other, econn)

    async def turn(_event: Any) -> str:
        await adapter.send(other, "elsewhere")
        return "here"

    adapter.set_message_handler(turn)
    await adapter._dispatch_envelope(_env("hello", "m1"), pconn)
    await _until(lambda: _sent(primary) and _sent(extra))
    assert (_sent(primary), _sent(extra)) == (["here"], ["elsewhere"])


async def test_a_bot_that_is_gone_falls_back_to_the_chats_binding(bots: Any) -> None:
    adapter, primary, extra, pconn, econn = bots

    async def turn(_event: Any) -> str:
        adapter._conns = [pconn]
        adapter._bind_chat_bot(EXTRA_CHAT, pconn)
        return "still sent"

    adapter.set_message_handler(turn)
    await adapter._dispatch_envelope(_env("hello", "m1"), econn)
    await _until(lambda: _sent(primary) or _sent(extra))
    assert (_sent(primary), _sent(extra)) == (["still sent"], [])
