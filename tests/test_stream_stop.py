"""A message is acknowledged once hermes-agent has it, so a stop loses nothing."""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from chatlytics_hermes import pictures, unacked
from tests.test_stream import CHAT_A, SESSION_A, TOKEN_A, TOKEN_B, FakeServer, _adapter, _envelope, _until, server  # noqa: F401

OTHER = "120363000000000999@g.us"


def _text(text: str, mid: str, chat: str = CHAT_A) -> Dict[str, Any]:
    return _envelope(chat, SESSION_A, text, mid)


def _acks(server: FakeServer) -> List[str]:  # noqa: F811
    return [c for _, c in server.acks]


def _left(server: FakeServer, token: str = TOKEN_A) -> List[str]:  # noqa: F811
    return [f["envelope"]["message_id"] for f in server.pending.get(token, [])]


async def _after_a_restart(server: FakeServer, wait: float = 0.3, **over: Any) -> List[str]:  # noqa: F811
    """What a new process gets."""
    b, events = _adapter(server, **over)
    await b.connect()
    await asyncio.sleep(wait)
    await b.disconnect()
    return [e.text for e in events]


async def _stop(a: Any) -> None:
    """The host's order."""
    await a.stop_inbound()
    a.set_message_handler(None)
    await a.disconnect()


async def _stop_old_host(a: Any) -> None:
    a.set_message_handler(None)
    await a.disconnect()


@pytest.mark.parametrize("stop", [_stop, _stop_old_host])
async def test_a_text_that_waits_for_a_second_one_survives_a_stop(server: FakeServer, stop: Any) -> None:  # noqa: F811
    a, events = _adapter(server, text_coalesce_ms=3000)
    await a.connect()
    server.push(TOKEN_A, _text("hello", "m1"))
    await _until(lambda: a._held_media)
    await stop(a)
    assert events == [] and _acks(server) == [] and _left(server) == ["m1"]
    assert await _after_a_restart(server) == ["hello"]


