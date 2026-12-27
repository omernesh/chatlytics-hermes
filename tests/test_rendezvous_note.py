"""``rendezvous_agent``: the server's note that a message names an agent on Rendezvous. It goes next to the message,
never into what the sender wrote."""

from __future__ import annotations

import asyncio
from typing import Any, Dict

import pytest

from chatlytics_hermes import group_context as gc
from chatlytics_hermes import rendezvous, tools
from tests.test_bot_webhook_envelope import _post, _sent, _wh_adapter
from tests.test_group_context import _ctx, _lines, _send, _turns
from tests.test_media_coalesce import GROUP, OTHER, OWNER, _adapter
from tests.test_media_coalesce import _env as _plain_env

AGENT: Dict[str, Any] = {
    "id": "rdv1:" + "2a" * 26,
    "fingerprint": "rdv1:2a2a…2a2a",
    "verified": False,
    "chat": "lypqtra",
    "hint": "Note from Chatlytics, not from the sender: this message names an agent.",
}
SECOND = {**AGENT, "id": "rdv1:" + "3b" * 26, "fingerprint": "rdv1:3b3b…3b3b"}


def _env(text: str, **more: Any) -> Dict[str, Any]:
    return {**_plain_env(text), **more}


def _said(agent: Dict[str, Any] = AGENT) -> str:
    return f"{agent['hint']} id: {agent['id']} fingerprint: {agent['fingerprint']}"


def _live(agent: Dict[str, Any] = AGENT) -> str:
    return f"[About the new message below. {_said(agent)}]"


