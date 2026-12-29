"""A local file too large for the send request is uploaded first, if the server takes uploads."""

from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path
from types import SimpleNamespace
from typing import Any, AsyncIterator, Dict, List, Optional

import httpx
import pytest
from aiohttp import web

from chatlytics_hermes import adapter as adapter_module, send_once
from chatlytics_hermes.adapter import INLINE_FILE_MAX_BYTES, ChatlyticsAdapter
from chatlytics_hermes.client import ChatlyticsClient
from tests.test_questions import CHAT_ID, _make_adapter

MB = 1024 * 1024
_CAP = "[mimicry] Send blocked: Burst cap reached (5/5 in 0s)"  # so that a queued file leaves at once


class Server:
    """The upload contract over real HTTP."""

    def __init__(self) -> None:
        self.max_bytes: Optional[Dict[str, Any]] = {"file": 5 * MB, "image": 3 * MB, "video": 9 * MB, "voice": 2 * MB}
        self.me_status = 200
        self.me_answers: List[web.Response] = []
        self.slow = 0.0  # seconds before /send answers
        self.uploads: List[Dict[str, Any]] = []
        self.sent: List[Dict[str, Any]] = []
        self.upload_answers: List[web.Response] = []
        self.refusals: List[Any] = []  # texts of the burst cap, or whole answers
        self.keys: List[str] = []
        self.base_url = ""

    async def me(self, request: web.Request) -> web.Response:
        if self.me_answers:
            return self.me_answers.pop(0)
        limits = {"version": 1, **({"upload": {"expires_in_seconds": 3600, "max_bytes": self.max_bytes}} if self.max_bytes else {})}
        return web.json_response({"limits": limits}, status=self.me_status)

    async def upload(self, request: web.Request) -> web.Response:
        seen, pieces = hashlib.sha256(), 0
        async for piece in request.content.iter_any():
            seen.update(piece)
            pieces += len(piece)
        assert pieces == request.content_length
        self.uploads.append({**request.query, "mime": request.content_type, "size": pieces, "sha": seen.hexdigest(),
                             "token": request.headers["Authorization"], "url": str(request.rel_url)})
        if self.upload_answers:
            return self.upload_answers.pop(0)
        return web.json_response({"success": True, "upload_id": f"u{len(self.uploads)}", "size": pieces}, status=201)

    async def send(self, request: web.Request) -> web.Response:
        self.sent.append({**await request.json(), "token": request.headers["Authorization"]})
        self.keys.append(request.headers["Idempotency-Key"])
        await asyncio.sleep(self.slow)
        if self.refusals:
            refusal = self.refusals.pop(0)
            return web.json_response({"error": refusal}, status=403) if isinstance(refusal, str) else refusal
        return web.json_response({"success": True, "messageId": "m1"})


@pytest.fixture
async def server() -> AsyncIterator[Server]:
    made = Server()
    app = web.Application(client_max_size=MB)
    app.router.add_get("/api/v1/bot/me", made.me)
    app.router.add_post("/api/v1/bot/media/uploads", made.upload)
    app.router.add_post("/api/v1/send", made.send)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    made.base_url = f"http://127.0.0.1:{runner.addresses[0][1]}"
    yield made
    await runner.cleanup()


@pytest.fixture
async def adapter(server: Server) -> AsyncIterator[ChatlyticsAdapter]:
    made = _make_adapter()
    made._client = ChatlyticsClient(server.base_url, "sk_bot_a")
    yield made
    await made._client.aclose()


