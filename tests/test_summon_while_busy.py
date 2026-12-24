"""chatlytics-hermes#24: a summon in a chat with a running turn starts its own turn.

With ``display.busy_input_mode: steer`` the host adds a message's bare text to the running turn, so a
summon handled that way would lose its context line. It has a session of its own, so it never is.
"""

from __future__ import annotations

import asyncio
from typing import Any, List

import pytest

from tests.test_summon_outbound import _adapter
from tests.test_trigger_context import ENVELOPES


async def _until(check: Any) -> None:
    for _ in range(300):
        if check():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("timed out")


@pytest.mark.parametrize("name", ["from_me_dm", "from_me_group"])
async def test_a_summon_is_not_steered_into_the_running_turn(name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GATEWAY_ALLOW_ALL_USERS", "true")
    adapter, _hub, conn = _adapter()
    turns: List[Any] = []
    steered: List[Any] = []
    go = asyncio.Event()

    async def turn(event: Any) -> str:
        turns.append(event)
        if len(turns) == 1:
            await go.wait()
        return ""

    async def steer(event: Any, _session_key: str) -> bool:
        steered.append(event)
        return True

    adapter.set_message_handler(turn)
    adapter.set_busy_session_handler(steer)
    summon = ENVELOPES[name]
    plain = {k: v for k, v in summon.items() if k != "trigger_source"}
    plain.update(message_id="plain-1", sender_jid="15550009999@c.us")

    await adapter._dispatch_envelope(plain, conn)
    await _until(lambda: len(turns) == 1)
    await adapter._dispatch_envelope(dict(summon), conn)
    await _until(lambda: len(turns) == 2)
    assert steered == [] and turns[1].channel_prompt
    # The chat is busy: an ordinary message is steered.
    await adapter._dispatch_envelope({**plain, "message_id": "plain-2"}, conn)
    await _until(lambda: len(steered) == 1)
    go.set()
