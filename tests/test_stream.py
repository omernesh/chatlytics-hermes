"""v5.0.0 — WebSocket bot stream client (chatlytics#793 Phase 3).

Every test runs the REAL adapter (``connect()`` → per-bot ``_inbound_loop``
→ ``run_stream_once``) against a local fake chatlytics
server built on aiohttp: a ``chatlytics.bot.v1`` WebSocket endpoint plus the
send, health and bot/me routes. The retired long-poll routes are tripwires:
they answer 410 and any request to them fails the test. No respx — the stream and
the HTTP calls hit real sockets on 127.0.0.1.

Covered: happy path (hello → ready{caps:["control"]} → env → ack), dedupe
on ``env.id``, resume cursor, pong under a server heartbeat, watchdog, pull
mode lifecycle, ``transport: longpoll`` ignored with a warning, 404/426 stop
and recover, transient 503 retried, 1012/1013 reconnect, 4409 long backoff, 4401 stop, multiplex
(two bots → two sockets → replies on the right bearer), status reporting.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Dict, List, Optional, Tuple

import pytest
from aiohttp import WSMsgType, web

from chatlytics_hermes import adapter as adapter_mod
from chatlytics_hermes import stream as stream_mod
from chatlytics_hermes.adapter import ChatlyticsAdapter
from chatlytics_hermes.stream import DedupeCache, StreamOutcome, reconnect_delay
from tests._fixtures import FakePlatformConfig

TOKEN_A = "sk_bot_" + "A" * 43
TOKEN_B = "sk_bot_" + "B" * 43
CHAT_A = "120363000000000201@g.us"
CHAT_B = "120363000000000202@g.us"
SESSION_A = "1a2b3c4d_mybot"
SESSION_B = "1a2b3c4d_owner"


def _bearer(request: web.Request) -> str:
    return request.headers.get("Authorization", "").removeprefix("Bearer ")


def _envelope(chat: str, session: str, text: str, mid: str) -> Dict[str, Any]:
    return {
        "session_id": session,
        "chat_type": "group",
        "entity_jid": chat,
        "sender_jid": "12025550100@c.us",
        "text": text,
        "message_id": mid,
        "ts": 1719000000000,
    }


class FakeServer:
    """Minimal chatlytics: stream + send, per bot token."""

    def __init__(self) -> None:
        self.stream_enabled = True
        self.disabled_status = 404
        self.next_seq: Dict[str, int] = {}
        self.pending: Dict[str, List[Dict[str, Any]]] = {}  # stream env frames
        self.refuse: Dict[str, List[Tuple[int, Dict[str, str]]]] = {}
        self.close_next: Dict[str, List[Tuple[int, Optional[Dict[str, Any]]]]] = {}
        self.heartbeat: Optional[float] = None
        self.silent = False  # True: never send anything after hello (watchdog test)
        self.ws_conns: List[Dict[str, Any]] = []  # {token, ready, at, protocol}
        self.acks: List[Tuple[str, str]] = []
        self.longpoll_hits: List[str] = []  # requests to the retired routes
        self.sends: List[Tuple[str, Dict[str, Any]]] = []
        self.upgrade_attempts: List[Tuple[str, float]] = []
        self.upgrade_headers: List[Dict[str, str]] = []
        self.wake = asyncio.Event()
        self.runner: Optional[web.AppRunner] = None
        self.base_url = ""

    # --- helpers --------------------------------------------------------
    def push(self, token: str, envelope: Dict[str, Any], env_id: Optional[str] = None) -> None:
        seq = self.next_seq.get(token, 0) + 1
        self.next_seq[token] = seq
        self.pending.setdefault(token, []).append(
            {
                "t": "env",
                "seq": seq,
                "cursor": f"cur-{seq}",
                "id": env_id or f"id-{envelope.get('message_id')}",
                "envelope": envelope,
                "delivery_count": 1,
            }
        )
        self.wake.set()

    def conns_for(self, token: str) -> List[Dict[str, Any]]:
        return [c for c in self.ws_conns if c["token"] == token]

    # --- routes ---------------------------------------------------------
    async def stream(self, request: web.Request) -> web.StreamResponse:
        token = _bearer(request)
        self.upgrade_attempts.append((token, time.monotonic()))
        self.upgrade_headers.append(dict(request.headers))
        if not self.stream_enabled:
            return web.Response(status=self.disabled_status, text="Not Found")
        if self.refuse.get(token):
            status, headers = self.refuse[token].pop(0)
            return web.json_response({"error": "refused"}, status=status, headers=headers)
        ws = web.WebSocketResponse(
            protocols=("chatlytics.bot.v1",), heartbeat=self.heartbeat, autoping=True
        )
        await ws.prepare(request)
        conn: Dict[str, Any] = {"token": token, "ready": None, "at": time.monotonic(), "protocol": ws.ws_protocol, "ws": ws}
        self.ws_conns.append(conn)
        await ws.send_json(
            {
                "t": "hello", "v": 1, "conn_id": f"conn-{len(self.ws_conns)}", "bot_fp": "fp",
                "session_id": "s", "heartbeat_ms": 30000, "max_inflight": 32,
                "server_acked_cursor": "", "resume_hint_ms": 1000,
            }
        )
        msg = await ws.receive(timeout=5)
        conn["ready"] = json.loads(msg.data)
        sent = 0
        while not ws.closed:
            if not self.silent:
                for frame in list(self.pending.get(token, [])):
                    if frame["seq"] > sent:
                        await ws.send_json(frame)
                        sent = frame["seq"]
            if self.close_next.get(token) and not self.pending.get(token):
                code, reconnect = self.close_next[token].pop(0)
                if reconnect is not None:
                    await ws.send_json({"t": "reconnect", **reconnect})
                await ws.close(code=code)
                break
            try:
                msg = await ws.receive(timeout=0.05)
            except asyncio.TimeoutError:
                continue
            if msg.type == WSMsgType.TEXT:
                frame = json.loads(msg.data)
                if frame.get("t") == "ack":
                    self.acks.append((token, frame["cursor"]))
                    upto = int(frame["cursor"].split("-")[1])
                    self.pending[token] = [f for f in self.pending.get(token, []) if f["seq"] > upto]
            elif msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.ERROR):
                break
        return ws

    async def retired(self, request: web.Request) -> web.Response:
        self.longpoll_hits.append(f"{request.method} {request.path}")
        return web.json_response({"error": "longpoll_retired"}, status=410)

    async def send(self, request: web.Request) -> web.Response:
        self.sends.append((_bearer(request), await request.json()))
        return web.json_response({"success": True, "messageId": "m-1"})

    async def health(self, request: web.Request) -> web.Response:
        return web.json_response({"status": "ok", "webhook_registered": True})

    async def me(self, request: web.Request) -> web.Response:
        return web.json_response({"bot": {"name": "bot-" + _bearer(request)[7:8]}})

    async def start(self) -> None:
        app = web.Application()
        app.router.add_get("/api/v1/bot/stream", self.stream)
        app.router.add_get("/api/v1/bot/updates", self.retired)
        app.router.add_post("/api/v1/bot/updates/ack", self.retired)
        app.router.add_post("/api/v1/send", self.send)
        app.router.add_get("/health", self.health)
        app.router.add_get("/api/v1/bot/me", self.me)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        self.base_url = f"http://127.0.0.1:{port}"

    async def stop(self) -> None:
        if self.runner is not None:
            await self.runner.cleanup()


async def _until(pred, timeout: float = 5.0, step: float = 0.02) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return
        await asyncio.sleep(step)
    raise AssertionError("condition not met within %.1fs" % timeout)


@pytest.fixture
async def server():
    srv = FakeServer()
    await srv.start()
    yield srv
    await srv.stop()
    assert srv.longpoll_hits == [], "the retired long-poll routes were called"


def _adapter(server: FakeServer, *, transport: Optional[str] = None, extra_tokens=None, text_coalesce_ms: int = 0):
    extra: Dict[str, Any] = {
        "base_url": server.base_url,
        "bot_token": TOKEN_A,
        "inbound_mode": "longpoll",
        "text_coalesce_ms": text_coalesce_ms,  # its own tests: test_text_coalesce.py
    }
    if transport:
        extra["transport"] = transport
    if extra_tokens:
        extra["extra_bot_tokens"] = extra_tokens
    a = ChatlyticsAdapter(FakePlatformConfig(extra=extra))
    events: List[Any] = []

    async def _record(event: Any) -> None:
        events.append(event)

    a.handle_message = _record  # type: ignore[assignment]
    return a, events


# --------------------------------------------------------------------------
# Pure policy
# --------------------------------------------------------------------------


def test_dedupe_cache_bounds() -> None:
    d = DedupeCache(max_items=3, ttl_s=3600)
    for i in range(5):
        d.add(f"x{i}")
    assert len(d) == 3 and not d.seen("x0") and d.seen("x4")
    d2 = DedupeCache(max_items=10, ttl_s=0.0)
    d2.add("y")
    time.sleep(0.01)
    assert not d2.seen("y")


def test_reconnect_delay_policy() -> None:
    # reconnect frame: after_ms .. 2*after_ms
    o = StreamOutcome(close_code=1012, reconnect_reason="deploy", reconnect_after_ms=1000)
    assert all(1.0 <= reconnect_delay(o, 3, 0) <= 2.0 for _ in range(50))
    # token_rotated after_ms 0 → now
    o = StreamOutcome(close_code=1012, reconnect_reason="token_rotated", reconnect_after_ms=0)
    assert reconnect_delay(o, 5, 0) == 0.0
    # 4409: long backoff, escalating, capped
    o = StreamOutcome(close_code=4409, reconnect_reason="superseded", reconnect_after_ms=0)
    assert 60.0 <= reconnect_delay(o, 0, 1) <= 90.0
    assert 300.0 <= reconnect_delay(o, 0, 9) <= 450.0
    # Retry-After honoured
    o = StreamOutcome(http_status=503, retry_after_s=2.0)
    assert reconnect_delay(o, 0, 0) >= 2.0
    # full jitter within cap
    o = StreamOutcome(close_code=1013)
    assert all(0.0 <= reconnect_delay(o, 20, 0) <= 30.0 for _ in range(50))
    # classification
    assert StreamOutcome(http_status=404).unavailable
    assert StreamOutcome(http_status=426).unavailable
    assert not StreamOutcome(http_status=503).unavailable
    assert StreamOutcome(close_code=4401).auth_rejected
    assert StreamOutcome(http_status=401).auth_rejected


def _mk_adapter(**extra: Any) -> ChatlyticsAdapter:
    return ChatlyticsAdapter(FakePlatformConfig(extra={"bot_token": TOKEN_A, **extra}))


def _retired_warnings(caplog) -> List[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.WARNING and "retired long-poll" in r.getMessage()
    ]


@pytest.mark.parametrize("value", ["auto", "stream", "Stream", ""])
def test_transport_stream_values_are_silent(value: str, caplog) -> None:
    caplog.set_level(logging.WARNING, logger="chatlytics_hermes.adapter")
    assert _mk_adapter(transport=value).transport == (value.lower() or "auto")
    assert caplog.records == []


@pytest.mark.parametrize("value", ["longpoll", "LongPoll", " LONGPOLL "])
def test_transport_longpoll_warns_once_and_becomes_auto(value: str, caplog) -> None:
    caplog.set_level(logging.WARNING, logger="chatlytics_hermes.adapter")
    assert _mk_adapter(transport=value).transport == "auto"
    assert len(_retired_warnings(caplog)) == 1
    assert len(caplog.records) == 1
    assert "Remove the setting" in _retired_warnings(caplog)[0]


def test_transport_env_wins_and_unknown_values_become_auto(monkeypatch, caplog) -> None:
    caplog.set_level(logging.WARNING, logger="chatlytics_hermes.adapter")
    assert _mk_adapter(transport="bogus").transport == "auto"
    assert "is not one of auto/stream" in caplog.text
    caplog.clear()
    monkeypatch.setenv("CHATLYTICS_TRANSPORT", "stream")
    assert _mk_adapter(transport="longpoll").transport == "stream"
    assert caplog.records == []
    monkeypatch.setenv("CHATLYTICS_TRANSPORT", "longpoll")
    assert _mk_adapter(transport="stream").transport == "auto"
    assert len(_retired_warnings(caplog)) == 1


# --------------------------------------------------------------------------
# Stream happy path, ack, dedupe, resume
# --------------------------------------------------------------------------


async def test_stream_happy_path_ready_caps_ack(server: FakeServer) -> None:
    a, events = _adapter(server)
    server.push(TOKEN_A, _envelope(CHAT_A, SESSION_A, "hello", "m1"))
    assert await a.connect()
    try:
        await _until(lambda: len(events) == 1 and server.acks)
        conn = server.conns_for(TOKEN_A)[0]
        assert conn["protocol"] == "chatlytics.bot.v1"
        assert conn["ready"]["t"] == "ready" and conn["ready"]["caps"] == ["control"]
        assert "cursor" not in conn["ready"]  # nothing acked yet
        assert events[0].source.chat_id == CHAT_A
        assert server.acks == [(TOKEN_A, "cur-1")]
        assert a._conns[0].cursor == "cur-1"
        assert a._conns[0].transport == "stream"
        st = a.inbound_status()
        assert st[0]["transport"] == "stream" and st[0]["configured"] == "auto"
        assert "sk_bot_" not in json.dumps(st)
        # session threading for the reply path
        assert a._resolve_session_for_chat(CHAT_A) == SESSION_A
    finally:
        await a.disconnect()


async def test_stream_dedupes_on_env_id_and_still_acks(server: FakeServer) -> None:
    a, events = _adapter(server)
    server.push(TOKEN_A, _envelope(CHAT_A, SESSION_A, "one", "m1"), env_id="SAME")
    server.push(TOKEN_A, _envelope(CHAT_A, SESSION_A, "one again", "m1"), env_id="SAME")
    server.push(TOKEN_A, _envelope(CHAT_A, SESSION_A, "two", "m2"), env_id="OTHER")
    assert await a.connect()
    try:
        await _until(lambda: (TOKEN_A, "cur-3") in server.acks)
        assert [e.text for e in events] == ["one", "two"]
        assert [c for _, c in server.acks] == ["cur-1", "cur-2", "cur-3"]
    finally:
        await a.disconnect()


async def test_two_quick_texts_are_one_turn_and_both_are_acked(server: FakeServer) -> None:
    a, events = _adapter(server, text_coalesce_ms=100)  # chatlytics-hermes#65
    server.push(TOKEN_A, _envelope(CHAT_A, SESSION_A, "one", "m1"))
    server.push(TOKEN_A, _envelope(CHAT_A, SESSION_A, "two", "m2"))
    assert await a.connect()
    try:
        await _until(lambda: len(server.acks) == 2)  # just after the hand-over
        assert [e.text for e in events] == ["one\ntwo"]
        assert [c for _, c in server.acks] == ["cur-1", "cur-2"]
    finally:
        await a.disconnect()


async def test_reconnect_resumes_cursor_and_dedupes_redelivery(server: FakeServer, monkeypatch) -> None:
    a, events = _adapter(server)
    server.push(TOKEN_A, _envelope(CHAT_A, SESSION_A, "first", "m1"))
    server.close_next[TOKEN_A] = [(1012, {"reason": "deploy", "after_ms": 50})]
    assert await a.connect()
    try:
        await _until(lambda: len(server.conns_for(TOKEN_A)) == 2 and server.conns_for(TOKEN_A)[1]["ready"])
        second = server.conns_for(TOKEN_A)[1]
        assert second["ready"]["cursor"] == "cur-1"  # resume from the acked position
        assert second["ready"]["caps"] == ["control"]  # advertised on every connect
        assert second["at"] - server.conns_for(TOKEN_A)[0]["at"] >= 0.05
        # A redelivery of the same id on the new socket is acked, not re-run.
        server.next_seq[TOKEN_A] = 1
        server.push(TOKEN_A, _envelope(CHAT_A, SESSION_A, "first", "m1"))
        await _until(lambda: server.acks.count((TOKEN_A, "cur-2")) == 1)
        assert [e.text for e in events] == ["first"]
    finally:
        await a.disconnect()


async def test_answers_server_pings(server: FakeServer) -> None:
    """Server heartbeat 0.2s closes a socket that does not pong."""
    server.heartbeat = 0.2
    a, _ = _adapter(server)
    assert await a.connect()
    try:
        await _until(lambda: server.conns_for(TOKEN_A))
        await asyncio.sleep(1.2)
        assert len(server.conns_for(TOKEN_A)) == 1  # never dropped
        assert a._conns[0].transport == "stream"
    finally:
        await a.disconnect()


async def test_watchdog_reconnects_a_silent_socket(server: FakeServer, monkeypatch) -> None:
    monkeypatch.setattr(stream_mod, "WATCHDOG_S", 0.3)
    server.silent = True  # no pings (aiohttp server without heartbeat), no frames
    a, _ = _adapter(server)
    assert await a.connect()
    try:
        await _until(lambda: len(server.conns_for(TOKEN_A)) >= 2, timeout=5)
    finally:
        await a.disconnect()


# --------------------------------------------------------------------------
# Pull mode, old long-poll settings, no stream route, transient refusals
# --------------------------------------------------------------------------


async def test_pull_mode_starts_the_inbound_task_and_disconnect_cancels_it(server: FakeServer) -> None:
    a, events = _adapter(server)
    server.push(TOKEN_A, _envelope(CHAT_A, SESSION_A, "ping", "m1"))
    assert await a.connect()
    # No webhook server in pull mode.
    assert a._runner is None and a._site is None
    task = a._poll_task
    assert task is not None and not task.done()
    await _until(lambda: len(events) == 1)
    await a.disconnect()
    assert task.done() and a._poll_task is None
    assert a._running is False


@pytest.mark.parametrize("where", ["env", "config"])
async def test_transport_longpoll_receives_through_the_stream(
    server: FakeServer, monkeypatch, caplog, where: str
) -> None:
    caplog.set_level(logging.WARNING, logger="chatlytics_hermes.adapter")
    if where == "env":
        monkeypatch.setenv("CHATLYTICS_TRANSPORT", "LONGPOLL")
    server.push(TOKEN_A, _envelope(CHAT_A, SESSION_A, "old setting", "m1"))
    a, events = _adapter(server, transport="longpoll" if where == "config" else None)
    assert await a.connect()
    try:
        await _until(lambda: len(events) == 1 and server.acks)
        assert a._conns[0].transport == "stream"
        assert len(_retired_warnings(caplog)) == 1
    finally:
        await a.disconnect()


def _not_receiving(caplog, level: int) -> List[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.levelno == level and "NOT receiving" in r.getMessage()
    ]


@pytest.mark.parametrize("status", [404, 426])
@pytest.mark.parametrize("transport", [None, "stream", "longpoll"])
async def test_no_stream_route_stops_logs_once_and_recovers(
    server: FakeServer, monkeypatch, caplog, status: int, transport: Optional[str]
) -> None:
    monkeypatch.setattr(adapter_mod, "_STREAM_FORCED_RETRY_S", 0.05)
    caplog.set_level(logging.DEBUG, logger="chatlytics_hermes.adapter")
    server.stream_enabled = False
    server.disabled_status = status
    a, events = _adapter(server, transport=transport)
    assert await a.connect()
    try:
        await _until(lambda: len(server.upgrade_attempts) >= 4)
        assert a._conns[0].transport == "stopped"
        assert f"HTTP {status}" in a._conns[0].transport_detail
        assert a.inbound_status()[0]["transport"] == "stopped"
        errors = _not_receiving(caplog, logging.ERROR)
        assert len(errors) == 1
        assert f"HTTP {status}" in errors[0] and "enable the bot stream" in errors[0]
        assert _not_receiving(caplog, logging.DEBUG)  # repeats

        # The server turns the stream on: the bot recovers by itself.
        server.push(TOKEN_A, _envelope(CHAT_A, SESSION_A, "back", "m1"))
        server.stream_enabled = True
        await _until(lambda: len(events) == 1)
        assert a._conns[0].transport == "stream"

        # A later outage is a new episode: one more ERROR.
        server.stream_enabled = False
        server.close_next[TOKEN_A] = [(1012, {"reason": "deploy", "after_ms": 0})]
        seen = len(server.upgrade_attempts)
        await _until(lambda: len(server.upgrade_attempts) >= seen + 3)
        assert len(_not_receiving(caplog, logging.ERROR)) == 2
    finally:
        await a.disconnect()


async def test_an_old_stream_reprobe_setting_is_harmless(server: FakeServer, monkeypatch) -> None:
    monkeypatch.setenv("CHATLYTICS_STREAM_REPROBE_S", "not-a-number")
    server.push(TOKEN_A, _envelope(CHAT_A, SESSION_A, "hi", "m1"))
    a = ChatlyticsAdapter(
        FakePlatformConfig(
            extra={"base_url": server.base_url, "bot_token": TOKEN_A,
                   "inbound_mode": "longpoll", "stream_reprobe_s": 600}
        )
    )
    events: List[Any] = []

    async def _record(event: Any) -> None:
        events.append(event)

    a.handle_message = _record  # type: ignore[assignment]
    assert await a.connect()
    try:
        await _until(lambda: len(events) == 1)
    finally:
        await a.disconnect()


async def test_503_is_retried_and_warns_once(server: FakeServer, caplog) -> None:
    caplog.set_level(logging.DEBUG, logger="chatlytics_hermes.adapter")
    server.refuse[TOKEN_A] = [(503, {"Retry-After": "0"})] * 3
    server.push(TOKEN_A, _envelope(CHAT_A, SESSION_A, "after 503", "m1"))
    a, events = _adapter(server)
    assert await a.connect()
    try:
        await _until(lambda: len(events) == 1, timeout=12)
        assert len(server.upgrade_attempts) == 4
        warnings = [
            r for r in caplog.records
            if r.levelno >= logging.WARNING and "stream attempt failed" in r.getMessage()
        ]
        assert len(warnings) == 1  # repeats stay at DEBUG
    finally:
        await a.disconnect()


async def test_loop_survives_an_unexpected_exception(server: FakeServer, monkeypatch, caplog) -> None:
    real = adapter_mod.run_stream_once
    calls: List[int] = []

    async def _boom_once(**kwargs: Any) -> Any:
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("totally unexpected")
        return await real(**kwargs)

    monkeypatch.setattr(adapter_mod, "run_stream_once", _boom_once)
    server.push(TOKEN_A, _envelope(CHAT_A, SESSION_A, "still alive", "m1"))
    a, events = _adapter(server)
    assert await a.connect()
    try:
        await _until(lambda: len(events) == 1)
        assert any(
            r.levelno == logging.ERROR and r.exc_info and "raised unexpectedly" in r.getMessage()
            for r in caplog.records
        )
        assert not a._poll_task.done()
    finally:
        await a.disconnect()


async def test_unknown_and_control_envelopes_are_acked(server: FakeServer) -> None:
    a, events = _adapter(server)
    server.push(TOKEN_A, {**_envelope(CHAT_A, SESSION_A, "phantom", "m1"), "kind": "telemetry_v9"})
    server.push(TOKEN_A, {**_envelope(CHAT_A, SESSION_A, "", "m2"), "kind": "control", "action": "nope"})
    server.push(TOKEN_A, _envelope(CHAT_A, SESSION_A, "real", "m3"))
    assert await a.connect()
    try:
        await _until(lambda: (TOKEN_A, "cur-3") in server.acks)
        assert [c for _, c in server.acks] == ["cur-1", "cur-2", "cur-3"]
        assert [e.text for e in events] == ["real"]
    finally:
        await a.disconnect()


# --------------------------------------------------------------------------
# Close codes
# --------------------------------------------------------------------------


async def test_1013_backs_off_and_reconnects(server: FakeServer) -> None:
    server.close_next[TOKEN_A] = [(1013, None)]
    a, _ = _adapter(server)
    assert await a.connect()
    try:
        await _until(lambda: len(server.conns_for(TOKEN_A)) == 2 and server.conns_for(TOKEN_A)[1]["ready"])
    finally:
        await a.disconnect()


async def test_1012_token_rotated_reconnects_immediately(server: FakeServer) -> None:
    server.close_next[TOKEN_A] = [(1012, {"reason": "token_rotated", "after_ms": 0})]
    a, _ = _adapter(server)
    assert await a.connect()
    try:
        await _until(lambda: len(server.conns_for(TOKEN_A)) == 2, timeout=3)
    finally:
        await a.disconnect()


async def test_4409_superseded_backs_off_long_then_reclaims(server: FakeServer, monkeypatch) -> None:
    monkeypatch.setattr(stream_mod, "SUPERSEDED_BACKOFF_S", 0.5)
    server.close_next[TOKEN_A] = [(4409, {"reason": "superseded", "after_ms": 0})]
    a, _ = _adapter(server)
    assert await a.connect()
    try:
        await _until(lambda: len(server.conns_for(TOKEN_A)) == 2, timeout=5)
        c1, c2 = server.conns_for(TOKEN_A)
        assert c2["at"] - c1["at"] >= 0.5  # not the after_ms:0 hot reconnect
    finally:
        await a.disconnect()


async def test_4401_stops_the_bot(server: FakeServer, monkeypatch) -> None:
    monkeypatch.setattr(adapter_mod, "_STREAM_AUTH_RETRY_S", 30.0)
    server.close_next[TOKEN_A] = [(4401, {"reason": "token_rotated", "after_ms": 0})]
    a, _ = _adapter(server)
    assert await a.connect()
    try:
        await _until(lambda: a._conns[0].transport == "stopped")
        await asyncio.sleep(0.5)
        assert len(server.upgrade_attempts) == 1  # no reconnect loop
        assert "token rejected" in a._conns[0].transport_detail
    finally:
        await a.disconnect()


async def test_http_401_handshake_stops_the_bot(server: FakeServer, monkeypatch, caplog) -> None:
    monkeypatch.setattr(adapter_mod, "_STREAM_AUTH_RETRY_S", 30.0)
    server.refuse[TOKEN_A] = [(401, {})]
    a, _ = _adapter(server)
    assert await a.connect()
    try:
        await _until(lambda: a._conns[0].transport == "stopped")
        await asyncio.sleep(0.3)
        assert len(server.upgrade_attempts) == 1
        errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
        assert len(errors) == 1 and "CHATLYTICS_BOT_TOKEN" in errors[0]
    finally:
        await a.disconnect()


# --------------------------------------------------------------------------
# Multiplex: two bots → two sockets → replies on the matching bearer
# --------------------------------------------------------------------------


async def test_multiplex_two_sockets_and_reply_bearer(server: FakeServer) -> None:
    a, events = _adapter(server, extra_tokens=[TOKEN_B])

    async def _reply(event: Any) -> None:
        events.append(event)
        await a.send(event.source.chat_id, f"re: {event.text}")

    a.handle_message = _reply  # type: ignore[assignment]
    server.push(TOKEN_A, _envelope(CHAT_A, SESSION_A, "to A", "ma"))
    server.push(TOKEN_B, _envelope(CHAT_B, SESSION_B, "to B", "mb"))
    assert await a.connect()
    try:
        # The ack follows the reply, so wait for both acks too: seeing two replies is not enough.
        await _until(lambda: len(server.sends) == 2 and len(server.acks) == 2)
        assert len(server.conns_for(TOKEN_A)) == 1 and len(server.conns_for(TOKEN_B)) == 1
        by_chat = {body["chatId"]: tok for tok, body in server.sends}
        assert by_chat == {CHAT_A: TOKEN_A, CHAT_B: TOKEN_B}
        assert (TOKEN_A, "cur-1") in server.acks and (TOKEN_B, "cur-1") in server.acks
        st = {s["fp"]: s["transport"] for s in a.inbound_status()}
        assert list(st.values()) == ["stream", "stream"]
    finally:
        await a.disconnect()


async def test_multiplex_one_bot_rejected_other_keeps_streaming(server: FakeServer, monkeypatch) -> None:
    monkeypatch.setattr(adapter_mod, "_STREAM_AUTH_RETRY_S", 30.0)
    server.refuse[TOKEN_B] = [(401, {})]
    a, events = _adapter(server, extra_tokens=[TOKEN_B])
    server.push(TOKEN_A, _envelope(CHAT_A, SESSION_A, "A ok", "ma"))
    assert await a.connect()
    try:
        await _until(lambda: len(events) == 1 and a._conns[1].transport == "stopped")
        assert a._conns[0].transport == "stream"
    finally:
        await a.disconnect()


@pytest.mark.parametrize("status", [404, 503])
async def test_multiplex_one_bot_failing_does_not_hold_up_the_other(
    server: FakeServer, monkeypatch, status: int
) -> None:
    monkeypatch.setattr(adapter_mod, "_STREAM_FORCED_RETRY_S", 30.0)
    server.refuse[TOKEN_B] = [(status, {"Retry-After": "30"})] * 3
    a, events = _adapter(server, extra_tokens=[TOKEN_B])
    assert await a.connect()
    try:
        await _until(lambda: any(t == TOKEN_B for t, _ in server.upgrade_attempts))
        server.push(TOKEN_A, _envelope(CHAT_A, SESSION_A, "A ok", "ma"))
        await _until(lambda: len(events) == 1)
        assert a._conns[0].transport == "stream"
        assert a._conns[1].transport != "stream"
    finally:
        await a.disconnect()


async def test_health_tool_reports_transport(server: FakeServer) -> None:
    from chatlytics_hermes.tools import chatlytics_health

    a, _ = _adapter(server)
    assert await a.connect()
    try:
        await _until(lambda: a._conns[0].transport == "stream")
        res = await chatlytics_health(a.client, adapter=a)
        assert res["success"] is True
        assert res["inbound"][0]["transport"] == "stream"
    finally:
        await a.disconnect()


def test_doctor_stream_probe_is_non_consuming() -> None:
    """The doctor probes WITHOUT the subprotocol or a takeover: 426 = on, 404 = off (fail)."""
    import httpx

    from chatlytics_hermes.doctor import check_stream

    seen: List[httpx.Request] = []

    def _mk(status: int):
        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(status)
        return httpx.Client(base_url="http://x", transport=httpx.MockTransport(handler))

    ok, msg = check_stream(_mk(426))
    assert ok and "enabled" in msg
    ok, msg = check_stream(_mk(404))
    assert not ok and "cannot receive" in msg
    ok, _ = check_stream(_mk(503))
    assert not ok
    assert all("sec-websocket-protocol" not in r.headers for r in seen)
