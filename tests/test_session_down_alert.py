"""A bot whose own WhatsApp connection is down says so, though its stream is open (chatlytics-hermes#41)."""

from __future__ import annotations

import asyncio
import logging
from typing import Any, List

import httpx
import pytest

from chatlytics_hermes import adapter as adapter_mod
from tests.test_stream import TOKEN_A, FakeServer, _adapter, _until, server  # noqa: F401

UP = {"status": "WORKING", "connected": True, "stale": False}
DOWN = {"status": "STOPPED", "connected": False, "stale": False}


@pytest.fixture(autouse=True)
def _fast(monkeypatch: pytest.MonkeyPatch, caplog: Any) -> None:
    monkeypatch.setattr(adapter_mod, "_SESSION_CHECK_S", 0.01)
    caplog.set_level(logging.DEBUG, logger="chatlytics_hermes.adapter")


class Me:
    """Answers GET /bot/me with each status in turn, then the last one again."""

    def __init__(self, *answers: Any) -> None:
        self.answers: List[Any] = list(answers)
        self.asked = 0

    async def get(self, path: str) -> httpx.Response:
        assert path == "/api/v1/bot/me"
        answer = self.answers[min(self.asked, len(self.answers) - 1)]
        self.asked += 1
        if isinstance(answer, Exception):
            raise answer
        return answer if isinstance(answer, httpx.Response) else httpx.Response(200, json={"session_status": answer})


async def _watch(server: FakeServer, me: Me, checks: int, caplog: Any, **conn_state: Any) -> List[logging.LogRecord]:  # noqa: F811
    a, _ = _adapter(server)
    conn = adapter_mod._BotConn(TOKEN_A, index=0)
    conn.client = me  # type: ignore[assignment]
    for name, value in conn_state.items():
        setattr(conn, name, value)
    task = asyncio.create_task(a._watch_session(conn))
    try:
        if conn_state:
            await asyncio.sleep(0.1)
        else:
            await _until(lambda: me.asked >= checks)
        assert not task.done()
    finally:
        task.cancel()
    return [r for r in caplog.records if "the WhatsApp connection of bot" in r.getMessage()]


async def test_down_is_one_error_and_a_line_when_it_is_up_again(server: FakeServer, caplog: Any) -> None:  # noqa: F811
    lines = await _watch(server, Me(UP, DOWN, DOWN, DOWN, DOWN, UP), 8, caplog)
    assert [r.levelno for r in lines] == [logging.ERROR, logging.WARNING]
    text = lines[0].getMessage()
    assert "STOPPED" in text and "QR code" in text and TOKEN_A not in text


async def test_the_error_repeats(server: FakeServer, monkeypatch: pytest.MonkeyPatch, caplog: Any) -> None:  # noqa: F811
    monkeypatch.setattr(adapter_mod, "_STREAM_DOWN_REPEAT_S", 0.0)
    assert len(await _watch(server, Me(DOWN), 6, caplog)) >= 4


@pytest.mark.parametrize("answers", [
    (DOWN, UP, DOWN, UP),  # never two in a row
    (DOWN, {**DOWN, "stale": True}, DOWN, UP),
    (DOWN, {**DOWN, "status": "UNKNOWN"}, DOWN, UP),
    (DOWN, httpx.ConnectError("x"), DOWN, UP),
    (DOWN, httpx.Response(503), DOWN, UP),
    ({**DOWN, "stale": True},),  # a paused session, or a server that has stopped checking
    ({**DOWN, "status": "MUTED"},),
    ({**DOWN, "status": "UNKNOWN"},),
    (None,),  # the server can't tell
    ("odd",),
    (httpx.Response(200, json={}),),  # an older server
    (httpx.Response(200, json=[]),),
    (httpx.Response(200, text="<html>"),),
    (httpx.Response(503),),
    (httpx.ConnectError("x"),),
])
async def test_what_does_not_say_down_raises_nothing(server: FakeServer, caplog: Any, answers: Any) -> None:  # noqa: F811
    assert await _watch(server, Me(*answers), 4, caplog) == []


async def test_without_a_stream_the_stream_alert_is_enough(server: FakeServer, caplog: Any) -> None:  # noqa: F811
    me = Me(DOWN)
    assert await _watch(server, me, 0, caplog, down_from=1.0) == []
    assert me.asked == 0


async def test_the_watch_runs_while_connected_and_ends_with_the_adapter(
    server: FakeServer, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    watching: List[Any] = []

    async def watch(_self: Any, conn: Any) -> None:
        watching.append(conn)
        try:
            await asyncio.sleep(3600)
        finally:
            watching.remove(conn)

    monkeypatch.setattr(adapter_mod.ChatlyticsAdapter, "_watch_session", watch)
    a, _ = _adapter(server)
    assert await a.connect()
    await _until(lambda: watching == [a._conns[0]])
    await a.disconnect()
    await _until(lambda: watching == [])