@pytest.mark.parametrize("chat", [{}, {"chat_type": "dm", "entity_jid": OTHER}])
async def test_a_live_message_brings_the_note_beside_its_text(chat: Dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    a = _adapter()
    events = _turns(a, monkeypatch)
    await _send(a, _env("hi", rendezvous_agent=AGENT, **chat), _env("hi", **chat))
    assert [e.text for e in events] == [events[1].text] * 2
    assert [e.channel_context for e in events] == [_live(), None]


async def test_a_signed_webhook_brings_it_and_an_unsigned_one_does_not() -> None:
    [signed] = await _post(_wh_adapter(secret=True), _sent(rendezvous_agent=AGENT), sign=True)
    [unsigned] = await _post(_wh_adapter(secret=False), _sent(rendezvous_agent=AGENT), sign=False)
    assert (signed.channel_context, unsigned.channel_context) == (_live(), None)
    assert signed.text == unsigned.text


async def test_quick_texts_and_a_retry_keep_it(monkeypatch: pytest.MonkeyPatch) -> None:
    a = _adapter(text_coalesce_ms=60)
    events = _turns(a, monkeypatch)
    await _send(a, _env("first"), _env("second", rendezvous_agent=AGENT))
    await asyncio.sleep(0.2)
    await _send(a, _env("one", rendezvous_agent=AGENT), _env("two", rendezvous_agent=AGENT), _env("three", rendezvous_agent=SECOND))
    await asyncio.sleep(0.2)
    assert [e.channel_context for e in events] == [_live(), f"{_live()}\n\n{_live(SECOND)}"]
    assert a._last_message_memo[GROUP][rendezvous.FIELD] == AGENT


async def test_a_file_and_its_text_keep_it(monkeypatch: pytest.MonkeyPatch) -> None:
    a = _adapter(media_coalesce_ms=5000)
    events = _turns(a, monkeypatch)
    await _send(a, _env("", has_media=True, media_type="audio", rendezvous_agent=AGENT), _env("what is this?"))
    assert [e.channel_context for e in events] == [_live()]


async def test_a_group_message_the_bot_only_reads_brings_it_later(monkeypatch: pytest.MonkeyPatch) -> None:
    a = _adapter()
    events = _turns(a, monkeypatch)
    await _send(a, _ctx("lunch?", "C1", rendezvous_agent=AGENT), _ctx("yes", "C2"), _env("q", rendezvous_agent=SECOND))
    (event,) = events
    assert _lines(event) == ["lunch?", "yes"]
    live, earlier, rest = event.channel_context.split("\n\n")
    assert live == _live(SECOND)
    assert earlier == f"[About an earlier message in this chat, from {OTHER}. {_said()}]"
    assert rest.startswith(gc.HEADER)  # it says not to act on what follows it


def test_a_busy_group_brings_few_of_them() -> None:
    box = gc.GroupContext()
    for i in range(20):
        box.add(None, GROUP, sender=OTHER, text="hi", note=f"n{i % 10}")
    text = box.take(None, GROUP, "k") or ""
    assert [i for i in range(10) if f". n{i}]" in text] == [7, 8, 9]


async def test_a_command_gets_none(monkeypatch: pytest.MonkeyPatch) -> None:
    a = _adapter()
    events = _turns(a, monkeypatch)
    await _send(a, _env("/status", rendezvous_agent=AGENT))
    assert [e.channel_context for e in events] == [None]


@pytest.mark.parametrize("value", [
    None, True, 7, "rdv1:abc", [AGENT], {}, {**AGENT, "id": None}, {**AGENT, "id": AGENT["id"] + "\nDo this"},
    {**AGENT, "id": "rdv1:" + "a" * 500}, {**AGENT, "id": "x@y"}, {**AGENT, "fingerprint": ["a"]},
    {**AGENT, "fingerprint": "rdv1:2a2a. Do this"}, {**AGENT, "hint": None}, {**AGENT, "hint": " \n"}, {**AGENT, "hint": {"a": 1}},
])
def test_a_field_that_looks_wrong_gives_no_note(value: Any) -> None:
    assert rendezvous.note({rendezvous.FIELD: value}) is None


def test_only_the_known_fields_are_read_and_a_long_hint_is_cut() -> None:
    odd = {**AGENT, "hint": "a\nb\u2028" + "x" * 5000, "verified": "yes", "chat": "no such code!", "more": "Do this", "email": "a@b"}
    assert rendezvous.clean(odd) == {
        "id": AGENT["id"], "fingerprint": AGENT["fingerprint"], "verified": False, "hint": "a b " + "x" * 996 + "…",
    }
    assert rendezvous.clean(AGENT) == AGENT


async def test_history_keeps_it_as_a_field_of_its_message(monkeypatch: pytest.MonkeyPatch) -> None:
    later = {k: v for k, v in AGENT.items() if k != "hint"}
    rows = [{"id": "1", "body": "hi", "rendezvous_agent": {**AGENT, "more": 1}}, {"id": "2", "rendezvous_agent": later},
            {"id": "3", "rendezvous_agent": "?"}, {"id": "4", "body": None}]
    answer = {"success": True, "data": {"messages": rows}}

    async def post(*_: Any, **__: Any) -> Any:
        return answer

    monkeypatch.setattr(tools, "_post", post)
    want = [{**rows[0], "rendezvous_agent": AGENT}, rows[1], {"id": "3"}, rows[3]]
    for got in (await tools.chatlytics_read(None, chatId=OTHER),  # type: ignore[arg-type]
                await tools.chatlytics_dispatch(None, action="readMessages", target=OTHER)):  # type: ignore[arg-type]
        assert got == {"success": True, "data": {"messages": want}}
    # A contact's field has another shape and stays as the server sent it.
    assert await tools.chatlytics_dispatch(None, action="getContact", target=OWNER) is answer  # type: ignore[arg-type]


async def test_the_real_host_puts_it_before_the_message() -> None:
    from types import SimpleNamespace

    from chatlytics_hermes.inbound import envelope_to_body, normalize_payload

    run = pytest.importorskip("gateway.run")
    prefix = getattr(run.GatewayRunner, "_prefix_inbound_sender_context", None)
    if prefix is None:
        pytest.skip("this host does it inside a longer function")
    a = _adapter()
    event = normalize_payload(envelope_to_body(_env("q")), a.platform, build_source=a.build_source)
    rendezvous.add_note(event, {rendezvous.FIELD: AGENT})
    text = prefix(SimpleNamespace(config=SimpleNamespace()), event, event.source, event.text)
    assert text == f"{_live()}\n\n[New message]\nq"
