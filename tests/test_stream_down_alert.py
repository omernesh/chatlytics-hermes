"""A bot stream that stays down raises an ERROR, reminds, and says when it is over (chatlytics-hermes#41)."""

from __future__ import annotations

import logging
from typing import Any, List

import pytest

from chatlytics_hermes import adapter as adapter_mod
from tests.test_stream import CHAT_A, SESSION_A, TOKEN_A, FakeServer, _adapter, _envelope, _until, server  # noqa: F401


def _lines(caplog: Any, text: str) -> List[logging.LogRecord]:
    return [r for r in caplog.records if text in r.getMessage()]


@pytest.fixture(autouse=True)
def _fast_retries(monkeypatch: pytest.MonkeyPatch, caplog: Any) -> None:
    monkeypatch.setattr(adapter_mod, "reconnect_delay", lambda *_a: 0.02)
    monkeypatch.setattr(adapter_mod, "_STREAM_FORCED_RETRY_S", 0.02)
    caplog.set_level(logging.DEBUG, logger="chatlytics_hermes.adapter")


@pytest.mark.parametrize("status", [503, 404])
async def test_a_lasting_outage_is_one_error_and_a_recovery_line(
    server: FakeServer, monkeypatch: pytest.MonkeyPatch, caplog: Any, status: int  # noqa: F811
) -> None:
    monkeypatch.setattr(adapter_mod, "_STREAM_DOWN_ALERT_S", 0.2)
    server.refuse[TOKEN_A] = [(status, {})] * 40
    server.push(TOKEN_A, _envelope(CHAT_A, SESSION_A, "back", "m1"))
    a, events = _adapter(server)
    assert await a.connect()
    try:
        await _until(lambda: _lines(caplog, "has had NO stream"))
        assert a.inbound_status()[0]["down_s"] is not None
        await _until(lambda: len(events) == 1, timeout=12)
        alerts = _lines(caplog, "has had NO stream")
        assert [r.levelno for r in alerts] == [logging.ERROR]
        assert str(status) in alerts[0].getMessage() and TOKEN_A not in alerts[0].getMessage()
        assert [r.levelno for r in _lines(caplog, "is receiving again")] == [logging.WARNING]
        assert a.inbound_status()[0]["down_s"] is None
    finally:
        await a.disconnect()


async def test_the_reminder_repeats(server: FakeServer, monkeypatch: pytest.MonkeyPatch, caplog: Any) -> None:  # noqa: F811
    monkeypatch.setattr(adapter_mod, "_STREAM_DOWN_ALERT_S", 0.0)
    monkeypatch.setattr(adapter_mod, "_STREAM_DOWN_REPEAT_S", 0.1)
    server.refuse[TOKEN_A] = [(503, {})] * 1000
    a, _ = _adapter(server)
    assert await a.connect()
    try:
        await _until(lambda: len(_lines(caplog, "has had NO stream")) >= 3)
        assert len(server.upgrade_attempts) > len(_lines(caplog, "has had NO stream"))
    finally:
        await a.disconnect()


async def test_a_short_outage_raises_no_alert(server: FakeServer, caplog: Any) -> None:  # noqa: F811
    server.refuse[TOKEN_A] = [(503, {})] * 5
    server.push(TOKEN_A, _envelope(CHAT_A, SESSION_A, "ok", "m1"))
    a, events = _adapter(server)
    assert await a.connect()
    try:
        await _until(lambda: len(events) == 1)
        assert not _lines(caplog, "has had NO stream") and not _lines(caplog, "is receiving again")
    finally:
        await a.disconnect()


async def test_an_outage_after_a_good_connection_counts_from_the_drop(
    server: FakeServer, monkeypatch: pytest.MonkeyPatch, caplog: Any  # noqa: F811
) -> None:
    calls: List[int] = []

    async def drops_after_the_first(**kwargs: Any) -> Any:
        calls.append(1)
        if len(calls) == 1:
            kwargs["on_open"]({"conn_id": "c1"})
            return adapter_mod.StreamOutcome(hello=True, close_code=1006, connected_s=900.0)
        return adapter_mod.StreamOutcome(error="TimeoutError")

    monkeypatch.setattr(adapter_mod, "run_stream_once", drops_after_the_first)
    monkeypatch.setattr(adapter_mod, "_STREAM_DOWN_ALERT_S", 0.3)
    a, _ = _adapter(server)
    assert await a.connect()
    try:
        await _until(lambda: len(calls) > 3)
        assert not _lines(caplog, "has had NO stream")  # The 900 connected seconds are not an outage.
        await _until(lambda: _lines(caplog, "has had NO stream"))
        assert "TimeoutError" in _lines(caplog, "has had NO stream")[0].getMessage()
    finally:
        await a.disconnect()
