"""The gateway runs on one event loop and hermes-agent runs tools on others, with one ChatlyticsClient."""

from __future__ import annotations

import asyncio
import contextlib
import gc
import os
import threading
import weakref
from typing import Any, Iterator, List

import pytest
from aiohttp import web

from chatlytics_hermes.client import ChatlyticsClient


@pytest.fixture
def url() -> Iterator[str]:
    """A server on a thread and loop of its own. ``/slow`` answers after 0.6 s."""
    ready, stop, box = threading.Event(), None, {}

    async def slow(_request: web.Request) -> web.Response:
        await asyncio.sleep(0.6)
        return web.json_response({"ok": True})

    async def fast(_request: web.Request) -> web.Response:
        return web.json_response({"ok": True})

    async def serve() -> None:
        nonlocal stop
        app = web.Application()
        app.router.add_get("/slow", slow)
        app.router.add_get("/fast", fast)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        box["port"], box["loop"], stop = site._server.sockets[0].getsockname()[1], asyncio.get_running_loop(), asyncio.Event()
        ready.set()
        await stop.wait()
        await runner.cleanup()

    thread = threading.Thread(target=asyncio.run, args=(serve(),), daemon=True)
    thread.start()
    assert ready.wait(5)
    yield f"http://127.0.0.1:{box['port']}"
    box["loop"].call_soon_threadsafe(stop.set)
    thread.join(5)


def _tool_call(client: ChatlyticsClient) -> Any:
    return asyncio.run(client.get("/fast")).status_code


async def test_a_tool_call_leaves_the_gateways_waiting_request_alone(url: str) -> None:
    client = ChatlyticsClient(url, "t")
    waiting = asyncio.create_task(client.get("/slow"))
    await asyncio.sleep(0.1)
    for _ in range(3):
        assert await asyncio.to_thread(_tool_call, client) == 200
        assert (await client.get("/fast")).status_code == 200
    assert (await waiting).status_code == 200
    await client.aclose()


async def test_the_gateway_keeps_one_client(url: str) -> None:
    client = ChatlyticsClient(url, "t")
    await client.get("/fast")
    first = client._client
    await asyncio.to_thread(_tool_call, client)
    await client.get("/fast")
    assert client._client is first and not first.is_closed
    await client.aclose()
    assert first.is_closed and client.is_closed
    await client.aclose()


def _in_unclosed_loop(client: ChatlyticsClient, loops: List[Any]) -> int:
    """What hermes-agent 1.0.8 does for most tool calls: a new loop in a new thread, and nobody closes it."""
    loop = asyncio.new_event_loop()
    loops.append(weakref.ref(loop))
    return loop.run_until_complete(client.get("/fast")).status_code


def _sockets() -> int:
    links = [os.path.join("/proc/self/fd", fd) for fd in os.listdir("/proc/self/fd")]
    found = 0
    for link in links:
        with contextlib.suppress(OSError):
            found += os.readlink(link).startswith("socket:")
    return found


@pytest.mark.filterwarnings("ignore::ResourceWarning", "ignore::pytest.PytestUnraisableExceptionWarning")
@pytest.mark.skipif(not os.path.isdir("/proc/self/fd"), reason="counts sockets in /proc")
async def test_a_tool_loop_that_is_never_closed_leaves_nothing_behind(url: str) -> None:
    client = ChatlyticsClient(url, "t")
    await client.get("/fast")
    sockets = _sockets()
    loops: List[Any] = []
    for _ in range(20):
        status: List[int] = []
        thread = threading.Thread(target=lambda: status.append(_in_unclosed_loop(client, loops)))
        thread.start()
        await asyncio.to_thread(thread.join)
        assert status == [200]
    gc.collect()
    assert [loop for loop in loops if loop() is not None] == []
    assert _sockets() <= sockets + 1  # the server may still be closing its end of the last one
    await client.aclose()


async def test_aclose_from_another_loop_closes_on_the_gateways(url: str) -> None:
    client = ChatlyticsClient(url, "t")
    await client.get("/fast")
    mine = client._client
    await asyncio.to_thread(asyncio.run, client.aclose())
    for _ in range(50):
        if mine.is_closed:
            break
        await asyncio.sleep(0.02)
    assert mine.is_closed and client.is_closed


def test_a_client_built_without_a_loop_works(url: str) -> None:
    client = ChatlyticsClient(url, "t")
    assert _tool_call(client) == 200 and _tool_call(client) == 200
    asyncio.run(client.aclose())


async def test_many_threads_at_once(url: str) -> None:
    client = ChatlyticsClient(url, "t")
    assert await asyncio.gather(*(asyncio.to_thread(_tool_call, client) for _ in range(20))) == [200] * 20
    await client.aclose()
