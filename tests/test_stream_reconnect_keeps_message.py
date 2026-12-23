"""A message whose dispatch a lost connection cancels is not lost, and not run twice (chatlytics-hermes#61).

The real adapter and stream client on a real socket. The server sends an unacked message again on the next one.
"""

from __future__ import annotations

import asyncio
from typing import Any, List

import pytest

from chatlytics_hermes import adapter as adapter_mod
from chatlytics_hermes import read_scope
from chatlytics_hermes import stream as stream_mod
from tests.test_stream import CHAT_A, SESSION_A, TOKEN_A, FakeServer, _adapter, _envelope, _until, server  # noqa: F401
from tests.test_trigger_context import ENVELOPES

# A copy, with the id the server sends: the shared example has none.
SUMMON = {**ENVELOPES["from_me_dm"], "message_id": "s1"}


@pytest.fixture(autouse=True)
def _short_waits(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(stream_mod, "DRAIN_TIMEOUT_S", 0.05)
    monkeypatch.setattr(adapter_mod, "reconnect_delay", lambda *_a: 0.02)
    yield
    read_scope._bound.clear()
    read_scope._scopes.clear()


def _hang_once(real: Any, calls: List[Any]) -> Any:
    """``real``, except that the first call never returns, as a request on a dead network."""

    async def call(*args: Any, **kwargs: Any) -> Any:
        calls.append(args)
        if len(calls) == 1:
            await asyncio.Event().wait()
        return await real(*args, **kwargs)

    return call


async def _drop_socket(srv: FakeServer, calls: List[Any]) -> None:
    """Lose the connection while the first dispatch hangs, then wait until the re-sent copy is acked."""
    await _until(lambda: calls)
    await srv.ws_conns[0]["ws"].close()
    await _until(lambda: len(srv.ws_conns) == 2 and srv.acks)


async def test_a_summon_cancelled_while_it_opens_runs_when_it_is_sent_again(
    server: FakeServer, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    a, events = _adapter(server)
    calls: List[Any] = []
    monkeypatch.setattr(a, "_learn_own_session", _hang_once(a._learn_own_session, calls))
    server.push(TOKEN_A, SUMMON, "id-1")
    assert await a.connect()
    try:
        await _drop_socket(server, calls)
        assert len(events) == 1
        # And a further copy of the same summon is still a duplicate.
        server.push(TOKEN_A, SUMMON, "id-2")
        await _until(lambda: len(server.acks) == 2)
        assert len(events) == 1
    finally:
        await a.disconnect()


async def test_a_message_cancelled_before_the_gateway_has_it_runs_when_it_is_sent_again(
    server: FakeServer, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    a, events = _adapter(server)
    calls: List[Any] = []
    real = adapter_mod.report_gateway_refusal

    def cancelled_once(*args: Any, **kwargs: Any) -> None:
        # The last step before the hand-over. Nothing on this path awaits today, so raise it here.
        calls.append(args)
        if len(calls) == 1:
            raise asyncio.CancelledError
        real(*args, **kwargs)

    monkeypatch.setattr(adapter_mod, "report_gateway_refusal", cancelled_once)
    server.push(TOKEN_A, _envelope(CHAT_A, SESSION_A, "hello", "m1"))
    assert await a.connect()
    try:
        await _drop_socket(server, calls)
        assert [e.text for e in events] == ["hello"]
    finally:
        await a.disconnect()


@pytest.mark.parametrize("edited", [False, True])
async def test_a_message_the_gateway_already_has_is_not_run_again(
    server: FakeServer, monkeypatch: pytest.MonkeyPatch, edited: bool  # noqa: F811
) -> None:
    a, _ = _adapter(server)
    calls: List[Any] = []

    async def done(_event: Any) -> None:
        return None

    a.handle_message = _hang_once(done, calls)  # type: ignore[assignment]
    server.push(TOKEN_A, {**_envelope(CHAT_A, SESSION_A, "hello", "m1"), "edited": edited})
    assert await a.connect()
    try:
        await _drop_socket(server, calls)
        assert len(calls) == 1
    finally:
        await a.disconnect()
