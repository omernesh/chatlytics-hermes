"""chatlytics-hermes #51: one platform message id is ONE agent turn, however many times or by
which transport (forwarder retry, stream redelivery, webhook + stream) it arrives."""

from __future__ import annotations

import asyncio
import json as _json
from typing import Any, Dict, List

import httpx
import pytest
import respx
from aiohttp.test_utils import unused_port

from chatlytics_hermes.adapter import ChatlyticsAdapter
from tests._fixtures import FakePlatformConfig

pytestmark = pytest.mark.asyncio

BASE_URL = "https://gateway.test.chatlytics.ai"
CHAT = "120363100000000000@g.us"
OTHER_CHAT = "120363199999999999@g.us"
BOT_SESSION = "1a2b3c4d_helper"


def _adapter(**extra: Any) -> ChatlyticsAdapter:
    cfg: Dict[str, Any] = {
        "base_url": BASE_URL,
        "api_key": "test-api-key",
        "webhook_host": "127.0.0.1",
        "webhook_port": unused_port(),
        "webhook_path": "/webhook",
        "text_coalesce_ms": 0,
    }
    cfg.update(extra)
    return ChatlyticsAdapter(FakePlatformConfig(extra=cfg))


@pytest.fixture
def mock_health():
    with respx.mock(assert_all_called=False) as router:
        router.get(f"{BASE_URL}/health").mock(return_value=httpx.Response(200, json={}))
        router.route().pass_through()
        yield router


async def _post(adapter: ChatlyticsAdapter, payload: Dict[str, Any]) -> httpx.Response:
    url = f"http://{adapter.webhook_host}:{adapter.webhook_port}/webhook"
    async with httpx.AsyncClient(timeout=10.0) as client:
        return await client.post(
            url,
            content=_json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
        )


def _msg(text: str, mid: str = "", chat: str = CHAT) -> Dict[str, Any]:
    """The body of the server's ``hermes`` webhook transform: these fields, and no session or ``edited``."""
    return {
        "chatId": chat, "text": text, "senderId": "15550002222@c.us", "senderName": "Dana", "messageId": mid,
        "isGroup": chat.endswith("@g.us"), "timestamp": 1713484800, "platform": "whatsapp",
    }


def _hook(text: str, mid: str, session: str = BOT_SESSION, **more: Any) -> Dict[str, Any]:
    """What the server posts to a bot's own ``webhook_url``: the stream's envelope and the event name."""
    return {**_env(text, mid, session, **more), "event": "message"}


def _record(adapter: ChatlyticsAdapter) -> List[Any]:
    events: List[Any] = []

    async def _rec(event: Any) -> None:
        events.append(event)

    adapter.handle_message = _rec  # type: ignore[assignment]
    return events


# --- #51 dedup ------------------------------------------------------------


async def test_a_retried_webhook_post_is_one_turn(mock_health) -> None:
    adapter = _adapter()
    events = _record(adapter)
    await adapter.connect()
    try:
        first = await _post(adapter, _msg("hello", "WAMID-1"))
        retry = await _post(adapter, _msg("hello", "WAMID-1"))
        assert first.status_code == retry.status_code == 200
        assert [e.text for e in events] == ["hello"]
    finally:
        await adapter.disconnect()


async def test_distinct_ids_and_missing_ids_are_never_deduped(mock_health) -> None:
    adapter = _adapter()
    events = _record(adapter)
    await adapter.connect()
    try:
        for payload in (_msg("a", "M1"), _msg("b", "M2"), _msg("c"), _msg("c")):
            assert (await _post(adapter, payload)).status_code == 200
        assert [e.text for e in events] == ["a", "b", "c", "c"]
    finally:
        await adapter.disconnect()


async def test_the_dedup_is_the_hermes_message_deduplicator() -> None:
    from gateway.platforms.helpers import MessageDeduplicator

    # The gateway copies live ids of each MessageDeduplicator attribute to the adapter
    # that replaces this one on reconnect; a plain set would start empty.
    assert isinstance(_adapter()._dedup, MessageDeduplicator)


async def test_a_webhook_message_and_its_stream_redelivery_are_one_turn(mock_health) -> None:
    adapter = _adapter()
    events = _record(adapter)
    await adapter.connect()
    try:
        assert (await _post(adapter, _hook("hi there", "WAMID-9"))).status_code == 200
        await adapter._dispatch_envelope(
            {
                "session_id": BOT_SESSION,
                "chat_type": "group",
                "entity_jid": CHAT,
                "sender_jid": "15550002222@c.us",
                "text": "hi there",
                "message_id": "WAMID-9",
            }
        )
        assert len(events) == 1
    finally:
        await adapter.disconnect()


async def test_a_retry_last_replay_is_not_deduped(mock_health) -> None:
    adapter = _adapter()
    events = _record(adapter)
    await adapter.connect()
    try:
        env = {
            "session_id": BOT_SESSION,
            "chat_type": "group",
            "entity_jid": CHAT,
            "sender_jid": "15550002222@c.us",
            "text": "again",
            "message_id": "WAMID-5",
        }
        await adapter._dispatch_envelope(dict(env))
        await adapter._dispatch_envelope(dict(env), replay=True)  # /retry re-runs the same message
        assert len(events) == 2
    finally:
        await adapter.disconnect()




# --- review fixes: edits, sessions, crash before dispatch ------------------


def _env(text: str, mid: str, session: str = BOT_SESSION, **more: Any) -> Dict[str, Any]:
    return {
        "session_id": session,
        "chat_type": "group",
        "entity_jid": CHAT,
        "sender_jid": "15550002222@c.us",
        "text": text,
        "message_id": mid,
        "dispatch": {"reason": "trigger-single", "god_mode": False},
        **more,
    }


