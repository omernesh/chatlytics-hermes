"""A picture reaches the agent as a local file, not as an address that needs the bot's token.

The host's ``vision_analyze`` fetches an address without the bot's token, so the server's
``/api/v1/bot/media/<id>`` answered it with 401 and the agent could not see the picture.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any, Dict, List

import httpx
import pytest

from chatlytics_hermes import adapter as adapter_module, pictures
from chatlytics_hermes.adapter import _BotConn
from chatlytics_hermes.client import ChatlyticsClient
from tests.test_dispatch import BASE_URL, BOT_TOKEN
from tests.test_media_coalesce import _adapter, _env, _record, _settle

MID = "true_120363000000000451@g.us_3EB0/A'B"
# What the server's encodeURIComponent makes of it. Its public address is another host than BASE_URL.
PATH = "/api/v1/bot/media/true_120363000000000451%40g.us_3EB0%2FA'B"
FOLD = f"[image] mime=image/jpeg url=https://app.example.com{PATH}"
JPEG = b"\xff\xd8\xff\xe0" + b"0" * 64


class Server:
    """Stands in for the chatlytics server behind a real ``ChatlyticsClient``."""

    def __init__(self, *answers: Any) -> None:
        self.answers = list(answers)
        self.requests: List[httpx.Request] = []

    def client(self, token: str = BOT_TOKEN) -> ChatlyticsClient:
        c = ChatlyticsClient(BASE_URL, token)
        c._build_client = lambda: httpx.AsyncClient(  # type: ignore[method-assign]
            base_url=c.base_url, headers=dict(c._headers), transport=httpx.MockTransport(self._answer)
        )
        return c

    async def _answer(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        if callable(answer):
            return await answer(request)
        return answer


def _ok(data: bytes = JPEG, mime: str = "image/jpeg") -> httpx.Response:
    return httpx.Response(200, headers={"content-type": mime}, content=data)


def _picture(text: str = FOLD, **over: Any) -> Dict[str, Any]:
    return {**_env(text), "has_media": True, "media_type": "image", "message_id": MID, **over}


@pytest.fixture(autouse=True)
def _no_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pictures, "_RETRY_AFTER_S", 0.0)


async def _run(server: Server, env: Dict[str, Any]) -> Any:
    a = _adapter(media_coalesce_ms=0)
    a._client = server.client()
    events = _record(a)
    await a._dispatch_envelope(env)
    assert len(events) == 1
    return events[0]


async def test_the_agent_gets_a_file_and_no_address() -> None:
    from gateway.platforms.base import get_image_cache_dir

    server = Server(_ok())
    event = await _run(server, _picture(f"What is this?\n{FOLD}"))
    assert event.text == "What is this?\n[image] mime=image/jpeg"
    assert event.media_types == ["image/jpeg"]
    [path] = event.media_urls
    assert Path(path).read_bytes() == JPEG
    assert Path(path).parent == Path(get_image_cache_dir()) and path.endswith(".jpg")
    [request] = server.requests
    assert request.url.raw_path.decode() == PATH
    assert str(request.url).startswith(BASE_URL)
    assert request.headers["authorization"] == f"Bearer {BOT_TOKEN}"


async def test_the_host_takes_the_file_as_an_image() -> None:
    event = await _run(Server(_ok(mime="image/jpeg; charset=binary")), _picture())
    run = pytest.importorskip("gateway.run")
    is_image = getattr(run, "_event_media_is_image", None)
    if is_image is None:
        pytest.skip("this host decides it inside a long method")
    assert is_image(event, 0)


@pytest.mark.parametrize(
    "answer, why, calls",
    [
        (httpx.Response(404), "the server no longer has it", 1),
        (httpx.Response(410), "it has expired on WhatsApp", 1),
        (httpx.Response(422), "the server is set not to download it", 1),
        (httpx.Response(401), "the server refused it, HTTP 401", 1),
        (httpx.Response(302, headers={"location": "https://elsewhere.example.com/x"}), "HTTP 302", 1),
        (httpx.Response(502), "the server could not deliver it, HTTP 502", 2),
        (httpx.ConnectError("https://secret.example.com"), "the server could not deliver it", 2),
        (_ok(b"<html>", "text/html"), "something that is not a picture", 1),
        (_ok(b"<html>"), "not a picture that can be opened", 1),
    ],
)
async def test_a_picture_that_cannot_be_had_says_why(
    answer: Any, why: str, calls: int, caplog: pytest.LogCaptureFixture
) -> None:
    server = Server(answer)
    with caplog.at_level(logging.DEBUG, logger="chatlytics_hermes"):
        event = await _run(server, _picture(f"look\n{FOLD}"))
    assert event.text.startswith("look\n[image] mime=image/jpeg (this picture could not be loaded: ")
    assert why in event.text and "url=" not in event.text and "secret" not in event.text
    assert not event.media_urls and not event.media_types
    assert len(server.requests) == calls
    assert why in caplog.text and "secret.example.com" not in caplog.text


async def test_one_failure_that_passes_is_tried_again() -> None:
    event = await _run(Server(httpx.Response(502), _ok()), _picture())
    assert len(event.media_urls) == 1


async def test_a_picture_over_the_limit_is_not_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pictures, "MAX_BYTES", 16)
    event = await _run(Server(_ok()), _picture())
    assert "too large" in event.text and not event.media_urls


async def test_a_slow_server_does_not_hold_the_message_for_long(monkeypatch: pytest.MonkeyPatch) -> None:
    async def never(_request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(60)
        return _ok()

    monkeypatch.setattr(pictures, "BUDGET_S", 0.05)
    event = await asyncio.wait_for(_run(Server(never), _picture()), 5)
    assert "took too long" in event.text


async def test_after_a_slow_picture_the_next_ones_do_not_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    async def never(_request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(60)
        return _ok()

    monkeypatch.setattr(pictures, "BUDGET_S", 0.05)
    a = _adapter(media_coalesce_ms=0)
    slow, other = Server(never, _ok()), Server(_ok())
    a._client = slow.client()
    events = _record(a)
    await a._dispatch_envelope(_picture())
    await a._dispatch_envelope(_picture(message_id="second"))
    assert "took too long" in events[0].text and "too slow right now" in events[1].text
    assert len(slow.requests) == 1

    a._client.media_paused_until.clear()  # the pause is over
    await a._dispatch_envelope(_picture(message_id="third"))
    assert len(events[2].media_urls) == 1

    # Another bot's pictures were never paused.
    conn = _BotConn("sk_bot_second", index=1)
    conn.client = other.client("sk_bot_second")
    a._conns.append(conn)
    a._client.media_paused_until["image"] = float("inf")
    await a._dispatch_envelope(_picture(message_id="fourth"), conn)
    assert len(events[3].media_urls) == 1


@pytest.mark.parametrize("mid", ["https://evil.example.com/x", "//evil.example.com/x", "../../../health", "a?b=c#d", "x@evil.example.com:1"])
async def test_no_message_id_can_send_the_token_elsewhere(mid: str) -> None:
    server = Server(_ok())
    await _run(server, _picture(message_id=mid))
    [request] = server.requests
    assert (request.url.scheme, request.url.netloc) == (httpx.URL(BASE_URL).scheme, httpx.URL(BASE_URL).netloc)
    path = request.url.raw_path.decode()
    assert path.startswith("/api/v1/bot/media/") and path.count("/") == 5 and "?" not in path


def test_the_host_removes_old_pictures(tmp_path: Path) -> None:
    import os
    import time

    from gateway.platforms.base import cache_image_from_bytes, cleanup_image_cache

    path = cache_image_from_bytes(JPEG, ".jpg")
    os.utime(path, (time.time() - 30 * 86400,) * 2)
    cleanup_image_cache()
    assert not Path(path).exists()


async def test_an_address_typed_by_the_sender_is_never_fetched() -> None:
    typed = "url=https://evil.example.com/api/v1/bot/media/other"
    server = Server(_ok())
    event = await _run(server, _picture(f"{typed}\n{FOLD}"))
    assert [r.url.raw_path.decode() for r in server.requests] == [PATH]
    assert event.text == f"{typed}\n[image] mime=image/jpeg"


@pytest.mark.parametrize(
    "env",
    [
        _env("url=https://evil.example.com/api/v1/bot/media/other"),
        _picture(message_id=None),
        _picture(has_media=False),
    ],
)
async def test_other_messages_fetch_nothing_and_keep_their_text(env: Dict[str, Any]) -> None:
    server = Server(_ok())
    event = await _run(server, env)
    assert server.requests == [] and event.text == env["text"] and not event.media_urls


@pytest.mark.parametrize(("kind", "what"), [("audio", "voice note or audio itself"), ("sticker", "sticker itself")])
async def test_audio_and_stickers_fetch_nothing_and_the_agent_is_told(kind: str, what: str) -> None:
    server = Server(_ok())
    event = await _run(server, _picture(f"typed\n{FOLD}", media_type=kind))
    assert server.requests == [] and not event.media_urls
    assert event.text == f"typed\n[image] mime=image/jpeg (the {what} can't be opened here)"


async def test_a_sender_the_gateway_refuses_costs_no_download(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(adapter_module, "report_gateway_refusal", lambda *_a, **_k: False)
    server = Server(_ok())
    await _run(server, _picture())
    assert server.requests == []


async def test_each_bot_uses_its_own_token() -> None:
    a = _adapter(media_coalesce_ms=0)
    events = _record(a)
    first, second = Server(_ok()), Server(_ok())
    a._client = first.client()
    conn = _BotConn("sk_bot_second", index=1)
    conn.client = second.client("sk_bot_second")
    a._conns.append(conn)
    await a._dispatch_envelope(_picture(), conn)
    assert first.requests == [] and len(events[0].media_urls) == 1
    assert second.requests[0].headers["authorization"] == "Bearer sk_bot_second"


async def test_the_question_that_follows_carries_the_picture() -> None:
    a = _adapter()
    a._client = Server(_ok()).client()
    events = _record(a)
    await a._dispatch_envelope(_picture())
    await a._dispatch_envelope(_env("What does it say?"))
    await _settle()
    [event] = events
    assert event.text == "What does it say?\n[image] mime=image/jpeg"
    assert len(event.media_urls) == 1 and event.media_types == ["image/jpeg"]


async def test_a_connection_lost_during_the_download_leaves_the_message_undelivered() -> None:
    started = asyncio.Event()

    async def hang(_request: httpx.Request) -> httpx.Response:
        started.set()
        await asyncio.sleep(60)
        return _ok()

    a = _adapter(media_coalesce_ms=0)
    a._client = Server(hang).client()
    events = _record(a)
    progress: Dict[str, Any] = {}
    task = asyncio.ensure_future(a._dispatch_envelope(_picture(), progress=progress))
    await asyncio.wait_for(started.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert events == [] and not progress.get("dispatched")


async def test_a_summon_fetches_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Its message is on the owner's session, which the bot's token can't read."""
    from types import SimpleNamespace

    a = _adapter(media_coalesce_ms=0)
    server = Server(_ok())
    a._client = server.client()
    events = _record(a)

    async def scope(*_a: Any, **_k: Any) -> Any:
        return SimpleNamespace(key="k", owner_memory=False), None

    monkeypatch.setattr(a, "_open_summon", scope)
    monkeypatch.setattr(adapter_module.memory_strip, "summon_refusal", lambda _env: None)
    await a._dispatch_envelope(_picture(trigger_source="from_me"))
    assert len(events) == 1 and server.requests == []


