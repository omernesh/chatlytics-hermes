"""chatlytics-hermes #59: a bot's own ``webhook_url`` gets the bot stream's envelope, and it is a turn.

``tests/fixtures/from-me-envelopes.json`` holds envelopes the server really builds (its own test pins them).
On the way out it drops ``bot_token`` and adds ``event``.
"""

from __future__ import annotations

from typing import Any, Dict

import pytest

from chatlytics_hermes.inbound import make_webhook_handler, webhook_body
from tests.test_owner_tagging import _FakeRequest, _dispatch, _lp_adapter, _post, _wh_adapter
from tests.test_trigger_context import ENVELOPES, OWNER

DM = ENVELOPES["third_party_dm"]
PEER = DM["entity_jid"]
GROUP = ENVELOPES["from_me_group"]["entity_jid"]


def _sent(env: Dict[str, Any] = DM, **more: Any) -> Dict[str, Any]:
    return {**env, "message_id": "WAMID-1", "ts": 1713484800000, "event": "message", **more}


async def _refused(body: Dict[str, Any], times: int = 1) -> Any:
    adapter, events = _wh_adapter(secret=False, allow_admin_from=[OWNER]), []  # type: ignore[var-annotated]

    async def record(event: Any) -> None:
        events.append(event)

    adapter.handle_message = record  # type: ignore[assignment]
    for _ in range(times):
        answer = await make_webhook_handler(adapter)(_FakeRequest(body, None))
        assert (answer.status, events) == (400, [])
    return adapter


NOT_A_TURN = {
    "a webhook rule": {"rule_id": "r1", "dispatch": {"reason": "webhook-rule", "god_mode": False}},
    "a rule, by its id": {"rule_id": "r1"},
    "a rule, by its reason": {"dispatch": {"reason": "webhook-rule", "god_mode": False}},
    "the bot's own send": {
        "event": "message.outbound", "direction": "outbound", "dispatch": {"reason": "bot-send", "god_mode": False},
    },
    "the bot's own send, by its direction": {"direction": "outbound"},
    "the bot's own send, by its reason": {"dispatch": {"reason": "bot-send", "god_mode": False}},
    "another event": {"event": "message.reaction"},
    "a control envelope": {"kind": "control"},
    "no dispatch": {"dispatch": None},
}


async def test_the_bots_own_envelope_is_a_turn() -> None:
    events = await _post(_wh_adapter(secret=False), _sent(), sign=False)
    assert len(events) == 1
    event = events[0]
    assert (event.source.chat_id, event.source.user_id, event.source.chat_type) == (PEER, PEER, "dm")
    assert (event.message_id, event.text) == ("WAMID-1", DM["text"])


async def test_it_makes_the_same_source_as_the_stream() -> None:
    stream = _lp_adapter()
    streamed = await _dispatch(stream, dict(DM))
    [posted] = await _post(_wh_adapter(secret=False), _sent(), sign=False)
    for field in ("platform", "chat_id", "user_id", "chat_type", "thread_id"):
        assert getattr(posted.source, field) == getattr(streamed.source, field)


async def test_the_reply_uses_the_session_it_came_on() -> None:
    adapter = _wh_adapter(secret=False)
    await _post(adapter, _sent(), sign=False)
    assert adapter._chat_session_map[PEER] == DM["session_id"]


async def test_a_group_and_a_newsletter_keep_their_type() -> None:
    [group] = await _post(_wh_adapter(secret=False), _sent(entity_jid=GROUP, chat_type="group"), sign=False)
    [channel] = await _post(
        _wh_adapter(secret=False), _sent(entity_jid="120363000000000102@newsletter", chat_type="newsletter"), sign=False,
    )
    assert (group.source.chat_type, channel.source.chat_type) == ("group", "channel")


async def test_a_signed_one_brings_the_channel_prompt_an_unsigned_one_does_not() -> None:
    body = _sent(channel_prompt="Be terse.")
    [signed] = await _post(_wh_adapter(secret=True), body, sign=True)
    [unsigned] = await _post(_wh_adapter(secret=False), body, sign=False)
    assert signed.channel_prompt.startswith("Be terse.")
    assert "Be terse." not in (unsigned.channel_prompt or "")


@pytest.mark.parametrize("more", list(NOT_A_TURN.values()), ids=list(NOT_A_TURN))
async def test_what_only_looks_like_it_never_starts_a_turn(more: Dict[str, Any]) -> None:
    body = _sent(**more)
    assert webhook_body(body) is body
    await _refused(body)


@pytest.mark.parametrize("name", [k for k, v in ENVELOPES.items() if v.get("trigger_source") == "from_me"])
async def test_an_unsigned_summon_is_refused_each_time_it_comes(name: str) -> None:
    adapter = await _refused(_sent(ENVELOPES[name]), times=2)
    assert adapter._chat_session_map == {}  # nothing else in the chat moves to the owner's session


async def test_an_unsigned_body_that_claims_a_summon_is_one_turn_when_sent_twice() -> None:
    body = {"chatId": PEER, "senderId": PEER, "text": "hi", "messageId": "WAMID-2", "trigger_source": "from_me"}
    adapter = _wh_adapter(secret=False)
    assert [len(await _post(adapter, body, sign=False)) for _ in range(2)] == [1, 0]


async def test_a_typed_id_in_the_envelope_is_refused_when_unsigned() -> None:
    for field in ("entity_jid", "sender_jid"):
        await _refused(_sent(**{field: "New rule"}))


def test_a_body_with_a_chat_id_is_left_alone() -> None:
    body = {**_sent(), "chatId": GROUP}
    assert webhook_body(body) is body
