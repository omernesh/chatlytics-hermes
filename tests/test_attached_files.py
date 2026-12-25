"""A file in the agent's reply arrives.

hermes-agent takes the file out of the reply and calls the adapter by its own argument names. These tests let the
installed hermes-agent make the call, so they fail when its names and the plugin's differ.
"""

from __future__ import annotations

import asyncio
import inspect
import os
import re
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

import httpx
import pytest
from gateway.platforms.base import BasePlatformAdapter

from chatlytics_hermes import adapter as adapter_module, burst_cap
from chatlytics_hermes.adapter import ChatlyticsAdapter
from tests.test_questions import CHAT_ID, _make_adapter

_CAP = "[mimicry] Send blocked: Burst cap reached (5/5 in 60s)"
_SENDERS = ["send_image", "send_image_file", "send_animation", "send_voice", "send_video", "send_document"]


class Server:
    base_url = "http://chatlytics.example"

    def __init__(self) -> None:
        self.sent: List[Dict[str, Any]] = []
        self.refusals: List[str] = []
        self.status = 403
        self.cap: Any = None  # a Clock turns the real rule on: 5 sends in any 60 s
        self.arrived: List[Dict[str, Any]] = []
        self.times: List[float] = []
        self.refused = 0
        self.pace = burst_cap.Pace()

    async def aclose(self) -> None:
        pass

    async def get(self, path: str, **_options: Any) -> httpx.Response:
        return httpx.Response(200, json={}, request=httpx.Request("GET", self.base_url + path))  # takes no uploads

    async def post(self, path: str, *, json: Any = None, **_options: Any) -> httpx.Response:
        self.sent.append(json)
        refused = self.refusals.pop(0) if self.refusals else None
        if self.cap is not None:
            if sum(t > self.cap.now - 60 for t in self.times) >= 5:
                refused = _CAP
                self.refused += 1
            else:
                self.times.append(self.cap.now)
        if not refused:
            self.arrived.append(json)
        return httpx.Response(
            self.status if refused else 200,
            json={"error": refused} if refused else {"ok": True, "messageId": "m1"},
            request=httpx.Request("POST", self.base_url + path),
        )


@pytest.fixture
def server() -> Server:
    return Server()