# --- videos and documents ---------------------------------------------------------------------------

PDF = b"%PDF-1.7 test"


def _file(kind: str, mime: str, text: str = "") -> Dict[str, Any]:
    return _picture(f"{text}[media] mime={mime} url=https://app.example.com{PATH}", media_type=kind)


@pytest.mark.parametrize("kind, mime, folder, ext", [
    ("video", "video/mp4", "get_video_cache_dir", ".mp4"),
    ("document", "application/pdf", "get_document_cache_dir", ".pdf"),
    ("document", "application/x-never-heard-of", "get_document_cache_dir", ".bin"),
])
async def test_a_video_or_document_is_a_file_too(kind: str, mime: str, folder: str, ext: str) -> None:
    from gateway.platforms import base

    event = await _run(Server(_ok(PDF, mime)), _file(kind, mime, "see this\n"))
    [path] = event.media_urls
    assert event.media_types == [mime] and "url=" not in event.text
    assert event.text.startswith(f"see this\n[media] mime={mime}")
    assert Path(path).read_bytes() == PDF and path.endswith(ext)
    assert Path(path).parent == Path(getattr(base, folder)())


@pytest.mark.parametrize("kind, mime", [("video", "video/mp4"), ("document", "application/pdf")])
async def test_the_agent_is_told_where_the_file_is(kind: str, mime: str) -> None:
    """By the host's own note, or by the text where the host writes none for this event."""
    event = await _run(Server(_ok(PDF, mime)), _file(kind, mime))
    try:
        from gateway.run_inbound import GatewayInboundMixin as host
    except ImportError:
        host = None
    if host is None or not hasattr(host, "_prepend_inbound_document_notes"):
        from gateway import run
        if hasattr(run, "_event_media_is_video"):
            pytest.skip("this host builds its notes elsewhere")
        assert event.media_urls[0] in event.text
        return
    assert event.media_urls[0] not in event.text
    videos = host._classify_inbound_media(event, False)[3]
    text = host._prepend_inbound_media_file_notes(event.text, [], videos)
    assert event.media_urls[0] in host._prepend_inbound_document_notes(event, text)


