"""hermes-agent's own runner asks for an approval through the plugin, and gets the owner's answer (#139).

Other tests call the plugin's method themselves, so they passed while the runner no longer called it.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from chatlytics_hermes.host_names import APPROVAL, host_attr
from tests.test_approval_match import _entry_class
from tests.test_questions import CHAT_ID, SESSION_KEY, _adapter_with_client, _resolved_envelope

# Versions before 0.22 have no such module. There the runner looks for send_exec_approval itself.
TurnRunner = pytest.importorskip("gateway.run_turn_runner").TurnRunner


@pytest.fixture
def item() -> Any:
    queues = host_attr(APPROVAL, "_gateway_queues")
    entry = _entry_class()({"command": "rm -r /tmp/a", "description": "dangerous", "pattern_keys": []})
    queues[SESSION_KEY] = [entry]
    yield entry
    queues.pop(SESSION_KEY, None)


async def _ask(item: Any) -> Any:
    adapter, fake = _adapter_with_client()
    real, loop = fake.post, asyncio.get_running_loop()

    async def post(path: str, *, json: Any = None, timeout: Any = None, headers: Any = None) -> Any:
        return await real(path, json=json)

    fake.post = post  # type: ignore[method-assign]
    runner = TurnRunner.__new__(TurnRunner)
    runner._runner = None
    runner._ctx = SimpleNamespace(
        _status_adapter=adapter, _status_chat_id=CHAT_ID, _status_thread_metadata=None, session_key=SESSION_KEY,
        _run_still_current=lambda: True, source=None,
    )
    runner._schedule = lambda coro, *_a, **_k: asyncio.run_coroutine_threadsafe(coro, loop)
    runner._close_native_stream_boundary = lambda *_a, **_k: None
    await asyncio.to_thread(runner._render_approval_sync, item.data)
    return adapter, fake


def _posts(fake: Any) -> List[Dict[str, Any]]:
    return [{"path": c["path"], **c["json"]} for c in fake.post_calls]


async def test_the_runner_asks_the_owner_and_gets_the_answer(item: Any) -> None:
    adapter, fake = await _ask(item)
    (question,) = _posts(fake)
    assert question["path"] == "/api/v1/bot/questions" and "rm -r /tmp/a" in question["text"]
    await adapter._handle_control_envelope(_resolved_envelope(question["request_id"], "approved"))
    assert item.result == "once"


async def test_a_question_that_timed_out_is_a_new_message_not_an_edit(item: Any) -> None:
    """Later versions edit the card when its time is up. The plugin's id for it is a question's, not a message's."""
    _, fake = await _ask(item)
    if getattr(item, "settle", None) is None:
        return  # 0.22 says nothing when an approval times out
    item.settle("timeout")
    for _ in range(100):
        if len(fake.post_calls) > 1:
            break
        await asyncio.sleep(0.05)
    notice = _posts(fake)[1]
    assert (notice["path"], notice["chatId"]) == ("/api/v1/send", CHAT_ID) and "edit_message_id" not in notice
    assert "rm -r /tmp/a" not in notice["text"]