async def test_an_edit_keeps_the_message_id_and_is_still_a_turn(mock_health) -> None:
    adapter = _adapter()
    events = _record(adapter)
    await adapter.connect()
    try:
        await _post(adapter, _hook("meet at 5", "WAMID-E", ts=1000))
        for _ in range(2):  # the edit and the forwarder's retry of it
            await _post(adapter, _hook("meet at 6", "WAMID-E", edited=True, ts=2000))
        assert [e.text for e in events] == ["meet at 5", "meet at 6"]
        await _post(adapter, _hook("meet at 5", "WAMID-E", ts=1000))  # a retry of the original
        assert len(events) == 2
    finally:
        await adapter.disconnect()


async def test_an_edited_envelope_is_still_a_turn(mock_health) -> None:
    adapter = _adapter()
    events = _record(adapter)
    await adapter.connect()
    try:
        await adapter._dispatch_envelope(_env("meet at 5", "WAMID-F"))
        await adapter._dispatch_envelope(_env("meet at 6", "WAMID-F", edited=True))
        assert len(events) == 2
    finally:
        await adapter.disconnect()


async def test_an_edit_sent_again_is_one_turn_and_a_second_edit_is_another(mock_health) -> None:
    """chatlytics-hermes#57: the copy repeats the server's routing time, the next edit has its own."""
    adapter = _adapter()
    events = _record(adapter)
    await adapter.connect()
    try:
        await adapter._dispatch_envelope(_env("meet at 5", "WAMID-G", ts=1000))
        for _ in range(3):
            await adapter._dispatch_envelope(_env("meet at 6", "WAMID-G", edited=True, ts=2000))
        await adapter._dispatch_envelope(_env("meet at 7", "WAMID-G", edited=True, ts=3000))
        await adapter._dispatch_envelope(_env("meet at 5", "WAMID-G", ts=1000))
        assert [e.text for e in events] == ["meet at 5", "meet at 6", "meet at 7"]
    finally:
        await adapter.disconnect()


@pytest.mark.parametrize("ts", [None, True, "2000"])
async def test_an_edit_without_a_usable_time_is_never_dropped(mock_health, ts: Any) -> None:
    adapter = _adapter()
    events = _record(adapter)
    await adapter.connect()
    try:
        for text in ("meet at 6", "meet at 7"):
            await adapter._dispatch_envelope(_env(text, "WAMID-H", edited=True, ts=ts))
        assert len(events) == 2
    finally:
        await adapter.disconnect()


async def test_an_edit_sent_again_to_a_rebuilt_adapter_is_one_turn(mock_health) -> None:
    """After a fatal error hermes-agent builds a new adapter and carries over its message-id cache only."""
    helpers = pytest.importorskip("gateway.platforms.helpers")
    carry_over = getattr(helpers, "carry_inbound_dedup", None)
    old, new = _adapter(), _adapter()
    if carry_over is None:
        pytest.skip("this host carries nothing over")
    before, after = _record(old), _record(new)
    edit = _env("meet at 6", "WAMID-I", edited=True, ts=2000)
    await old._dispatch_envelope(edit)
    carry_over(old, new)
    await new._dispatch_envelope(edit)
    assert len(before) == 1 and not after


async def test_one_group_message_seen_by_two_sessions_is_two_turns_a_retry_is_one(mock_health) -> None:
    adapter = _adapter()
    events = _record(adapter)
    await adapter.connect()
    try:
        for session in ("sess-a", "sess-b", "sess-a"):
            assert (await _post(adapter, _hook("hello", "WAMID-S", session))).status_code == 200
        assert len(events) == 2
        await adapter._dispatch_envelope(_env("hello", "WAMID-T", session="sess-a"))
        await adapter._dispatch_envelope(_env("hello", "WAMID-T", session="sess-b"))
        await adapter._dispatch_envelope(_env("hello", "WAMID-T", session="sess-a"))
        assert len(events) == 4
    finally:
        await adapter.disconnect()


async def test_a_crash_before_dispatch_does_not_swallow_the_forwarders_retry(
    mock_health, monkeypatch: pytest.MonkeyPatch
) -> None:
    from chatlytics_hermes import inbound

    adapter = _adapter()
    events = _record(adapter)
    real = inbound.chat_refusal
    calls = {"n": 0}

    def _flaky(*args: Any, **kwargs: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("transient failure before dispatch")
        return real(*args, **kwargs)

    monkeypatch.setattr(inbound, "chat_refusal", _flaky)
    await adapter.connect()
    try:
        assert (await _post(adapter, _msg("hello", "WAMID-C"))).status_code == 500
        assert events == []
        assert (await _post(adapter, _msg("hello", "WAMID-C"))).status_code == 200
        assert [e.text for e in events] == ["hello"]
        assert (await _post(adapter, _msg("hello", "WAMID-C"))).status_code == 200
        assert len(events) == 1  # and now it IS a duplicate
    finally:
        await adapter.disconnect()


async def test_the_fallback_deduplicator_matches_the_host_class() -> None:
    from gateway.platforms.helpers import MessageDeduplicator
    from chatlytics_hermes.inbound import _FallbackDeduplicator

    for make in (lambda: MessageDeduplicator(max_size=3, ttl_seconds=0.05), lambda: _FallbackDeduplicator(max_size=3, ttl_seconds=0.05)):
        d = make()
        assert [d.is_duplicate("a"), d.is_duplicate("a"), d.is_duplicate("")] == [False, True, False]
        await asyncio.sleep(0.08)
        assert d.is_duplicate("a") is False  # expired, counted as new again
        assert d.is_duplicate("a") is True
        for k in "bcde":
            d.is_duplicate(k)
        assert len(d._seen) <= 3
