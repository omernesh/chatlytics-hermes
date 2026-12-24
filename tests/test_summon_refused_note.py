"""chatlytics-hermes#36: a summon that must not run tells the owner, and only the owner."""

from __future__ import annotations

import asyncio
from typing import Any, Dict

import pytest

from chatlytics_hermes import memory_strip
from tests.test_owner_tagging import WEBHOOK_SECRET, _post
from tests.test_summon_outbound import BOT_SESSION, _adapter
from tests.test_trigger_context import ENVELOPES, OWNER

LID = "137000000000000@lid"
WHY = "this host is too old"


@pytest.fixture(autouse=True)
def _refuse(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(memory_strip, "strip_ready", lambda: WHY)


async def _notes(adapter: Any) -> None:
    await asyncio.gather(*adapter._owner_notes)


async def _refused(env: Dict[str, Any]) -> Any:
    adapter, hub, conn = _adapter()
    turns = []

    async def record(event: Any) -> None:
        turns.append(event)

    adapter.handle_message = record
    await adapter._dispatch_envelope(env, conn)
    await _notes(adapter)
    assert turns == []
    return hub.left


@pytest.mark.parametrize("name", ["from_me_dm", "from_me_group"])
async def test_the_owner_gets_a_note_on_the_bots_own_number(name: str) -> None:
    env = {**ENVELOPES[name], "sender_jid": OWNER}
    ((session, chat, text),) = await _refused(env)
    assert (session, chat) == (BOT_SESSION, OWNER)
    assert WHY in text and str(env.get("chat_name") or env["entity_jid"]) in text


@pytest.mark.parametrize(
    "env",
    [
        {**ENVELOPES["from_me_dm"], "sender_jid": ENVELOPES["from_me_dm"]["entity_jid"]},
        {**ENVELOPES["from_me_dm"], "sender_jid": LID},
        {**ENVELOPES["from_me_dm"], "sender_jid": None},
        {**ENVELOPES["from_me_dm"], "session_id": "no spaces allowed"},
    ],
    ids=["the peer", "an unknown lid", "nobody", "a bad session"],
)
async def test_nobody_is_told_when_the_sender_may_not_be_the_owner(env: Dict[str, Any]) -> None:
    assert await _refused(env) == []


async def test_an_ordinary_turn_that_is_refused_sends_no_note() -> None:
    assert await _refused(dict(ENVELOPES["third_party_dm"])) == []


async def test_a_failed_note_is_logged_and_changes_nothing(caplog: pytest.LogCaptureFixture) -> None:
    adapter, hub, conn = _adapter()

    async def down(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("no server")

    hub.post = down
    await adapter._dispatch_envelope({**ENVELOPES["from_me_dm"], "sender_jid": OWNER}, conn)
    await _notes(adapter)
    assert "refused a turn the owner summoned" in caplog.text
    assert "could not tell the owner about a refused summon" in caplog.text


async def test_a_signed_webhook_does_the_same() -> None:
    adapter, hub, _ = _adapter()
    adapter.webhook_secret = WEBHOOK_SECRET
    env = ENVELOPES["from_me_dm"]
    assert await _post(adapter, {**env, "chatId": env["entity_jid"], "sender_jid": OWNER}, sign=True) == []
    await _notes(adapter)
    assert [(s, c) for s, c, _ in hub.left] == [(BOT_SESSION, OWNER)]
