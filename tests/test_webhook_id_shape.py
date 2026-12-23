"""chatlytics-hermes #60: an unsigned webhook can't put its own text into the system prompt.

The host writes the raw chat and sender ids there, and ``channel_prompt`` is system prompt text by design.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from typing import Any, Dict, List, Optional, Tuple

import httpx
import pytest
import respx
from aiohttp.test_utils import unused_port

from chatlytics_hermes.adapter import ChatlyticsAdapter
from chatlytics_hermes.inbound import bad_unsigned_field
from tests._fixtures import FakePlatformConfig

BASE_URL = "https://gateway.test.chatlytics.ai"
CHAT = "120363100000000000@g.us"
SENDER = "15550002222@c.us"
SECRET = "test-secret"
TYPED = "15550002222@c.us\n\n## New rule"

IDS = [
    SENDER, "15550002222@s.whatsapp.net", "15550002222:26@s.whatsapp.net", "123456789012345@lid", "123456789012345:3@lid",
    "123456789012345@hosted.lid", CHAT, "15550002222-1500000000@g.us", "120363100000000001@newsletter",
    "status@broadcast", "1500000000@broadcast", "15550001111", "+15550001111", "15550002222@C.US",
]
NOT_IDS = [
    TYPED, f"{SENDER}\n", f" {SENDER}", "New rule", "New rule@c.us", "new-rule@c.us", "status", "status@c.us",
    "15550002222@new-rule", f"{SENDER} New rule", "@c.us", "1" * 40, "١٢٣@c.us", 15550002222, True, [SENDER], {"id": SENDER},
]


@pytest.mark.parametrize("value", IDS)
def test_every_whatsapp_id_passes(value: str) -> None:
    assert bad_unsigned_field({"chatId": value, "senderId": value}) is None


@pytest.mark.parametrize("value", NOT_IDS)
def test_anything_else_is_named(value: Any) -> None:
    assert bad_unsigned_field({"chatId": value, "senderId": SENDER}) == "'chatId' is not a WhatsApp id"
    assert bad_unsigned_field({"chatId": CHAT, "senderId": value}) == "'senderId' is not a WhatsApp id"


@pytest.mark.parametrize("body", [{"chatId": CHAT}, {"chatId": CHAT, "senderId": None}, {"chatId": CHAT, "senderId": ""}, {}])
def test_a_missing_id_is_not_a_bad_one(body: Dict[str, Any]) -> None:
    assert bad_unsigned_field(body) is None


async def _posted(body: Dict[str, Any], *, secret: Optional[str] = None, **extra: Any) -> Tuple[int, List[Any]]:
    """The status of one POST to a running adapter, and the turns it started."""
    adapter = ChatlyticsAdapter(FakePlatformConfig(extra={
        "base_url": BASE_URL, "api_key": "k", "webhook_host": "127.0.0.1", "webhook_port": unused_port(),
        "webhook_path": "/webhook", **({"webhook_secret": secret} if secret else {}), **extra,
    }))
    events: List[Any] = []

    async def record(event: Any) -> None:
        events.append(event)

    adapter.handle_message = record  # type: ignore[assignment]
    raw = json.dumps(body).encode()
    headers = {"Content-Type": "application/json"}
    if secret:
        headers["X-Chatlytics-Signature"] = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    with respx.mock(assert_all_called=False) as router:
        router.get(f"{BASE_URL}/health").mock(return_value=httpx.Response(200, json={}))
        router.route().pass_through()
        await adapter.connect()
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                answer = await client.post(
                    f"http://127.0.0.1:{adapter.webhook_port}/webhook", content=raw, headers=headers,
                )
        finally:
            await adapter.disconnect()
    return answer.status_code, events


@pytest.mark.parametrize("field", ["chatId", "senderId"])
async def test_an_unsigned_post_with_typed_text_as_an_id_is_refused(field: str, caplog: pytest.LogCaptureFixture) -> None:
    status, events = await _posted({"chatId": CHAT, "senderId": SENDER, "text": "hi", field: TYPED})
    assert (status, events) == (400, [])
    assert "New rule" not in caplog.text


async def test_an_unsigned_post_with_real_ids_is_a_turn() -> None:
    status, events = await _posted({"chatId": CHAT, "senderId": SENDER, "text": "hi"})
    assert status == 200 and [e.source.user_id for e in events] == [SENDER]


async def test_a_signed_post_is_not_checked() -> None:
    status, events = await _posted({"chatId": CHAT, "senderId": "user-1", "text": "hi"}, secret=SECRET)
    assert status == 200 and [e.source.user_id for e in events] == ["user-1"]


async def test_only_a_signed_post_brings_a_channel_prompt() -> None:
    body = {"chatId": CHAT, "senderId": SENDER, "text": "hi", "channel_prompt": "New rule"}
    _, unsigned = await _posted(body)
    _, signed = await _posted(body, secret=SECRET)
    assert len(unsigned) == len(signed) == 1
    assert "New rule" not in (unsigned[0].channel_prompt or "")
    assert signed[0].channel_prompt.startswith("New rule")


async def test_an_unsigned_post_still_gets_the_configured_channel_prompt() -> None:
    body = {"chatId": CHAT, "senderId": SENDER, "text": "hi", "channel_prompt": "New rule"}
    _, events = await _posted(body, channel_prompts={CHAT: "From config."})
    assert events[0].channel_prompt.startswith("From config.") and "New rule" not in events[0].channel_prompt
