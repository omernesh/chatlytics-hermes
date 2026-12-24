"""A command doesn't wait for a file that is loading, and nothing gets lost or runs in the wrong order (lane.py)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, Dict, List

import pytest

from chatlytics_hermes import lane, pictures, stream
from tests.test_stream import CHAT_A, SESSION_A, TOKEN_A, FakeServer, _adapter, _envelope, _until, server  # noqa: F401

OTHER = "120363000000000999@g.us"
SOMEONE_ELSE = "12025550199@c.us"
ACKS = ["cur-1", "cur-2"]


class Download:
    """Every file loads until ``go`` is set."""

    def __init__(self) -> None:
        self.go = asyncio.Event()
        self.started = 0
        self.stopped = 0

    async def __call__(self, _client: Any, _mid: str, _kind: str) -> Any:
        self.started += 1
        try:
            await self.go.wait()
        except asyncio.CancelledError:
            self.stopped += 1
            raise
        return "/tmp/x.jpg", "image/jpeg"


@pytest.fixture
def download(monkeypatch: pytest.MonkeyPatch) -> Download:
    d = Download()
    monkeypatch.setattr(pictures, "_to_file", d)
    monkeypatch.setattr(pictures, "BUDGET_S", 30.0)
    monkeypatch.setattr(pictures, "HOLD_S", 60.0)
    return d


def _file(chat: str = CHAT_A, mid: str = "file") -> Dict[str, Any]:
    return {**_envelope(chat, SESSION_A, "look", mid), "has_media": True, "media_type": "image"}


def _control(chat: str, action: str = "stop", mid: str = "c", **over: Any) -> Dict[str, Any]:
    return {**_envelope(chat, SESSION_A, "", mid), "kind": "control", "action": action, **over}


def _bot(server: FakeServer) -> Any:  # noqa: F811
    """An adapter whose ``log`` has what reached the host, in order."""
    a, _ = _adapter(server)
    a.media_coalesce_s = 0.0  # the wait for a text after the file: test_media_coalesce.py
    log: List[str] = []

    async def message(event: Any) -> None:
        log.append(event.text)

    def control(name: str) -> Any:
        async def run(env: Dict[str, Any]) -> None:
            log.append(f"{name} {env['entity_jid']}")
        return run

    a.handle_message = message
    a._control_stop, a._control_new_conversation = control("stop"), control("new")
    a._control_retry_last = control("retry")
    return a, log


def _acks(server: FakeServer) -> List[str]:  # noqa: F811
    return [c for _, c in server.acks]


async def test_a_command_in_another_chat_runs_during_the_download(server: FakeServer, download: Download) -> None:  # noqa: F811
    a, log = _bot(server)
    server.push(TOKEN_A, _file())
    server.push(TOKEN_A, _control(OTHER))
    server.push(TOKEN_A, _envelope(OTHER, SESSION_A, "/status", "s"))
    assert await a.connect()
    try:
        await _until(lambda: len(log) == 2)
        assert log == [f"stop {OTHER}", "/status"]
        assert server.acks == []  # an ack now would lose the file's message if the connection dropped
        download.go.set()
        await _until(lambda: len(server.acks) == 3)
        assert _acks(server) == [*ACKS, "cur-3"]
        assert log == [f"stop {OTHER}", "/status", "look"] and download.stopped == 0
    finally:
        await a.disconnect()


async def test_a_command_that_comes_later_runs_too(server: FakeServer, download: Download) -> None:  # noqa: F811
    a, log = _bot(server)
    server.push(TOKEN_A, _file())
    assert await a.connect()
    try:
        await _until(lambda: download.started)
        server.push(TOKEN_A, _control(OTHER))
        await _until(lambda: log == [f"stop {OTHER}"])
    finally:
        download.go.set()
        await a.disconnect()


@pytest.mark.parametrize(
    "command, name",
    [
        (_control(CHAT_A), f"stop {CHAT_A}"),
        (_control(CHAT_A, "new_conversation"), f"new {CHAT_A}"),
        (_envelope(CHAT_A, SESSION_A, "/stop", "s"), "/stop"),
    ],
)
async def test_stop_in_the_same_chat_ends_the_download_and_comes_after_its_message(
    server: FakeServer, download: Download, command: Dict[str, Any], name: str  # noqa: F811
) -> None:
    a, log = _bot(server)
    server.push(TOKEN_A, _file())
    server.push(TOKEN_A, command)
    assert await a.connect()
    try:
        await _until(lambda: len(server.acks) == 2)
        assert log == ["look\n(this picture could not be loaded: a command came first)", name]
        assert _acks(server) == ACKS and download.stopped == download.started
    finally:
        await a.disconnect()


@pytest.mark.parametrize(
    "waits",
    [
        _control(CHAT_A, sender_jid=SOMEONE_ELSE),  # someone else's /stop doesn't cost the sender their picture
        _control(CHAT_A, "question_resolved"),
        _control(OTHER, "retry_last"),
        _envelope(CHAT_A, SESSION_A, "/status", "s"),
        _envelope(OTHER, SESSION_A, "/restart", "s"),  # run twice, it would restart the gateway over and over
        _envelope(OTHER, SESSION_A, "/stopwatch", "s"),
        _envelope(OTHER, SESSION_A, "hello", "s"),
        {**_envelope(OTHER, SESSION_A, "/stop", "s"), "trigger_source": "from_me"},
    ],
)
async def test_anything_else_waits_as_before(
    server: FakeServer, download: Download, waits: Dict[str, Any]  # noqa: F811
) -> None:
    a, log = _bot(server)
    server.push(TOKEN_A, _file())
    server.push(TOKEN_A, waits)
    assert await a.connect()
    try:
        await _until(lambda: download.started)
        await asyncio.sleep(0.2)
        assert log == [] and download.stopped == 0
        download.go.set()
        await _until(lambda: len(server.acks) == 2)
        assert log[0] == "look"
    finally:
        await a.disconnect()


async def test_a_command_does_not_overtake_a_message_of_its_own_chat(server: FakeServer, download: Download) -> None:  # noqa: F811
    a, log = _bot(server)
    server.push(TOKEN_A, _file())
    server.push(TOKEN_A, _envelope(OTHER, SESSION_A, "do it", "m"))
    server.push(TOKEN_A, _control(OTHER))
    assert await a.connect()
    try:
        await _until(lambda: download.started)
        await asyncio.sleep(0.2)
        assert log == []
        download.go.set()
        await _until(lambda: len(server.acks) == 3)
        assert log == ["look", "do it", f"stop {OTHER}"]
    finally:
        await a.disconnect()


async def test_after_a_lost_connection_nothing_runs_twice(server: FakeServer, download: Download) -> None:  # noqa: F811
    a, log = _bot(server)
    server.push(TOKEN_A, _file())
    server.push(TOKEN_A, _control(OTHER))
    assert await a.connect()
    try:
        await _until(lambda: log)
        await server.conns_for(TOKEN_A)[0]["ws"].close(code=1012)
        await asyncio.sleep(0.1)
        download.go.set()
        await _until(lambda: len(server.conns_for(TOKEN_A)) >= 2 and "cur-2" in _acks(server))
        assert sorted(log) == sorted(["look", f"stop {OTHER}"])
    finally:
        await a.disconnect()


async def test_a_command_that_fails_does_not_stop_the_bot(server: FakeServer, download: Download) -> None:  # noqa: F811
    a, log = _bot(server)

    async def broken(_env: Dict[str, Any]) -> None:
        log.append("broken")
        raise RuntimeError("x")

    a._control_stop = broken
    server.push(TOKEN_A, _file())
    server.push(TOKEN_A, _control(OTHER))
    assert await a.connect()
    try:
        await _until(lambda: log == ["broken"])
        download.go.set()
        await _until(lambda: len(server.acks) == 2)
        assert log == ["broken", "look"] and len(server.conns_for(TOKEN_A)) == 1
    finally:
        await a.disconnect()


async def test_disconnect_leaves_no_task_behind(
    server: FakeServer, download: Download, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    monkeypatch.setattr(stream, "DRAIN_TIMEOUT_S", 0.3)
    a, log = _bot(server)
    ended: List[bool] = []

    async def hangs(_env: Dict[str, Any]) -> None:
        log.append("hangs")
        try:
            await asyncio.Event().wait()
        finally:
            ended.append(True)

    a._control_stop = hangs
    server.push(TOKEN_A, _file())
    server.push(TOKEN_A, _control(OTHER))
    assert await a.connect()
    await _until(lambda: log)
    began = asyncio.get_running_loop().time()
    await a.disconnect()
    assert asyncio.get_running_loop().time() - began < 2
    assert ended and download.stopped == 1
    assert server.acks == []


@pytest.mark.parametrize(
    "a, b, maybe",
    [
        ("12025550100@c.us", "12025550100@s.whatsapp.net", True),
        ("12025550100@c.us", "12025550199@c.us", False),
        ("12025550100@c.us", "99900011122233@lid", True),  # may be one person's DM
        ("12025550100@c.us", OTHER, False),
        (OTHER, OTHER, True),
        (OTHER, CHAT_A, False),
        (None, OTHER, True),
    ],
)
def test_two_ids_of_one_dm_count_as_the_same_chat(a: Any, b: Any, maybe: bool) -> None:
    assert lane._maybe_same_chat({"entity_jid": a}, {"entity_jid": b}) is maybe


SERVER_LINE = json.loads((Path(__file__).parent / "fixtures" / "from-me-envelopes.json").read_text("utf-8"))[
    "from_me_dm"]["text"].partition("\n")[0]


@pytest.mark.parametrize("text", ["/reset", "/status", "/help", "/stop"])
async def test_a_text_as_the_server_sends_it_is_no_command(server: FakeServer, download: Download, text: str) -> None:  # noqa: F811
    """The server puts a line of its own before each text. A real /stop comes as a control."""
    assert SERVER_LINE.startswith("[SECURITY:")
    env = _envelope(OTHER, SESSION_A, f"{SERVER_LINE}\n{text}", "typed")
    assert not lane.is_command(env)
    a, log = _bot(server)
    server.push(TOKEN_A, _file())
    server.push(TOKEN_A, env)
    await a.connect()
    await _until(lambda: download.started)
    await asyncio.sleep(0.2)
    assert log == []
    download.go.set()
    await _until(lambda: len(log) == 2)
    await a.disconnect()
    assert log[1].endswith(text)