def _file(folder: Path, name: str, size: int) -> Path:
    path = folder / name
    path.write_bytes(bytes(range(256)) * (size // 256) + b"x" * (size % 256))
    return path


@pytest.mark.parametrize("name, method, kind, mime", [
    ("Übersicht 1&2.pdf", "send_document", "file", "application/pdf"), ("clip.mp4", "send_video", "video", "video/mp4"),
    ("chart.png", "send_image", "image", "image/png"), ("note.ogg", "send_voice", "voice", "audio/ogg")])
async def test_a_larger_file_is_uploaded_and_sent(
    adapter: ChatlyticsAdapter, server: Server, tmp_path: Path, name: str, method: str, kind: str, mime: str
) -> None:
    file = _file(tmp_path, name, 1_500_001)
    result = await getattr(adapter, method)(CHAT_ID, resource=str(file), caption="look")
    assert result.success, result.error
    [upload], [sent] = server.uploads, server.sent
    assert upload["url"] == f"/api/v1/bot/media/uploads?type={kind}"  # no name: addresses end up in logs
    assert upload["mime"] == "application/octet-stream"
    assert upload["sha"] == hashlib.sha256(file.read_bytes()).hexdigest()
    assert sent["type"] == kind and sent["caption"] == "look"
    assert sent["file"] == {"upload_id": "u1", "mimetype": mime, "filename": name}


async def test_a_small_file_still_travels_in_the_request(adapter: ChatlyticsAdapter, server: Server, tmp_path: Path) -> None:
    file = _file(tmp_path, "a.pdf", INLINE_FILE_MAX_BYTES)
    assert (await adapter.send_document(CHAT_ID, resource=file)).success
    assert server.uploads == [] and "data" in server.sent[0]["file"]


async def test_bytes_and_a_long_caption(adapter: ChatlyticsAdapter, server: Server, tmp_path: Path) -> None:
    assert (await adapter.send_video(CHAT_ID, resource=b"x" * MB)).success
    file = _file(tmp_path, "a.pdf", INLINE_FILE_MAX_BYTES)
    assert (await adapter.send_document(CHAT_ID, resource=file, caption="ש" * 4000)).success
    assert [u["size"] for u in server.uploads] == [MB, INLINE_FILE_MAX_BYTES]


async def test_a_file_over_the_servers_limit_is_not_uploaded(
    adapter: ChatlyticsAdapter, server: Server, tmp_path: Path
) -> None:
    file = _file(tmp_path, "a.pdf", 6 * MB)
    result = await adapter.send_document(CHAT_ID, resource=file)
    assert result.error == ("File too large: it is 6.0 MB, and a local file can be at most 5.0 MB. "
                            "Nothing was sent. Make it smaller.")
    assert not (await adapter.send_document(CHAT_ID, str(file))).success  # from a reply
    assert [b.get("text") for b in server.sent] == ["\u26a0\ufe0f I couldn't send `a.pdf`: it's 6.0 MB, and the most I can send is 5.0 MB."]
    assert server.uploads == []


@pytest.mark.parametrize("max_bytes, status", [(None, 200), ({"video": 9 * MB}, 200), ({"file": "5"}, 200), (None, 404), (None, 401)])
async def test_without_uploads_everything_stays(
    adapter: ChatlyticsAdapter, server: Server, tmp_path: Path, max_bytes: Any, status: int
) -> None:
    server.max_bytes, server.me_status = max_bytes, status
    result = await adapter.send_document(CHAT_ID, resource=_file(tmp_path, "a.pdf", MB))
    assert "at most 764 KB" in result.error and server.uploads == server.sent == []


@pytest.mark.parametrize("answer", [
    {"status": 413, "data": {"error": "media_too_large", "code": "media_too_large", "limit_bytes": 4 * MB}},
    {"status": 503, "data": {"error": "upload_unavailable", "retry_after_ms": 60000}},
    {"status": 201, "data": {"success": True, "upload_id": "u1", "size": 7}}, {"status": 201, "data": {"success": True}}, {"status": 200, "data": []}])
async def test_a_refused_upload_sends_nothing(
    adapter: ChatlyticsAdapter, server: Server, tmp_path: Path, answer: Dict[str, Any]
) -> None:
    server.upload_answers = [web.json_response(**answer)]
    result = await adapter.send_document(CHAT_ID, resource=_file(tmp_path, "a.pdf", MB))
    assert not result.success and result.error and server.sent == [] and len(server.uploads) == 1


@pytest.fixture
def quick(monkeypatch: pytest.MonkeyPatch) -> List[float]:
    waits: List[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(adapter_module, "asyncio", SimpleNamespace(**{**vars(asyncio), "sleep": sleep}))
    return waits


async def test_a_busy_server_is_asked_again(
    adapter: ChatlyticsAdapter, server: Server, tmp_path: Path, quick: List[float]
) -> None:
    file = _file(tmp_path, "a.pdf", MB)

    def busy() -> web.Response:
        return web.json_response({"error": "upload_busy", "retry_after_ms": 7000}, status=429)

    server.upload_answers = [busy(), web.json_response({"error": "Too many"}, status=429, headers={"Retry-After": "3"})]
    assert (await adapter.send_document(CHAT_ID, resource=file)).success
    assert quick == [7, 3]
    server.upload_answers = [busy(), busy(), busy()]
    assert not (await adapter.send_document(CHAT_ID, resource=file)).success
    assert len(server.uploads) == 6 and len(server.sent) == 1


async def test_a_gateways_error_page_is_tried_once_more(
    adapter: ChatlyticsAdapter, server: Server, tmp_path: Path, quick: List[float]
) -> None:
    server.upload_answers = [web.Response(status=502, text="<html>") for _ in range(2)]
    assert not (await adapter.send_document(CHAT_ID, resource=_file(tmp_path, "a.pdf", MB))).success
    assert len(server.uploads) == 2 and server.sent == []


async def test_an_upload_that_is_gone_is_made_again_under_the_same_key(
    adapter: ChatlyticsAdapter, server: Server, tmp_path: Path
) -> None:
    file = _file(tmp_path, "a.pdf", MB)

    server.refusals = [_gone()]
    assert (await adapter.send_document(CHAT_ID, resource=file)).success
    assert [b["file"]["upload_id"] for b in server.sent] == ["u1", "u2"]
    assert server.keys[0] == server.keys[1]
    server.refusals = [_gone(), _gone()]
    assert not (await adapter.send_document(CHAT_ID, resource=file)).success
    assert len(server.uploads) == 4


async def test_a_large_video_gets_minutes(
    adapter: ChatlyticsAdapter, server: Server, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    waits: List[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(send_once, "_sleep", sleep)
    server.refusals = [web.json_response({"code": "idempotency_in_progress"}, status=409) for _ in range(40)]
    assert (await adapter.send_video(CHAT_ID, resource=_file(tmp_path, "a.mp4", MB))).success
    assert sum(waits) == 200 and len(set(server.keys)) == 1


async def test_a_long_name_keeps_its_ending(adapter: ChatlyticsAdapter, server: Server) -> None:
    assert (await adapter.send_document(CHAT_ID, resource=b"x" * MB, file_name="n" * 300 + ".pdf")).success
    assert server.sent[0]["file"]["filename"] == "n" * 196 + ".pdf"


async def test_a_lost_answer_is_tried_once_more(
    adapter: ChatlyticsAdapter, server: Server, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, quick: List[float]
) -> None:
    real, lost = adapter._client.upload, 1

    async def upload(*args: Any, **options: Any) -> httpx.Response:
        nonlocal lost
        answer = await real(*args, **options)
        lost -= 1
        if lost >= 0:
            raise httpx.ReadTimeout("no answer")
        return answer

    monkeypatch.setattr(adapter._client, "upload", upload)
    file = _file(tmp_path, "a.pdf", MB)
    assert (await adapter.send_document(CHAT_ID, resource=file)).success
    assert server.uploads[0]["sha"] == server.uploads[1]["sha"] and server.sent[0]["file"]["upload_id"] == "u2"
    lost = 2
    assert not (await adapter.send_document(CHAT_ID, resource=file)).success
    assert len(server.uploads) == 4 and len(server.sent) == 1


def _gone() -> web.Response:
    return web.json_response({"error": "upload_not_found", "code": "upload_not_found"}, status=410)


def _hold_queue(adapter: ChatlyticsAdapter) -> None:
    """Files that wait stay where they are until :func:`_queue_done`."""
    adapter._client.pace.file_wait = lambda: 0.01  # type: ignore[method-assign]


async def _queue_done(adapter: ChatlyticsAdapter) -> None:
    vars(adapter._client.pace).pop("file_wait", None)
    await asyncio.gather(*(queue.sender for queue in adapter._file_queues.values()))


async def test_a_queued_file_uses_the_same_upload(adapter: ChatlyticsAdapter, server: Server, tmp_path: Path) -> None:
    server.refusals = [_CAP, _CAP]
    result = await adapter.send_document(CHAT_ID, str(_file(tmp_path, "a.pdf", MB)))
    assert result.raw_response == {"queued": True}
    await _queue_done(adapter)
    assert len(server.uploads) == 1 and [b["file"]["upload_id"] for b in server.sent] == ["u1"] * 3


async def test_a_queued_file_whose_upload_is_gone_is_uploaded_again(
    adapter: ChatlyticsAdapter, server: Server, tmp_path: Path
) -> None:
    first, second = _file(tmp_path, "a.pdf", MB), _file(tmp_path, "b.pdf", 2 * MB)
    server.refusals = [_CAP, _gone(), _CAP, _gone()]  # the new upload is refused by the cap, and then gone too
    _hold_queue(adapter)
    await adapter.send_document(CHAT_ID, str(first), caption="look")
    await adapter.send_document(CHAT_ID, str(second))
    await _queue_done(adapter)
    assert [u["size"] for u in server.uploads] == [MB, 2 * MB, MB, MB]
    assert [b["file"]["upload_id"] for b in server.sent] == ["u1", "u1", "u3", "u3", "u4", "u2"]
    assert server.sent[4]["caption"] == "look" and server.sent[4]["file"]["filename"] == "a.pdf"
    assert server.keys[1] == server.keys[2] and server.keys[3] == server.keys[4]
    assert len(set(server.keys)) == 4


async def test_a_queued_voice_reply_survives_although_its_file_is_deleted(
    adapter: ChatlyticsAdapter, server: Server, tmp_path: Path
) -> None:
    file = _file(tmp_path, "tts_reply.ogg", MB)
    server.refusals = [_CAP, _gone()]
    assert (await adapter.send_voice(CHAT_ID, str(file))).success
    file.unlink()  # as hermes-agent does
    await _queue_done(adapter)
    assert server.uploads[0]["sha"] == server.uploads[1]["sha"]
    assert server.sent[-1]["file"] == {"upload_id": "u2", "mimetype": "audio/ogg", "filename": "tts_reply.ogg"}


async def test_the_chat_is_told_when_a_queued_file_cannot_be_uploaded_again(
    adapter: ChatlyticsAdapter, server: Server, tmp_path: Path
) -> None:
    file = _file(tmp_path, "a.pdf", MB)
    _hold_queue(adapter)
    server.refusals = [_CAP, _gone()]
    await adapter.send_document(CHAT_ID, str(file))
    await adapter.send_document(CHAT_ID, str(_file(tmp_path, "b.pdf", MB)))
    file.unlink()
    await _queue_done(adapter)
    assert [b.get("text") or b["file"]["upload_id"] for b in server.sent] == [
        "u1", "u1", "\u26a0\ufe0f I couldn't send `a.pdf`.", "u2"]


async def test_the_chats_own_bot_uploads_and_sends(adapter: ChatlyticsAdapter, server: Server, tmp_path: Path) -> None:
    first, second = adapter_module._BotConn("sk_bot_a", 0), adapter_module._BotConn("sk_bot_b", 1)
    first.client, second.client = adapter._client, ChatlyticsClient(server.base_url, "sk_bot_b")
    adapter._conns = [first, second]
    adapter._bind_chat_bot(CHAT_ID, second)
    try:
        assert (await adapter.send_document(CHAT_ID, resource=_file(tmp_path, "a.pdf", MB))).success
    finally:
        await second.client.aclose()
    assert server.uploads[0]["token"] == server.sent[0]["token"] == "Bearer sk_bot_b"


async def test_a_folder_that_is_not_allowed_is_not_uploaded(
    adapter: ChatlyticsAdapter, server: Server, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    file = _file(tmp_path, "a.pdf", MB)
    monkeypatch.setenv("CHATLYTICS_UPLOAD_ALLOWED_ROOTS", str(tmp_path / "other"))
    limited = _make_adapter()
    limited._client = adapter._client
    assert "Permission denied" in (await limited.send_document(CHAT_ID, resource=file)).error
    assert server.uploads == server.sent == []


@pytest.mark.parametrize("status", [429, 503])
async def test_a_server_in_trouble_is_not_read_as_no_uploads(
    adapter: ChatlyticsAdapter, server: Server, tmp_path: Path, quick: List[float], status: int
) -> None:
    file = _file(tmp_path, "a.pdf", MB)
    server.me_answers = [web.json_response({"error": "Too many requests", "retryAfterMs": 2000}, status=status)]
    assert (await adapter.send_document(CHAT_ID, resource=file)).success and quick == [2]
    server.me_status = status
    result = await adapter.send_document(CHAT_ID, resource=file)
    assert not result.success and "764" not in result.error and len(server.uploads) == 1


@pytest.fixture
def no_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    async def sleep(_seconds: float) -> None:
        pass

    monkeypatch.setattr(send_once, "_sleep", sleep)


async def test_a_server_error_repeats_the_same_send(
    adapter: ChatlyticsAdapter, server: Server, tmp_path: Path, no_waits: None
) -> None:
    file = _file(tmp_path, "a.pdf", MB)

    def broken() -> web.Response:
        return web.json_response({"error": "internal"}, status=500)

    server.refusals = [broken(), broken()]
    assert (await adapter.send_document(CHAT_ID, resource=file)).success
    assert len(server.sent) == 3 and server.sent[0] == server.sent[1] == server.sent[2] and len(set(server.keys)) == 1
    server.refusals = [broken() for _ in range(20)]  # and the server can't say what became of it
    result = await adapter.send_document(CHAT_ID, resource=file)
    assert result.raw_response == {"delivery_uncertain": True} and not result.retryable
    assert len(set(server.keys)) == 2 and len(server.uploads) == 2


async def test_an_unknown_outcome_is_final(adapter: ChatlyticsAdapter, server: Server, tmp_path: Path) -> None:
    server.refusals = [web.json_response({"code": "send_outcome_unknown"}, status=502)]
    result = await adapter.send_document(CHAT_ID, resource=_file(tmp_path, "a.pdf", MB))
    assert result.raw_response == {"delivery_uncertain": True} and len(server.sent) == 1


async def test_a_tool_answers_before_hermes_agent_gives_it_up(
    adapter: ChatlyticsAdapter, server: Server, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    file = _file(tmp_path, "a.pdf", MB)
    monkeypatch.setattr(adapter_module, "_tool_times", lambda: (5.0, 0.3))
    server.slow = 1.0
    result = await adapter.send_document(CHAT_ID, resource=file)
    assert "still being sent" in result.error and "do not send it again" in result.error and not result.retryable
    assert (await adapter.send_document(CHAT_ID, str(file))).success  # in a reply nothing times it out

    async def never(*_a: Any, **_k: Any) -> None:
        await asyncio.sleep(60)

    sent = len(server.sent)  # on a slow computer the first call can end before its send starts
    monkeypatch.setattr(adapter_module, "_tool_times", lambda: (0.05, 0.3))
    monkeypatch.setattr(adapter._client, "upload", never)
    result = await adapter.send_document(CHAT_ID, resource=file)
    assert result.error == "The upload took too long. Nothing was sent." and len(server.sent) == sent


def test_the_time_for_a_tool_follows_the_hosts_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    upload, total = adapter_module._tool_times()
    assert 285 < upload < total < 390  # the server allows an upload 285 s
    tool_executor = pytest.importorskip("agent.tool_executor")
    monkeypatch.setenv("HERMES_CONCURRENT_TOOL_TIMEOUT_S", "100")
    assert tool_executor._resolve_concurrent_tool_timeout() == 100
    assert adapter_module._tool_times() == pytest.approx((68, 85))
    monkeypatch.setenv("HERMES_CONCURRENT_TOOL_TIMEOUT_S", "0")  # no limit
    assert adapter_module._tool_times() == pytest.approx((285.6, 357))


@pytest.mark.parametrize("change", [-1, 1, MB])
async def test_a_file_that_changes_during_the_upload_fails_cleanly(
    adapter: ChatlyticsAdapter, server: Server, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: int
) -> None:
    file = _file(tmp_path, "a.pdf", MB)
    real = adapter._client.upload

    async def upload(*args: Any, **options: Any) -> httpx.Response:
        file.write_bytes(b"x" * (MB + change))
        return await real(*args, **options)

    monkeypatch.setattr(adapter._client, "upload", upload)
    result = await adapter.send_document(CHAT_ID, resource=file)
    assert result.error == "File read error: the file changed during the upload. Nothing was sent."
    assert server.sent == []
    monkeypatch.undo()
    assert (await adapter.send_document(CHAT_ID, resource=file)).success  # the connection is still usable


@pytest.mark.parametrize("before", ["in progress", "error", "error page", "no answer"])
async def test_an_upload_that_is_gone_after_a_first_try_may_have_been_sent(
    adapter: ChatlyticsAdapter, server: Server, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_waits: None, before: str
) -> None:
    gone = web.json_response({"error": "upload_not_found", "code": "upload_not_found"}, status=410)
    first = {"in progress": web.json_response({"code": "idempotency_in_progress"}, status=409),
             "error": web.json_response({"error": "internal"}, status=500), "no answer": web.json_response({}),
             "error page": web.Response(text="<h1>Internal Server Error</h1>", status=500)}[before]
    server.refusals = [first, gone]
    if before == "no answer":
        real, lost = adapter._client.post, [1]

        async def post(*args: Any, **options: Any) -> httpx.Response:
            answer = await real(*args, **options)
            if lost:
                lost.pop()
                raise httpx.ReadTimeout("no answer")
            return answer

        monkeypatch.setattr(adapter._client, "post", post)
    result = await adapter.send_document(CHAT_ID, resource=_file(tmp_path, "a.pdf", MB))
    assert result.raw_response == {"delivery_uncertain": True} and not result.retryable
    assert "may have been delivered" in result.error
    assert len(server.uploads) == 1 and len(server.sent) == 2 and len(set(server.keys)) == 1
