"""chatlytics-hermes #52: concurrent webhook POSTs for one chat reach ``handle_message`` in
arrival order and never overlap; different chats do not wait on each other."""

from __future__ import annotations

import asyncio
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
    body: Dict[str, Any] = {"chatId": chat, "text": text, "senderId": "15550002222@c.us"}
    if mid is not None:
        body["messageId"] = mid
    return body


def _record(adapter: ChatlyticsAdapter) -> List[Any]:
    events: List[Any] = []

    async def _rec(event: Any) -> None:
        events.append(event)

    adapter.handle_message = _rec  # type: ignore[assignment]
    return events


# --- #52 ordering ----------------------------------------------------------


async def test_concurrent_posts_for_one_chat_reach_core_in_arrival_order(mock_health) -> None:
    adapter = _adapter()
    entered: List[str] = []
    running = 0
    overlapped = False

    async def _slow_first(event: Any) -> None:
        nonlocal running, overlapped
        running += 1
        overlapped = overlapped or running > 1
        try:
            if event.text == "one":
                await asyncio.sleep(0.3)  # the slow pre-dispatch step of the first message
            entered.append(event.text)
        finally:
            running -= 1

    adapter.handle_message = _slow_first  # type: ignore[assignment]
    await adapter.connect()
    try:
        tasks = []
        for text in ("one", "two", "three"):
            tasks.append(asyncio.create_task(_post(adapter, _msg(text, f"id-{text}"))))
            await asyncio.sleep(0.08)  # arrival order is one, two, three
        responses = await asyncio.gather(*tasks)
        assert [r.status_code for r in responses] == [200, 200, 200]
        assert entered == ["one", "two", "three"]
        assert overlapped is False
    finally:
        await adapter.disconnect()


async def test_a_slow_chat_does_not_hold_up_another_chat(mock_health) -> None:
    adapter = _adapter()
    done: List[str] = []

    async def _rec(event: Any) -> None:
        if event.text == "slow":
            await asyncio.sleep(0.4)
        done.append(event.text)

    adapter.handle_message = _rec  # type: ignore[assignment]
    await adapter.connect()
    try:
        slow = asyncio.create_task(_post(adapter, _msg("slow", "s1", CHAT)))
        await asyncio.sleep(0.08)
        fast = await _post(adapter, _msg("fast", "f1", OTHER_CHAT))
        assert fast.status_code == 200
        assert done == ["fast"]
        await slow
        assert done == ["fast", "slow"]
    finally:
        await adapter.disconnect()


async def test_the_per_chat_ordering_state_is_released(mock_health) -> None:
    adapter = _adapter()
    _record(adapter)
    await adapter.connect()
    try:
        for i in range(5):
            await _post(adapter, _msg("x", f"m{i}", f"12036310000000000{i}@g.us"))
        assert not adapter._webhook_order._gates
    finally:
        await adapter.disconnect()


async def test_the_gate_key_ignores_the_phone_jid_spelling(mock_health) -> None:
    adapter = _adapter()
    entered: List[str] = []

    async def _rec(event: Any) -> None:
        if event.text == "one":
            await asyncio.sleep(0.3)
        entered.append(event.text)

    adapter.handle_message = _rec  # type: ignore[assignment]
    await adapter.connect()
    try:
        first = asyncio.create_task(_post(adapter, _msg("one", "a1", "972544329000@c.us")))
        await asyncio.sleep(0.08)
        second = asyncio.create_task(_post(adapter, _msg("two", "a2", "972544329000:7@s.whatsapp.net")))
        await asyncio.gather(first, second)
        assert entered == ["one", "two"]
    finally:
        await adapter.disconnect()
