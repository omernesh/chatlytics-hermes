"""chatlytics-hermes #7: a webhook signed the way chatlytics signs it is accepted, and an old one
sent again is not (#6).

And without a secret, the chat type and the media address are checked like the ids (#60).
"""

from __future__ import annotations

import json
import time
from typing import Any, Dict, List, Optional, Tuple

import pytest

from chatlytics_hermes.inbound import bad_unsigned_field, make_webhook_handler, signature_problem, verify_hmac
from tests._fixtures import signed_headers
from tests.test_owner_tagging import WEBHOOK_SECRET, _FakeRequest, _wh_adapter
from tests.test_trigger_context import ENVELOPES

CHAT = "120363100000000000@g.us"
SENDER = "15550002222@c.us"
HERMES_BODY = {  # what the server's "hermes" transform sends
    "chatId": CHAT, "text": "hi", "senderId": SENDER, "senderName": "A", "messageId": "WAMID-1", "isGroup": True,
    "timestamp": 1713484800, "platform": "whatsapp",
}
BOT_BODY = {**ENVELOPES["third_party_dm"], "message_id": "WAMID-2", "ts": 1713484800000, "event": "message"}

# Computed with node's crypto, as the server's signWebhookPayload and signWebhookPayloadV2 do.
SERVER_BODY, SERVER_SECRET = b'{"chatId":"120363100000000000@g.us","text":"hi"}', "test-secret"
SERVER_SIGNATURE = "sha256=7efbfae729f6cd31d66ce486d9bc93a73860751e30c0511c57c1b42aac1d6f80"


SERVER_STAMP = "1790000000"
SERVER_SIGNATURE_V2 = "sha256=0a0981b1c2d4c7f045f9611f59b05884dad3747c38339fba1e3481781c2f7a46"

V2 = "X-Chatlytics-Signature-V2"
STAMP = "X-Chatlytics-Timestamp"


def _signed(body: Dict[str, Any], at: Any = None) -> Dict[str, str]:
    return signed_headers(WEBHOOK_SECRET, json.dumps(body).encode(), at)


async def _posted(
    body: Dict[str, Any], headers: Optional[Dict[str, str]], *, secret: bool = True
) -> Tuple[int, List[Any]]:
    adapter, events = _wh_adapter(secret=secret), []  # type: ignore[var-annotated]

    async def record(event: Any) -> None:
        events.append(event)

    adapter.handle_message = record  # type: ignore[assignment]
    answer = await make_webhook_handler(adapter)(_FakeRequest(body, headers))
    return answer.status, events


def test_the_servers_own_signature_is_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    assert verify_hmac(SERVER_SECRET, SERVER_BODY, SERVER_SIGNATURE)
    headers = {STAMP: SERVER_STAMP, V2: SERVER_SIGNATURE_V2}
    monkeypatch.setattr(time, "time", lambda: float(SERVER_STAMP) + 2)
    assert signature_problem(SERVER_SECRET, SERVER_BODY, headers) is None
    assert signature_problem(SERVER_SECRET, SERVER_BODY + b" ", headers)
    assert signature_problem("another-secret", SERVER_BODY, headers)


@pytest.mark.parametrize("prefix", ["sha256=", "SHA256=", " sha256=", ""])
@pytest.mark.parametrize("body", [HERMES_BODY, BOT_BODY], ids=["subscription", "the bot's own"])
async def test_a_signed_delivery_is_a_turn(body: Dict[str, Any], prefix: str) -> None:
    headers = _signed(body)
    headers[V2] = headers[V2].replace("sha256=", prefix)
    status, events = await _posted(body, headers)
    assert status == 200 and len(events) == 1


@pytest.mark.parametrize(
    "signature",
    [None, "", "sha256=", "sha256=" + "0" * 64, "sha1=@", "sha256=sha256=@", "sha512=@", "sha256=é"],
)
async def test_any_other_signature_is_refused(signature: Optional[str]) -> None:
    headers = _signed(HERMES_BODY)
    good = headers.pop(V2).removeprefix("sha256=")
    if signature is not None:
        headers[V2] = signature.replace("@", good)
    assert await _posted(HERMES_BODY, headers) == (401, [])


@pytest.mark.parametrize("age", [-290, 0, 290])
async def test_a_recent_post_is_a_turn(age: int) -> None:
    status, events = await _posted(HERMES_BODY, _signed(HERMES_BODY, int(time.time()) - age))
    assert status == 200 and len(events) == 1


@pytest.mark.parametrize("age", [-310, 310, 86_400])
async def test_an_old_post_sent_again_is_refused(age: int, caplog: pytest.LogCaptureFixture) -> None:
    assert await _posted(HERMES_BODY, _signed(HERMES_BODY, int(time.time()) - age)) == (401, [])
    assert "clock" in caplog.text


async def test_a_new_timestamp_on_an_old_post_is_refused() -> None:
    headers = {**_signed(HERMES_BODY, int(time.time()) - 86_400), STAMP: str(int(time.time()))}
    assert await _posted(HERMES_BODY, headers) == (401, [])


@pytest.mark.parametrize("stamp", [None, "", "now", "-1", "1e9", "٣", "9" * 40])
async def test_a_bad_timestamp_is_refused(stamp: Optional[str]) -> None:
    headers = _signed(HERMES_BODY, stamp)
    if stamp is None:
        del headers[STAMP]
    assert await _posted(HERMES_BODY, headers) == (401, [])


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
    status, events = await _posted(body, _signed(body))
    assert status == 200 and events[0].media_urls == ["/tmp/a.jpg"]
