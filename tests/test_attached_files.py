"""A file in the agent's reply arrives.

hermes-agent takes the file out of the reply and calls the adapter by its own argument names. These tests let the
installed hermes-agent make the call, so they fail when its names and the plugin's differ.
"""

from __future__ import annotations

import inspect
import os
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

import httpx
import pytest
from gateway.platforms.base import BasePlatformAdapter

from chatlytics_hermes import adapter as adapter_module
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

    async def post(self, path: str, *, json: Any = None, **_options: Any) -> httpx.Response:
        self.sent.append(json)
        refused = self.refusals.pop(0) if self.refusals else None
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


async def test_a_file_refused_by_the_burst_cap_is_sent_after_its_window(
    adapter: ChatlyticsAdapter, server: Server, tmp_path: Path, waits: List[float]
) -> None:
    file = tmp_path / "files" / "report.pdf"
    file.write_bytes(b"data")
    server.refusals = [_CAP]
    [result] = await _attach(adapter, file)
    assert result.success and waits == [60.0] and len(server.sent) == 2


async def test_all_files_together_wait_for_one_window(
    adapter: ChatlyticsAdapter, server: Server, waits: List[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def send(chat: str = CHAT_ID) -> bool:
        server.refusals = [_CAP]
        return (await adapter.send_document(chat_id=chat, file_path="https://example.com/a.pdf")).success

    assert [await send(), await send(), await send()] == [True, False, False]
    assert await send("15550002222@c.us")
    assert waits == [60.0, 60.0]
    later = adapter_module.time.monotonic() + 301
    monkeypatch.setattr(adapter_module.time, "monotonic", lambda: later)
    assert await send()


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