@pytest.mark.parametrize("stop", [_stop, _stop_old_host])
async def test_a_message_whose_file_still_loads_survives_a_stop(
    server: FakeServer, stop: Any, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    started = asyncio.Event()

    async def slow(*_a: Any) -> Any:
        started.set()
        await asyncio.sleep(0.3)
        return "/tmp/x.jpg", "image/jpeg"

    monkeypatch.setattr(pictures, "_to_file", slow)
    a, events = _adapter(server)
    a.media_coalesce_s = 0.0
    await a.connect()
    server.push(TOKEN_A, {**_text("look", "m1"), "has_media": True, "media_type": "image"})
    server.push(TOKEN_A, _text("behind it", "m2", OTHER))
    await started.wait()
    await stop(a)
    assert events == [] and _acks(server) == [] and _left(server) == ["m1", "m2"]


async def test_every_bot_stops(server: FakeServer) -> None:  # noqa: F811
    a, events = _adapter(server, extra_tokens=[TOKEN_B], text_coalesce_ms=3000)
    await a.connect()
    await _until(lambda: server.conns_for(TOKEN_A) and server.conns_for(TOKEN_B))
    server.push(TOKEN_A, _text("one", "m1"))
    server.push(TOKEN_B, _text("two", "m2"))
    await _until(lambda: len(a._held_media) == 2)
    await a.stop_inbound()
    assert all(c["ws"].closed for c in server.ws_conns)
    server.push(TOKEN_B, _text("late", "m3"))
    await asyncio.sleep(0.1)
    await a.disconnect()
    assert events == [] and _left(server) == ["m1"] and _left(server, TOKEN_B) == ["m2", "m3"]


async def test_the_ack_waits_for_the_host_and_keeps_its_order(server: FakeServer) -> None:  # noqa: F811
    a, events = _adapter(server, text_coalesce_ms=400)
    await a.connect()
    server.push(TOKEN_A, _text("first", "m1"))
    server.push(TOKEN_A, _text("second", "m2"))
    await asyncio.sleep(0.25)
    assert _acks(server) == [] and events == []
    await _until(lambda: _acks(server) == ["cur-1", "cur-2"])
    assert [e.text for e in events] == ["first\nsecond"]
    server.push(TOKEN_A, _text("third", "m3"))
    await _until(lambda: _acks(server)[2:] == ["cur-3"])
    await a.disconnect()


@pytest.mark.parametrize("command", [
    _text("/restart", "c", OTHER),
    {**_text("", "c", OTHER), "kind": "control", "action": "retry_last"},
], ids=["text", "control"])
async def test_a_command_is_never_left_unacknowledged_behind_a_held_text(
    server: FakeServer, command: Dict[str, Any]  # noqa: F811
) -> None:
    """Else a ``/restart`` comes again after the restart, and restarts for ever."""
    a, events = _adapter(server, text_coalesce_ms=5000)
    ran: List[str] = []

    async def control(_env: Dict[str, Any]) -> None:
        ran.append("control")

    a._handle_control_envelope = control  # type: ignore[assignment]
    await a.connect()
    server.push(TOKEN_A, _text("hello", "m1"))
    await _until(lambda: a._held_media)
    server.push(TOKEN_A, command)
    await _until(lambda: _acks(server) == ["cur-1", "cur-2"], timeout=2.0)
    assert ([e.text for e in events] + ran) in (["hello", "/restart"], ["hello", "control"])
    await _stop(a)
    assert _left(server) == []


async def test_a_plain_disconnect_still_hands_over_what_is_held(server: FakeServer) -> None:  # noqa: F811
    """hermes-agent reconnects a bot in the running gateway: it still takes messages then."""
    a, events = _adapter(server, text_coalesce_ms=3000)
    await a.connect()
    server.push(TOKEN_A, _text("hello", "m1"))
    await _until(lambda: a._held_media)
    await a.disconnect()
    assert [e.text for e in events] == ["hello"] and _acks(server) == ["cur-1"]


async def test_a_dropped_connection_does_not_run_a_held_text_twice(server: FakeServer) -> None:  # noqa: F811
    a, events = _adapter(server, text_coalesce_ms=600)
    await a.connect()
    server.push(TOKEN_A, _text("hello", "m1"))
    await _until(lambda: a._held_media)
    await server.conns_for(TOKEN_A)[0]["ws"].close(code=1012)
    await _until(lambda: len(server.conns_for(TOKEN_A)) > 1, timeout=10.0)
    await _until(lambda: _left(server) == [], timeout=5.0)
    await _until(lambda: events)
    await asyncio.sleep(0.8)
    assert [e.text for e in events] == ["hello"]
    await a.disconnect()


# --- a message that hermes-agent has, behind one that it hasn't ----------------------------------


def _control(action: str, mid: str = "c") -> Dict[str, Any]:
    return {**_text("", mid, OTHER), "kind": "control", "action": action}


async def _one_held_one_handed_over(server: FakeServer) -> Any:  # noqa: F811
    a, events = _adapter(server, text_coalesce_ms=0)
    a.media_coalesce_s = 5.0
    file = {**_text("look", "m1"), "has_media": True, "media_type": "image"}
    await a.connect()
    server.push(TOKEN_A, file)
    await _until(lambda: a._held_media)
    server.push(TOKEN_A, _text("other chat", "m2", OTHER))
    await _until(lambda: events)
    await asyncio.sleep(0.05)
    assert [e.text for e in events] == ["other chat"] and _acks(server) == []
    return a, events


@pytest.fixture(autouse=True)
def _files(monkeypatch: pytest.MonkeyPatch) -> None:
    async def at_once(*_a: Any) -> Any:
        return "/tmp/x.jpg", "image/jpeg"

    monkeypatch.setattr(pictures, "_to_file", at_once)


@pytest.mark.parametrize("stop", [_stop, _stop_old_host])
async def test_a_message_behind_a_held_one_is_not_answered_twice(server: FakeServer, stop: Any) -> None:  # noqa: F811
    a, _ = await _one_held_one_handed_over(server)
    await stop(a)
    assert _left(server) == ["m1", "m2"]
    assert await _after_a_restart(server) == ["look"]
    assert _left(server) == []


async def test_nor_after_a_crash(server: FakeServer, tmp_path: Path) -> None:  # noqa: F811
    """A crash calls nothing, so the file has to be there before it."""
    a, _ = await _one_held_one_handed_over(server)
    [path] = tmp_path.glob("chatlytics-unacked-*")
    after_crash = path.read_text("utf-8")
    copy = tmp_path / "copy.json"
    copy.write_text(after_crash, "utf-8")
    assert "id-m2" in unacked.Unacked(copy) and "id-m1" not in unacked.Unacked(copy)
    assert "m2" not in after_crash and "@" not in after_crash
    await a.disconnect()  # hands m1 over and acknowledges both
    assert _acks(server) == ["cur-1", "cur-2"]
    assert list(tmp_path.glob("chatlytics-unacked-*")) == []


async def test_a_command_that_ran_early_does_not_run_again(
    server: FakeServer, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    async def slow(*_a: Any) -> Any:
        await asyncio.sleep(0.3)
        return "/tmp/x.jpg", "image/jpeg"

    monkeypatch.setattr(pictures, "_to_file", slow)
    ran: List[str] = []

    async def control(_self: Any, env: Dict[str, Any]) -> None:
        ran.append(env["action"])

    a, _ = _adapter(server)
    monkeypatch.setattr(type(a), "_handle_control_envelope", control)
    await a.connect()
    server.push(TOKEN_A, {**_text("look", "m1"), "has_media": True, "media_type": "image"})
    server.push(TOKEN_A, _control("new_conversation"))
    await _until(lambda: ran)
    await _stop(a)
    assert _left(server) == ["m1", "c"]
    assert await _after_a_restart(server, 1.0) == ["look"]
    assert ran == ["new_conversation"]


async def test_nothing_is_written_when_nothing_waits(
    server: FakeServer, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    monkeypatch.setattr(unacked, "small_files", SimpleNamespace(
        write_json=lambda *_a: pytest.fail("wrote a file"), sweep=lambda _p: None))
    a, events = _adapter(server, text_coalesce_ms=50)
    await a.connect()
    for n in range(3):
        server.push(TOKEN_A, _text(f"t{n}", f"m{n}"))
        await _until(lambda: len(_acks(server)) == n + 1)
    await a.disconnect()
    assert len(events) == 3


@pytest.mark.parametrize("content", ["", "[]", "{\"a\": null}", "[" * 100_000])
def test_a_broken_file_starts_empty(tmp_path: Path, content: str) -> None:
    path = tmp_path / "x.json"
    path.write_text(content, "utf-8")
    table = unacked.Unacked(path)
    assert "a" not in table
    table.add("a")
    table.save()
    assert "a" in unacked.Unacked(path)


async def test_a_failed_save_is_tried_again_later(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(unacked, "RETRY_S", 0.05)
    real, fails = unacked.small_files.write_json, [OSError("full"), OSError("full")]

    def write(path: Path, data: Any) -> None:
        if fails:
            raise fails.pop()
        real(path, data)

    monkeypatch.setattr(unacked.small_files, "write_json", write)
    path = tmp_path / "x.json"
    table = unacked.Unacked(path)
    table.add("a")
    table.save()
    assert not path.exists()
    await _until(path.exists)  # nothing else changes in the meantime
    assert "a" in unacked.Unacked(path)


async def test_a_failed_save_survives_a_reconnect(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(unacked, "RETRY_S", 0.05)
    path = tmp_path / "x.json"
    real = unacked.small_files.write_json
    old = unacked.Unacked(path)
    old.add("a")
    old.save()
    old.add("b")
    old.acked("a")

    def full(*_a: Any) -> None:
        raise OSError("full")

    monkeypatch.setattr(unacked.small_files, "write_json", full)
    old.save()
    new = unacked.Unacked(path)
    assert "b" in new and "a" not in new
    monkeypatch.setattr(unacked.small_files, "write_json", real)
    await _until(lambda: "b" in _on_disk(path))  # the new one goes on trying
    assert "a" not in _on_disk(path)


def _on_disk(path: Path) -> unacked.Unacked:
    """What another process would read."""
    copy = path.with_name("copy.json")
    copy.write_bytes(path.read_bytes())
    unacked._latest.pop(str(copy), None)
    return unacked.Unacked(copy)


async def test_an_older_table_does_not_write_over_the_newest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "x.json"
    old = unacked.Unacked(path)
    old.add("a")
    new = unacked.Unacked(path)
    new.add("b")
    new.save()
    old.save()
    assert "b" in unacked.Unacked(path)


def test_a_write_that_was_killed_leaves_nothing_for_ever(tmp_path: Path) -> None:
    path = tmp_path / "x.json"
    old, fresh, other = tmp_path / "x.json.abc.tmp", tmp_path / "x.json.def.tmp", tmp_path / "y.json.abc.tmp"
    for file in (old, fresh, other):
        file.write_text("{")
    for file in (old, other):
        os.utime(file, (time.time() - 120,) * 2)
    unacked.Unacked(path)
    assert not old.exists() and fresh.exists() and other.exists()


def test_an_old_entry_ends(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "x.json"
    table = unacked.Unacked(path)
    table.add("a")
    table.save()
    stored = json.loads(path.read_text("utf-8"))
    path.write_text(json.dumps({k: time.time() - 25 * 3600 for k in stored}), "utf-8")
    assert "a" not in unacked.Unacked(path)


# --- a held message and a new connection in the same process -------------------------------------


@pytest.mark.parametrize("closed_first", [False, True])
async def test_a_held_message_that_comes_again_is_not_acknowledged_unrun(
    server: FakeServer, closed_first: bool  # noqa: F811
) -> None:
    """hermes-agent 0.23.1 leaves the stream open for up to 45 s after it stopped taking messages."""
    a, events = _adapter(server, text_coalesce_ms=5000)
    await a.connect()
    server.push(TOKEN_A, _text("hello", "m1"))
    await _until(lambda: a._held_media)
    if closed_first:
        a.set_message_handler(None)
    await server.conns_for(TOKEN_A)[0]["ws"].close(code=1012)
    await _until(lambda: len(server.conns_for(TOKEN_A)) > 1, timeout=10.0)
    await asyncio.sleep(0.2)
    assert events == [] and _acks(server) == []
    await _stop_old_host(a)
    assert _acks(server) == [] and _left(server) == ["m1"]
    assert await _after_a_restart(server) == ["hello"]


# --- a control that is cut off (chatlytics-hermes#122) -------------------------------------------


@pytest.mark.parametrize("action, runs", [("stop", 2), ("question_resolved", 2), ("new_conversation", 1), ("retry_last", 1)])
async def test_a_control_that_was_cut_off_runs_again_if_that_is_harmless(
    server: FakeServer, monkeypatch: pytest.MonkeyPatch, action: str, runs: int  # noqa: F811
) -> None:
    from chatlytics_hermes import stream

    monkeypatch.setattr(stream, "DRAIN_TIMEOUT_S", 0.1)
    started: List[str] = []

    async def control(env: Dict[str, Any]) -> None:
        started.append(env["action"])
        if len(started) == 1:
            await asyncio.sleep(30)

    a, _ = _adapter(server)
    a._handle_control_envelope = control  # type: ignore[assignment]
    await a.connect()
    server.push(TOKEN_A, _control(action))
    await _until(lambda: started)
    await server.conns_for(TOKEN_A)[0]["ws"].close(code=1012)
    await _until(lambda: _left(server) == [], timeout=10.0)
    await a.disconnect()
    assert started == [action] * runs