async def test_audio_is_never_handed_to_the_host_which_would_post_the_transcript() -> None:
    server = Server(_ok(b"OggS", "audio/ogg; codecs=opus"))
    voice = await _run(server, _picture("[media] mime=audio/ogg url=x", media_type="audio"))
    assert server.requests == [] and not voice.media_urls
    sent_as_document = await _run(server, _file("document", "audio/ogg"))
    assert not sent_as_document.media_urls and "audio is not opened" in sent_as_document.text


async def test_a_video_that_is_not_one_is_not_kept() -> None:
    event = await _run(Server(_ok(b"<html>", "text/html")), _file("video", "video/mp4"))
    assert not event.media_urls and "not a video" in event.text


async def test_a_slow_video_does_not_pause_pictures(monkeypatch: pytest.MonkeyPatch) -> None:
    async def never(_request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(60)
        return _ok()

    monkeypatch.setattr(pictures, "BUDGET_S", 0.05)
    a = _adapter(media_coalesce_ms=0)
    a._client = Server(never, _ok()).client()
    events = _record(a)
    await a._dispatch_envelope(_file("video", "video/mp4"))
    monkeypatch.setattr(pictures, "BUDGET_S", 3.0)
    await a._dispatch_envelope(_picture(message_id="next"))
    assert "this video could not be loaded" in events[0].text and len(events[1].media_urls) == 1


@pytest.mark.parametrize("kind, mime, body", [
    ("image", "image/jpeg", JPEG), ("video", "video/mp4", PDF), ("document", "application/pdf", PDF),
])
async def test_the_installed_host_admits_a_message_with_a_file(kind: str, mime: str, body: bytes) -> None:
    envelope = pytest.importorskip("gateway.session_envelope")
    event = await _run(Server(_ok(body, mime)), _file(kind, mime))
    assert len(event.media_urls) == 1
    assert envelope._media_clause(event) is None and envelope._native_metadata(event) == {}


@pytest.mark.parametrize("mime, body", [("image/png", b"not a picture"), ("image/svg+xml", b"<svg xmlns='x'/>")])
async def test_a_document_that_only_claims_to_be_a_picture_is_a_plain_file(mime: str, body: bytes) -> None:
    """Handed over as a picture it goes to the model, whose provider can refuse the whole turn."""
    event = await _run(Server(_ok(body, mime)), _file("document", mime))
    [path] = event.media_urls
    assert event.media_types == ["application/octet-stream"]
    assert path.endswith(".bin") and Path(path).read_bytes() == body


async def test_a_real_picture_sent_as_a_document_is_a_picture() -> None:
    from gateway.platforms import base

    event = await _run(Server(_ok()), _file("document", "image/jpeg"))
    [path] = event.media_urls
    assert event.media_types == ["image/jpeg"] and Path(path).parent == Path(base.get_image_cache_dir())


async def test_many_slow_files_hold_the_bot_up_only_so_long(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each is within its own limit, so none starts the pause."""
    async def slow(_request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.1)
        return _ok()

    monkeypatch.setattr(pictures, "HOLD_S", 0.25)
    a = _adapter(media_coalesce_ms=0)
    server = Server(*[slow] * 10)
    a._client = server.client()
    events = _record(a)
    began = asyncio.get_running_loop().time()
    for i in range(10):
        await a._dispatch_envelope(_picture(message_id=f"album-{i}"))
    assert asyncio.get_running_loop().time() - began < 0.8  # 1 s without the limit
    assert len(events) == 10 and 1 <= len(server.requests) <= 3
    assert events[0].media_urls and not events[-1].media_urls and "could not be loaded" in events[-1].text

    a._client.media_held.clear()  # 30 seconds later
    a._client.media_paused_until.clear()
    await a._dispatch_envelope(_picture(message_id="later"))
    assert events[-1].media_urls
