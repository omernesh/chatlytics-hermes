"""Pull-mode envelope dispatch: InboundEnvelope -> MessageEvent.

Drives ``ChatlyticsAdapter._dispatch_envelope`` directly, with recorders in
place of ``handle_message`` / ``register_chat_session``. The transport that
delivers the envelopes (connect, ack, reconnect) is in tests/test_stream.py.
The shared constants and helpers here are used by other suites.
"""

from __future__ import annotations

from typing import Any, Dict, List

from chatlytics_hermes.adapter import ChatlyticsAdapter
from tests._fixtures import FakePlatformConfig

BASE_URL = "https://gateway.test.chatlytics.ai"
BOT_TOKEN = "sk_bot_" + "A" * 43
CHAT_ID = "120363100000000000@g.us"
SESSION_ID = "3cf11776_logan"


def _make_adapter() -> ChatlyticsAdapter:
    extra: Dict[str, Any] = {
        "base_url": BASE_URL,
        "bot_token": BOT_TOKEN,
        "inbound_mode": "longpoll",
    }
    return ChatlyticsAdapter(FakePlatformConfig(extra=extra))


def _install_recorders(adapter: ChatlyticsAdapter):
    events: List[Any] = []
    sessions: List[tuple] = []

    async def _recorder(event: Any) -> None:
        events.append(event)

    orig_register = adapter.register_chat_session

    def _reg(chat_id: str, session: str) -> None:
        sessions.append((chat_id, session))
        orig_register(chat_id, session)  # keep real map population

    adapter.handle_message = _recorder  # type: ignore[assignment]
    adapter.register_chat_session = _reg  # type: ignore[assignment]
    return events, sessions


async def test_dispatch_envelope_translates_to_a_message_event() -> None:
    from gateway.platforms.base import MessageType

    adapter = _make_adapter()
    events, sessions = _install_recorders(adapter)

    await adapter._dispatch_envelope(
        {
            "bot_token": BOT_TOKEN,
            "session_id": SESSION_ID,
            "chat_type": "group",
            "entity_jid": CHAT_ID,
            "sender_jid": "972544329000@c.us",
            "text": "hello over the stream",
            "dispatch": {"reason": "mention", "god_mode": False},
            "ts": 1700000000,
        }
    )

    assert len(events) == 1, f"expected 1 dispatched event, got {len(events)}"
    ev = events[0]
    assert ev.source.chat_id == CHAT_ID
    assert ev.text == "hello over the stream"
    assert ev.message_type == MessageType.TEXT
    assert ev.source.chat_type == "group"

    # register_chat_session(entity_jid, session_id) was called and the map was
    # populated, so the outbound reply resolves the right session.
    assert (CHAT_ID, SESSION_ID) in sessions
    assert adapter._resolve_session_for_chat(CHAT_ID) == SESSION_ID


async def test_newsletter_chat_type_maps_to_channel() -> None:
    adapter = _make_adapter()
    events, _ = _install_recorders(adapter)

    await adapter._dispatch_envelope(
        {
            "session_id": SESSION_ID,
            "chat_type": "newsletter",
            "entity_jid": "120363111111111111@newsletter",
            "sender_jid": None,
            "text": "channel post",
            "ts": 1700000001,
        }
    )

    assert len(events) == 1
    assert events[0].source.chat_type == "channel"
