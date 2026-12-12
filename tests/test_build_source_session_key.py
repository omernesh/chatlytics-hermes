"""chatlytics-hermes #55: the inbound SessionSource comes from the adapter's ``build_source()``;
the control session key is the one ``BasePlatformAdapter.handle_message`` computes."""

from __future__ import annotations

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
BOT_SESSION = "3cf11776_sammie"


def _adapter(**extra: Any) -> ChatlyticsAdapter:
    cfg: Dict[str, Any] = {
        "base_url": BASE_URL,
        "api_key": "test-api-key",
        "webhook_host": "127.0.0.1",
        "webhook_port": unused_port(),
        "webhook_path": "/webhook",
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


def _msg(text: str, mid: str | None = None, chat: str = CHAT) -> Dict[str, Any]:
    body: Dict[str, Any] = {"chatId": chat, "text": text, "senderId": "user-1"}
    if mid is not None:
        body["messageId"] = mid
    return body


def _record(adapter: ChatlyticsAdapter) -> List[Any]:
    events: List[Any] = []

    async def _rec(event: Any) -> None:
        events.append(event)

    adapter.handle_message = _rec  # type: ignore[assignment]
    return events


# --- #55 build_source / session key ---------------------------------------


async def test_the_webhook_source_is_built_by_the_adapters_build_source(mock_health) -> None:
    adapter = _adapter()
    events = _record(adapter)
    calls: List[Dict[str, Any]] = []
    real = adapter.build_source

    def _spy(*args: Any, **kwargs: Any) -> Any:
        calls.append(kwargs or {"args": args})
        return real(*args, **kwargs)

    adapter.build_source = _spy  # type: ignore[assignment]
    await adapter.connect()
    try:
        body = _msg("hello", "M-src")
        body.update(chatName="Test group", senderName="Dana")
        assert (await _post(adapter, body)).status_code == 200
        assert len(calls) == 1
        src = events[0].source
        assert (src.chat_id, src.user_id, src.chat_type) == (CHAT, "user-1", "group")
        assert (src.chat_name, src.user_name, src.message_id) == ("Test group", "Dana", "M-src")
    finally:
        await adapter.disconnect()


async def test_a_control_envelope_source_goes_through_build_source() -> None:
    adapter = _adapter()
    seen: List[Any] = []
    real = adapter.build_source
    adapter.build_source = lambda *a, **k: seen.append(k) or real(*a, **k)  # type: ignore[assignment]
    adapter._control_event({"entity_jid": CHAT, "sender_jid": "user-1", "chat_type": "group"}, text="/stop")
    assert len(seen) == 1


@pytest.mark.parametrize(
    "extra",
    [
        {},
        {"group_sessions_per_user": False},
        {"group_sessions_per_user": True, "thread_sessions_per_user": True},
    ],
)
@pytest.mark.parametrize("chat,kind", [(CHAT, "group"), ("972544329000@c.us", "dm")])
async def test_the_control_key_is_the_key_base_handle_message_computes(
    monkeypatch: pytest.MonkeyPatch, extra: Dict[str, Any], chat: str, kind: str
) -> None:
    """Parity guard: if core changes how it keys a session, this fails instead of /stop
    silently targeting the wrong conversation."""
    import gateway.platforms.base as base_mod
    from gateway.platforms.base import BasePlatformAdapter

    adapter = _adapter(**extra)
    adapter._message_handler = lambda event: None  # handle_message returns early without one
    keys: List[str] = []
    real_key = base_mod.build_session_key

    def _spy(*args: Any, **kwargs: Any) -> str:
        key = real_key(*args, **kwargs)
        keys.append(key)
        raise RuntimeError("stop after the key is computed")

    monkeypatch.setattr(base_mod, "build_session_key", _spy)
    event = adapter._control_event(
        {"entity_jid": chat, "sender_jid": "972500000001@c.us", "chat_type": kind, "session_id": BOT_SESSION},
        text="hi",
    )
    with pytest.raises(RuntimeError, match="stop after"):
        await BasePlatformAdapter.handle_message(adapter, event)
    monkeypatch.setattr(base_mod, "build_session_key", real_key)
    assert keys == [adapter._control_session_key(event.source)]