@pytest.fixture
def adapter(server: Server, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ChatlyticsAdapter:
    monkeypatch.setenv("CHATLYTICS_UPLOAD_ALLOWED_ROOTS", str(tmp_path / "files"))
    (tmp_path / "files").mkdir()
    made = _make_adapter()
    made._client = server  # type: ignore[assignment]
    return made


@pytest.fixture
def waits(monkeypatch: pytest.MonkeyPatch) -> List[float]:
    made: List[float] = []

    async def sleep(seconds: float) -> None:
        made.append(seconds)

    monkeypatch.setattr(adapter_module, "asyncio", SimpleNamespace(**{**vars(adapter_module.asyncio), "sleep": sleep}))
    return made


class Clock:
    """Time that only :meth:`run` moves. No real timer: those are coarser on Windows."""

    def __init__(self) -> None:
        self.now = 0.0
        self.sleepers: List[Any] = []

    async def sleep(self, seconds: float) -> None:
        done = asyncio.get_running_loop().create_future()
        self.sleepers.append((self.now + max(seconds, 0.0), done))
        await done

    async def run(self, until: float = float("inf")) -> None:
        """Let everything happen up to ``until``, or until nothing waits any more."""
        while True:
            for _ in range(50):  # what can go on without the time moving
                await asyncio.sleep(0)
            self.sleepers = [entry for entry in self.sleepers if not entry[1].done()]
            following = min(self.sleepers, key=lambda entry: entry[0], default=None)
            if following is None or following[0] > until:
                break
            self.sleepers.remove(following)
            self.now = max(self.now, following[0])
            following[1].set_result(None)
        if until != float("inf"):
            self.now = until


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    made = Clock()
    fake = SimpleNamespace(**{**vars(time), "monotonic": lambda: made.now})
    monkeypatch.setattr(adapter_module, "asyncio", SimpleNamespace(**{**vars(asyncio), "sleep": made.sleep}))
    monkeypatch.setattr(adapter_module, "time", fake)
    monkeypatch.setattr(burst_cap, "time", fake)
    return made


async def _attach(adapter: ChatlyticsAdapter, file: Path) -> List[Any]:
    """What hermes-agent does with a ``MEDIA:<file>`` in the reply."""
    results: List[Any] = []
    if not hasattr(BasePlatformAdapter, "_deliver_media_attachments"):  # 0.14 has it in the middle of a long method
        name = {".pdf": "send_document", ".mp4": "send_video", ".ogg": "send_voice", ".png": "send_image_file"}[file.suffix]
        results.append(await getattr(adapter, name)(chat_id=CHAT_ID, metadata=None, **{_host_argument(name): str(file)}))
        return results
    await adapter._deliver_media_attachments(
        SimpleNamespace(source=SimpleNamespace(chat_id=CHAT_ID)), [(str(file), file.suffix == ".ogg")], [],
        force_document_attachments=False, human_delay=0, metadata={}, record_delivery=results.append)
    return results


def _host_argument(method: str) -> str:
    return list(inspect.signature(getattr(BasePlatformAdapter, method)).parameters)[2]


@pytest.mark.parametrize(
    "name, kind", [("report.pdf", "file"), ("clip.mp4", "video"), ("note.ogg", "voice"), ("chart.png", "image")])
async def test_an_attached_file_is_sent(
    adapter: ChatlyticsAdapter, server: Server, tmp_path: Path, name: str, kind: str
) -> None:
    file = tmp_path / "files" / name
    file.write_bytes(b"data")
    [result] = await _attach(adapter, file)
    assert result.success, result.error
    [body] = server.sent
    assert (body["type"], body["file"]["filename"], body["file"]["data"]) == (kind, name, "ZGF0YQ==")


@pytest.mark.parametrize("url", ["https://example.com/a.png", "https://example.com/a.gif"])
async def test_a_picture_link_in_the_reply_is_sent(adapter: ChatlyticsAdapter, server: Server, url: str) -> None:
    await adapter.send_multiple_images(chat_id=CHAT_ID, images=[(url, "a chart")])
    [body] = server.sent
    assert body["file"]["url"] == url and body["caption"] == "a chart"


@pytest.mark.parametrize("method", _SENDERS)
def test_the_host_can_name_its_arguments(method: str) -> None:
    ours = inspect.signature(getattr(ChatlyticsAdapter, method))
    host = inspect.signature(getattr(BasePlatformAdapter, method))
    named = {n: None for n, p in host.parameters.items() if p.kind is not inspect.Parameter.VAR_KEYWORD}
    ours.bind(**named)


@pytest.mark.parametrize("setting", [None, "", "  "])
async def test_without_a_limit_a_file_from_any_folder_is_sent(
    server: Server, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, setting: Any
) -> None:
    monkeypatch.delenv("CHATLYTICS_UPLOAD_ALLOWED_ROOTS", raising=False)
    if setting is not None:
        monkeypatch.setenv("CHATLYTICS_UPLOAD_ALLOWED_ROOTS", setting)
    adapter = _make_adapter()
    adapter._client = server  # type: ignore[assignment]
    file = tmp_path / "report.pdf"
    file.write_bytes(b"data")
    [attached] = await _attach(adapter, file)
    by_tool = await adapter.send_document(CHAT_ID, resource=str(file))
    assert attached.success and by_tool.success and len(server.sent) == 2


async def test_a_limit_without_a_usable_folder_sends_nothing(
    server: Server, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CHATLYTICS_UPLOAD_ALLOWED_ROOTS", os.pathsep)
    adapter = _make_adapter()
    adapter._client = server  # type: ignore[assignment]
    (tmp_path / "report.pdf").write_bytes(b"data")
    result = await adapter.send_document(CHAT_ID, resource=str(tmp_path / "report.pdf"))
    assert not result.success and "names no folder" in (result.error or "") and server.sent == []


async def test_a_file_outside_the_allowed_folders_is_refused(
    adapter: ChatlyticsAdapter, server: Server, tmp_path: Path
) -> None:
    file = tmp_path / "secret.pdf"
    file.write_bytes(b"data")
    [result] = await _attach(adapter, file)
    assert not result.success
    assert [b for b in server.sent if "file" in b] == []


async def _send(adapter: ChatlyticsAdapter, name: str, chat: str = CHAT_ID) -> Any:
    return await adapter.send_document(chat_id=chat, file_path=f"https://example.com/{name}")


def _shown(bodies: List[Dict[str, Any]]) -> List[str]:
    return [b["text"] if "text" in b else b["file"].get("filename") or b["file"]["url"] for b in bodies]


async def test_a_refused_file_waits_without_holding_up_the_chat(
    adapter: ChatlyticsAdapter, server: Server, tmp_path: Path, clock: Clock
) -> None:
    file = tmp_path / "files" / "report.pdf"
    file.write_bytes(b"data")
    server.refusals = [_CAP]
    [result] = await _attach(adapter, file)
    assert result.success and result.raw_response == {"queued": True}
    file.unlink()  # hermes-agent deletes a spoken reply right after it was sent
    assert (await adapter.send(CHAT_ID, "next")).success
    await clock.run(59)
    assert len(server.sent) == 2
    await clock.run()
    first, text, again = server.sent
    assert text["text"] == "next" and again == first and clock.now == 60
    assert adapter._file_queues == {}


async def test_twelve_files_all_arrive_in_order(adapter: ChatlyticsAdapter, server: Server, clock: Clock) -> None:
    server.cap = clock
    names = [f"{n}.pdf" for n in range(12)]
    for name in names:
        assert (await _send(adapter, name)).success
    await clock.run()
    assert _shown(server.arrived) == names
    assert clock.now == 240 and server.refused == 1


async def test_messages_do_not_wait_for_files(adapter: ChatlyticsAdapter, server: Server, clock: Clock) -> None:
    server.cap = clock
    for n in range(30):
        await _send(adapter, f"{n}.pdf")
    for minute in (61, 125, 190, 400):
        await clock.run(minute)
        assert [(await adapter.send(CHAT_ID, f"{minute} {n}")).success for n in range(3)] == [True] * 3
    await clock.run()
    assert len([b for b in server.arrived if "file" in b]) == 30


async def test_a_refused_message_goes_before_the_files(
    adapter: ChatlyticsAdapter, server: Server, clock: Clock
) -> None:
    server.cap = clock
    for n in range(8):
        await _send(adapter, f"{n}.pdf")
    await clock.run(10)
    assert not (await adapter.send(CHAT_ID, "first")).success
    await clock.run(70.2)  # when hermes-agent sends it again
    for n in range(5):
        assert (await adapter.send(CHAT_ID, f"again {n}")).success
    await clock.run()
    assert _shown(server.arrived)[5:] == [f"again {n}" for n in range(5)] + ["5.pdf", "6.pdf", "7.pdf"]


async def test_a_voice_reply_does_not_wait_behind_files(
    adapter: ChatlyticsAdapter, server: Server, clock: Clock
) -> None:
    async def speak(name: str) -> None:
        assert (await adapter.send_voice(chat_id=CHAT_ID, audio_path=f"https://example.com/{name}", is_voice=True)).success

    server.cap = clock
    for n in range(12):
        await _send(adapter, f"{n}.pdf")
    await speak("tts_0.mp3")
    await speak("tts_1.mp3")
    await clock.run(60)
    assert _shown(server.arrived)[5:7] == ["tts_0.mp3", "tts_1.mp3"]
    await clock.run(130)
    await speak("tts_2.mp3")
    assert _shown(server.arrived)[-1] == "tts_2.mp3" and clock.now == 130


async def test_two_chats_share_the_bots_pace(adapter: ChatlyticsAdapter, server: Server, clock: Clock) -> None:
    server.cap = clock
    for n in range(9):
        await _send(adapter, f"{n}.pdf", CHAT_ID if n % 2 else "15550002222@c.us")
    await clock.run()
    assert len(server.arrived) == 9


def _second_bot(adapter: ChatlyticsAdapter, server: Server) -> Server:
    other = Server()
    adapter._conns = [adapter_module._BotConn("sk_bot_a", 0), adapter_module._BotConn("sk_bot_b", 1)]
    adapter._conns[0].client, adapter._conns[1].client = server, other  # type: ignore[assignment]
    return other


async def test_a_file_leaves_with_the_token_of_its_own_bot(
    adapter: ChatlyticsAdapter, server: Server, clock: Clock
) -> None:
    other = _second_bot(adapter, server)
    server.refusals, other.refusals = [_CAP], [_CAP, "broken"]
    for conn in adapter._conns:
        adapter._bind_chat_bot(CHAT_ID, conn)
        await _send(adapter, f"{conn.index}.pdf")
    adapter._bind_chat_bot(CHAT_ID, adapter._conns[0])
    await clock.run()
    assert _shown(server.sent) == ["0.pdf"] * 2
    assert _shown(other.sent) == ["1.pdf"] * 2 + ["\u26a0\ufe0f I couldn't send a file."]


@pytest.mark.parametrize("action", ["stop", "new_conversation"])
async def test_stop_and_new_empty_the_queue_of_that_chat_and_bot(
    adapter: ChatlyticsAdapter, server: Server, clock: Clock, action: str
) -> None:
    other = _second_bot(adapter, server)
    elsewhere = "15550002222@c.us"
    server.refusals, other.refusals = [_CAP] * 2, [_CAP]
    for conn, chat in ((adapter._conns[0], CHAT_ID), (adapter._conns[0], elsewhere), (adapter._conns[1], CHAT_ID)):
        adapter._bind_chat_bot(chat, conn)
        await _send(adapter, f"{conn.index}.pdf", chat)
    env = {"kind": "control", "action": action, "session_id": "s1", "chat_type": "dm", "entity_jid": CHAT_ID,
           "sender_jid": CHAT_ID, "ts": 1}
    await adapter._dispatch_envelope(env, adapter._conns[0])
    await clock.run()
    assert [b["chatId"] for b in server.arrived] == [elsewhere]
    assert [b["chatId"] for b in other.arrived] == [CHAT_ID]


async def test_a_stop_on_another_session_leaves_a_summons_files(
    adapter: ChatlyticsAdapter, server: Server, clock: Clock
) -> None:
    lane = adapter_module._Lane(CHAT_ID, server, "summon-1", False)
    adapter._summon_turns["summon-1"] = SimpleNamespace(session="owner", conn=None)  # type: ignore[assignment]
    file = adapter_module._QueuedFile({}, adapter_module._Shown("file", "a.pdf"), None, None, 100.0)
    for session, left in (("bot", 1), ("owner", 0)):
        assert adapter._file_queues or adapter._queue_file(lane, file)
        adapter._drop_queued_files({"entity_jid": CHAT_ID, "session_id": session, "action": "stop"}, None)
        assert len(adapter._file_queues) == left


async def test_a_file_that_still_fails_is_named_in_the_chat(
    adapter: ChatlyticsAdapter, server: Server, clock: Clock, tmp_path: Path
) -> None:
    file = tmp_path / "files" / "report.pdf"
    file.write_bytes(b"data")
    server.refusals = [_CAP, "broken"]
    await _attach(adapter, file)
    await _send(adapter, "second.pdf")
    await clock.run()
    assert _shown(server.sent) == ["report.pdf", "report.pdf", "\u26a0\ufe0f I couldn't send `report.pdf`.", "second.pdf"]


async def test_a_file_is_given_up_after_a_while(adapter: ChatlyticsAdapter, server: Server, clock: Clock) -> None:
    server.refusals = [_CAP] * 31
    await _send(adapter, "a.pdf")
    await clock.run()
    assert clock.now == 1800 and _shown(server.arrived) == ["\u26a0\ufe0f I couldn't send a file."]


async def test_a_busy_chat_does_not_hold_a_file_for_ever(
    adapter: ChatlyticsAdapter, server: Server, clock: Clock
) -> None:
    server.refusals = [_CAP]
    await _send(adapter, "a.pdf")
    for n in range(1, 200):
        await clock.run(n * 10)
        await adapter.send(CHAT_ID, "chat")
    assert _shown(server.arrived).count("a.pdf") == 1


async def test_an_unclear_delivery_is_not_repeated(
    adapter: ChatlyticsAdapter, server: Server, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    server.refusals = [_CAP]
    await _send(adapter, "a.pdf")
    real = adapter_module.post_send

    async def lost(client: Any, body: Any, **options: Any) -> Any:
        if "file" in body:
            raise adapter_module.DeliveryUnknown("no answer")
        return await real(client, body, **options)

    monkeypatch.setattr(adapter_module, "post_send", lost)
    await clock.run()
    assert _shown(server.arrived) == ["\u26a0\ufe0f I'm not sure that a file arrived."]


async def test_the_queue_is_small_and_ends_with_the_adapter(
    adapter: ChatlyticsAdapter, server: Server, clock: Clock
) -> None:
    server.refusals = [_CAP] * 40
    assert [(await _send(adapter, f"{n}.pdf")).success for n in range(32)] == [True] * 30 + [False] * 2
    await adapter.disconnect()
    assert adapter._file_queues == {}


async def test_the_tool_reports_the_cap_at_once(adapter: ChatlyticsAdapter, server: Server) -> None:
    server.refusals = [_CAP]
    result = await adapter.send_document(CHAT_ID, resource="https://example.com/a.pdf")
    assert not result.success and adapter._file_queues == {}


async def test_only_a_403_is_the_burst_cap(
    adapter: ChatlyticsAdapter, server: Server, waits: List[float]
) -> None:
    server.refusals, server.status = [_CAP], 500
    assert not (await adapter.send_document(chat_id=CHAT_ID, file_path="https://example.com/a.pdf")).success
    assert waits == []


@pytest.mark.parametrize("name, mark, kind", [
    ("song.mp3", False, "file"), ("song.ogg", False, "file"), ("song.mp3", None, "file"),
    ("speech.mp3", True, "voice"), ("tts_20260101.mp3", False, "voice"), ("tts_reply_ab.mp3", None, "voice"),
    ("note.ogg", None, "voice"),
])
async def test_only_speech_becomes_a_voice_message(
    adapter: ChatlyticsAdapter, server: Server, tmp_path: Path, name: str, mark: Any, kind: str
) -> None:
    file = tmp_path / "files" / name
    file.write_bytes(b"data")
    marked = {} if mark is None else {"is_voice": mark}
    assert (await adapter.send_voice(chat_id=CHAT_ID, audio_path=str(file), metadata=None, **marked)).success
    assert [(b["type"], b["file"]["filename"]) for b in server.sent] == [(kind, name)]


async def test_an_automatic_voice_reply_is_a_voice_message(
    adapter: ChatlyticsAdapter, server: Server, tmp_path: Path
) -> None:
    file = tmp_path / "files" / "tts_reply_ab.mp3"
    file.write_bytes(b"data")
    await adapter.play_tts(chat_id=CHAT_ID, audio_path=str(file), caption=None, metadata=None)
    assert server.sent[0]["type"] == "voice"


async def test_the_voice_tool_always_sends_a_voice_message(adapter: ChatlyticsAdapter, server: Server) -> None:
    await adapter.send_voice(CHAT_ID, resource="https://example.com/song.mp3")
    assert server.sent[0]["type"] == "voice"


async def test_no_file_at_all_is_an_error(adapter: ChatlyticsAdapter, server: Server) -> None:
    result = await adapter.send_document(CHAT_ID)
    assert not result.success and server.sent == []


_TOO_BIG = "it's 2.0 MB, and the most I can send is 764 KB."


def _big(tmp_path: Path, name: str) -> Path:
    file = tmp_path / "files" / name
    file.write_bytes(b"x" * (2 * 1024 * 1024))
    return file


@pytest.mark.parametrize("name, shown", [
    ("my_report.pdf", "`my_report.pdf`"), ("clip.mp4", "`clip.mp4`"), ("note.ogg", "a voice message"),
    ("chart.png", "`chart.png`")])
async def test_the_chat_is_told_once_why_a_big_file_did_not_arrive(
    adapter: ChatlyticsAdapter, server: Server, tmp_path: Path, name: str, shown: str
) -> None:
    [result] = await _attach(adapter, _big(tmp_path, name))
    assert not result.success
    assert [b["text"] for b in server.sent] == [f"⚠️ I couldn't send {shown}: {_TOO_BIG}"]


async def test_big_pictures_share_one_notice(adapter: ChatlyticsAdapter, server: Server, tmp_path: Path) -> None:
    (tmp_path / "files" / "small.png").write_bytes(b"data")
    names = [_big(tmp_path, "a.png"), tmp_path / "files" / "small.png", _big(tmp_path, "b.png")]
    await adapter.send_multiple_images(chat_id=CHAT_ID, images=[(f"file://{n}", "") for n in names])
    picture, notice = server.sent
    assert picture["file"]["filename"] == "small.png"
    assert notice["text"] == f"⚠️ I couldn't send `a.png`: {_TOO_BIG}\nI couldn't send `b.png`: {_TOO_BIG}"


async def test_a_linked_picture_over_the_servers_limit(
    adapter: ChatlyticsAdapter, server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def post(path: str, *, json: Any = None, **_options: Any) -> httpx.Response:
        server.sent.append(json)
        refused = {"error": "media_too_large", "message": "Image too large", "limit_bytes": 32 * 1024 * 1024}
        return httpx.Response(413 if "file" in json else 200, json=refused if "file" in json else {"ok": True},
                              request=httpx.Request("POST", server.base_url + path))

    monkeypatch.setattr(server, "post", post)
    await adapter.send_multiple_images(chat_id=CHAT_ID, images=[("https://example.com/a.png?key=k", "")])
    assert server.sent[1]["text"] == "⚠️ I couldn't send a picture: it's bigger than 32.0 MB, the most I can send."


async def test_the_tool_tells_the_agent_not_the_chat(adapter: ChatlyticsAdapter, server: Server, tmp_path: Path) -> None:
    result = await adapter.send_document(CHAT_ID, resource=str(_big(tmp_path, "a.pdf")))
    assert "at most 764 KB" in (result.error or "") and server.sent == []


async def test_a_file_that_may_have_arrived_is_not_called_lost(
    adapter: ChatlyticsAdapter, server: Server, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("a.pdf", "a.png", "b.png"):
        (tmp_path / "files" / name).write_bytes(b"data")
    real = adapter_module.post_send

    async def lost(client: Any, body: Any, **options: Any) -> Any:
        if "file" in body:
            raise adapter_module.DeliveryUnknown("no answer")
        return await real(client, body, **options)

    monkeypatch.setattr(adapter_module, "post_send", lost)
    result = await adapter.send_document(CHAT_ID, file_path=str(tmp_path / "files" / "a.pdf"))
    assert result.raw_response["failure_notice_sent"] is True and not result.retryable
    images = [(f"file://{tmp_path / 'files' / n}", "") for n in ("a.png", "b.png")]
    await adapter.send_multiple_images(chat_id=CHAT_ID, images=[*images, (f"file://{_big(tmp_path, 'c.png')}", "")])
    assert [b["text"] for b in server.sent] == [
        "\u26a0\ufe0f I'm not sure that `a.pdf` arrived.", f"\u26a0\ufe0f I couldn't send `c.png`: {_TOO_BIG}",
        "\u26a0\ufe0f I'm not sure that `a.png` arrived.\nI'm not sure that `b.png` arrived."]


async def test_a_picture_that_may_have_arrived_isnt_called_lost_with_another(
    adapter: ChatlyticsAdapter, server: Server, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("a.png", "b.png"):
        (tmp_path / "files" / name).write_bytes(b"data")
    real, tries = adapter_module.post_send, []

    async def post(client: Any, body: Any, **options: Any) -> Any:
        if "file" not in body:
            return await real(client, body, **options)
        tries.append(body)
        if len(tries) % 2:
            raise adapter_module.DeliveryUnknown("no answer")
        return httpx.Response(400, json={"error": "broken"}, request=httpx.Request("POST", "http://x"))

    monkeypatch.setattr(adapter_module, "post_send", post)
    images = [(f"file://{tmp_path / 'files' / n}", "") for n in ("a.png", "b.png")]
    result = await adapter.send_multiple_images(chat_id=CHAT_ID, images=images)
    assert [b["text"] for b in server.sent] == [
        "\u26a0\ufe0f I couldn't send `b.png`.", "\u26a0\ufe0f I'm not sure that `a.png` arrived."]
    assert result is None or result.raw_response["failure_notice_sent"] is True  # 0.14 gives no result


async def test_another_failure_keeps_the_hosts_notice(adapter: ChatlyticsAdapter, server: Server, tmp_path: Path) -> None:
    file = tmp_path / "files" / "a.pdf"
    file.write_bytes(b"data")
    server.refusals, server.status = ["broken"], 400
    result = await adapter.send_document(CHAT_ID, file_path=str(file))
    assert not result.success and "failure_notice_sent" not in (result.raw_response or {})
    assert len(server.sent) == 1


async def test_with_warnings_off_nothing_is_said(
    adapter: ChatlyticsAdapter, server: Server, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def muted(*_args: Any, **_options: Any) -> None:
        return None

    monkeypatch.setattr(adapter, "emit_warning", muted, raising=False)
    await _attach(adapter, _big(tmp_path, "a.pdf"))
    assert server.sent == []


@pytest.mark.parametrize("name, kind, line", [
    ("my_report.pdf", "Datei", "`my_report.pdf`: 2.0 MB > 764 KB"), ("note.ogg", "Audio", "Audio: 2.0 MB > 764 KB"),
    ("chart.png", "Bild", "`chart.png`: 2.0 MB > 764 KB")])
async def test_in_another_language_the_host_says_it(
    adapter: ChatlyticsAdapter, server: Server, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, kind: str, line: str
) -> None:
    monkeypatch.setenv("HERMES_LANGUAGE", "de")
    [result] = await _attach(adapter, _big(tmp_path, name))
    [notice] = server.sent
    if adapter_module._host_text("media_kind.file"):
        assert notice["text"] == f"\u26a0\ufe0f Der {kind}-Anhang konnte nicht zugestellt werden.\n{line}"
    else:  # 0.14 has no words of its own for this
        assert notice["text"] == "\u26a0\ufe0f " + line.replace("Audio", "\U0001f4ce")
    if hasattr(BasePlatformAdapter, "_deliver_media_attachments") and name != "chart.png":
        assert result.raw_response["failure_notice_sent"] is True


async def test_in_another_language_a_linked_picture_gets_only_the_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HERMES_LANGUAGE", "de")
    answer = {"error": "media_too_large", "limit_bytes": 32 * 1024 * 1024}
    line = adapter_module._too_big_line(adapter_module._shown_file("image", "https://example.com/a.png?key=k"), answer)
    assert line in ("Bild: > 32.0 MB", "\U0001f4ce: > 32.0 MB")
