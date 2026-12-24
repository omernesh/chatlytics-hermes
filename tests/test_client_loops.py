"""The gateway runs on one event loop and hermes-agent runs tools on others, with one ChatlyticsClient."""

from __future__ import annotations

import asyncio
import threading
from typing import Any, Iterator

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


async def test_one_loop_keeps_one_client(url: str) -> None:
    client = ChatlyticsClient(url, "t")
    await client.get("/fast")
    first = client._get_client()
    await asyncio.to_thread(_tool_call, client)
    assert client._get_client() is first
    await client.aclose()


async def test_clients_of_ended_loops_are_not_kept(url: str) -> None:
    client = ChatlyticsClient(url, "t")
    for _ in range(5):
        await asyncio.to_thread(_tool_call, client)
    assert len(client._clients) == 1
    await client.aclose()


async def test_aclose_closes_the_client_of_every_loop(url: str) -> None:
    client = ChatlyticsClient(url, "t")
    await client.get("/fast")
    mine = client._get_client()
    other = asyncio.new_event_loop()
    thread = threading.Thread(target=other.run_forever, daemon=True)
    thread.start()

    async def on_other() -> Any:
        await client.get("/fast")
        return client._get_client()

    theirs = await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(on_other(), other))
    assert theirs is not mine and not client.is_closed
    await client.aclose()
    assert client.is_closed and mine.is_closed
    for _ in range(50):
        if theirs.is_closed:
            break
        await asyncio.sleep(0.02)
    assert theirs.is_closed
    await client.aclose()
    other.call_soon_threadsafe(other.stop)
    thread.join(5)
    other.close()


async def test_many_threads_at_once(url: str) -> None:
    client = ChatlyticsClient(url, "t")
    assert await asyncio.gather(*(asyncio.to_thread(_tool_call, client) for _ in range(20))) == [200] * 20
    await client.aclose()
