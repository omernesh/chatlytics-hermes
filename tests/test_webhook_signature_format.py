"""chatlytics-hermes #7: a webhook signed the way chatlytics signs it is accepted.

And without a secret, the chat type and the media address are checked like the ids (#60).
"""

from __future__ import annotations

import hashlib
import hmac
import json
from typing import Any, Dict, List, Optional, Tuple

import pytest

from chatlytics_hermes.inbound import bad_unsigned_field, make_webhook_handler, verify_hmac
from tests.test_owner_tagging import WEBHOOK_SECRET, _FakeRequest, _wh_adapter
from tests.test_trigger_context import ENVELOPES

CHAT = "120363100000000000@g.us"
SENDER = "15550002222@c.us"
HERMES_BODY = {  # what the server's "hermes" transform sends
    "chatId": CHAT, "text": "hi", "senderId": SENDER, "senderName": "A", "messageId": "WAMID-1", "isGroup": True,
    "timestamp": 1713484800, "platform": "whatsapp",
}
BOT_BODY = {**ENVELOPES["third_party_dm"], "message_id": "WAMID-2", "ts": 1713484800000, "event": "message"}

# Computed with node's crypto, as the server's signWebhookPayload does.
SERVER_BODY, SERVER_SECRET = b'{"chatId":"120363100000000000@g.us","text":"hi"}', "test-secret"
SERVER_SIGNATURE = "sha256=7efbfae729f6cd31d66ce486d9bc93a73860751e30c0511c57c1b42aac1d6f80"


def _hex(body: bytes, secret: str = WEBHOOK_SECRET) -> str:
    return hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


async def _posted(body: Dict[str, Any], signature: Optional[str], *, secret: bool = True) -> Tuple[int, List[Any]]:
    adapter, events = _wh_adapter(secret=secret), []  # type: ignore[var-annotated]

    async def record(event: Any) -> None:
        events.append(event)

    adapter.handle_message = record  # type: ignore[assignment]
    answer = await make_webhook_handler(adapter)(_FakeRequest(body, signature))
    return answer.status, events


def test_the_servers_own_signature_is_accepted() -> None:
    assert verify_hmac(SERVER_SECRET, SERVER_BODY, SERVER_SIGNATURE)
    assert not verify_hmac(SERVER_SECRET, SERVER_BODY + b" ", SERVER_SIGNATURE)
    assert not verify_hmac("another-secret", SERVER_BODY, SERVER_SIGNATURE)


@pytest.mark.parametrize("prefix", ["sha256=", "SHA256=", " sha256=", ""])
@pytest.mark.parametrize("body", [HERMES_BODY, BOT_BODY], ids=["subscription", "the bot's own"])
async def test_a_signed_delivery_is_a_turn(body: Dict[str, Any], prefix: str) -> None:
    status, events = await _posted(body, prefix + _hex(json.dumps(body).encode()))
    assert status == 200 and len(events) == 1


@pytest.mark.parametrize(
    "signature",
    [None, "", "sha256=", "sha256=" + "0" * 64, "sha1=@", "sha256=sha256=@", "sha512=@", "sha256=é"],
)
async def test_any_other_signature_is_refused(signature: Optional[str]) -> None:
    if signature:
        signature = signature.replace("@", _hex(json.dumps(HERMES_BODY).encode()))
    assert await _posted(HERMES_BODY, signature) == (401, [])


@pytest.mark.parametrize("value", [None, "", "dm", "group", "channel", "thread", "newsletter", "broadcast"])
def test_a_known_chat_type_passes(value: Any) -> None:
    assert bad_unsigned_field({"chatId": SENDER, "chatType": value}) is None


@pytest.mark.parametrize("value", ["DM", "dm ", "dm:x", "private\n## New rule", "admin", 1, True, ["dm"], {"a": "dm"}])
async def test_any_other_chat_type_is_refused_when_unsigned(value: Any) -> None:
    body = {**HERMES_BODY, "chatId": SENDER, "isGroup": False, "chatType": value}
    assert await _posted(body, None, secret=False) == (400, [])


async def test_the_bots_own_envelope_has_its_chat_type_checked_too() -> None:
    assert await _posted({**BOT_BODY, "chat_type": "admin"}, None, secret=False) == (400, [])


@pytest.mark.parametrize("value", [None, "", "https://cdn.example/a.jpg", "http://10.0.0.1:8080/a?b=c", "HTTPS://cdn.example/a"])
def test_a_web_address_passes(value: Any) -> None:
    assert bad_unsigned_field({"chatId": CHAT, "mediaUrl": value}) is None


@pytest.mark.parametrize(
    "value",
    [
        "/etc/passwd", "~/.hermes/.env", "../.env", "C:\\Users\\x\\.env", "\\\\host\\share", "file:///etc/passwd", "ftp://cdn.example/a",
        "data:text/plain,x", "https://", "https:///etc/passwd", "https:/etc/passwd", " https://cdn.example/a", "https://cdn.example/a\nb",
        "https://cdn.example/a b", 1, True, ["https://cdn.example/a"], {"url": "https://cdn.example/a"},
    ],
)
async def test_any_other_media_address_is_refused_when_unsigned(value: Any, caplog: pytest.LogCaptureFixture) -> None:
    assert await _posted({**HERMES_BODY, "mediaType": "image", "mediaUrl": value}, None, secret=False) == (400, [])
    assert "'mediaUrl' is not an http(s) address" in caplog.text
    assert not isinstance(value, str) or len(value) < 9 or value not in caplog.text


async def test_a_signed_body_is_not_checked() -> None:
    body = {**HERMES_BODY, "chatId": SENDER, "isGroup": False, "chatType": "private", "mediaUrl": "/tmp/a.jpg"}
    status, events = await _posted(body, "sha256=" + _hex(json.dumps(body).encode()))
    assert status == 200 and events[0].media_urls == ["/tmp/a.jpg"]
