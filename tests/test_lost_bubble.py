"""A "working…" bubble whose answer is lost is still removed from the chat."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, List

import httpx
import pytest

from chatlytics_hermes import adapter as adapter_mod
from tests.test_send_once import CHAT, ERROR_PAGE, adapter, router, waits  # noqa: F401

SENT = {"status": "sent", "outcome": {"success": True, "message_id": "bub-1"}}


def _status(router: Any, *answers: Any) -> Any:  # noqa: F811
    return router.get(url__regex=r"/api/v1/send/[0-9a-f]+$").mock(side_effect=[httpx.Response(200, json=a) for a in answers])


@pytest.mark.parametrize("first", [httpx.ReadError("cut"), httpx.ReadTimeout("slow"), ERROR_PAGE], ids=["cut", "slow", "proxy"])
async def test_the_id_is_asked_for_and_nothing_is_sent_again(adapter, router, first) -> None:  # noqa: F811
    send = router.post("/api/v1/send").mock(side_effect=[first])
    asked = _status(router, {"status": "in_progress"}, SENT)
    await adapter._send_progress_bubble(CHAT)
    assert send.call_count == 1
    key = send.calls.last.request.headers["Idempotency-Key"]
    assert asked.call_count == 2 and asked.calls.last.request.url.path.endswith(key)
    assert adapter._progress_bubbles[CHAT][0] == "bub-1"


@pytest.mark.parametrize(("status", "asked_times", "warned"), [("not_found", 1, False), ("not_sent", 1, False), ("unknown", 1, True), (None, 5, True)])
async def test_a_bubble_that_isnt_there_or_cant_be_found(  # noqa: PLR0913
    adapter, router, waits, caplog, status, asked_times, warned,  # noqa: F811
) -> None:
    send = router.post("/api/v1/send").mock(side_effect=[httpx.ReadError("cut")])
    asked = _status(router, *[{"status": status}] * asked_times)
    with caplog.at_level(logging.WARNING):
        await adapter._send_progress_bubble(CHAT)
    assert (send.call_count, asked.call_count) == (1, asked_times)
    assert CHAT not in adapter._progress_bubbles
    assert ("may stay in the chat" in caplog.text) is warned


async def test_a_bubble_that_was_never_sent_is_not_asked_for(adapter, router) -> None:  # noqa: F811
    router.post("/api/v1/send").mock(side_effect=httpx.ConnectError("refused"))
    asked = _status(router, SENT)
    await adapter._send_progress_bubble(CHAT)
    assert not asked.called


async def test_a_bubble_found_after_its_turn_is_deleted(adapter, router, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setattr(adapter_mod, "_LATE_BUBBLE_WAIT_S", 0.02)
    answered = asyncio.Event()

    async def slow(_request: httpx.Request) -> httpx.Response:
        await answered.wait()
        raise httpx.ReadError("cut")

    router.post("/api/v1/send").mock(side_effect=slow)
    _status(router, SENT)
    deleted: List[Any] = []
    gone = asyncio.Event()

    def unsend(request: httpx.Request) -> httpx.Response:
        deleted.append(json.loads(request.content))
        gone.set()
        return httpx.Response(200, json={"success": True})

    router.post("/api/v1/actions").mock(side_effect=unsend)
    bubble = asyncio.create_task(adapter._send_progress_bubble(CHAT))
    await asyncio.sleep(0.02)
    bubble.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(bubble, 1)  # the end of the turn doesn't wait for the lost answer
    assert not deleted
    answered.set()
    await asyncio.wait_for(gone.wait(), 1)
    assert deleted[0]["action"] == "unsend" and deleted[0]["params"]["messageId"] == "bub-1"
    await asyncio.sleep(0)
    assert not adapter._late_bubbles and CHAT not in adapter._progress_bubbles


async def test_disconnect_ends_the_search_for_a_late_bubble(adapter, router, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setattr(adapter_mod, "_LATE_BUBBLE_WAIT_S", 0.0)

    async def never(_request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(30)
        return httpx.Response(200)

    router.post("/api/v1/send").mock(side_effect=never)
    bubble = asyncio.create_task(adapter._send_progress_bubble(CHAT))
    await asyncio.sleep(0.02)
    bubble.cancel()
    await asyncio.gather(bubble, return_exceptions=True)
    late = list(adapter._late_bubbles)
    assert late
    await adapter.disconnect()
    await asyncio.gather(*late, return_exceptions=True)
    assert all(task.cancelled() for task in late)
