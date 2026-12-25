"""A local file travels inside the body of /api/v1/send, which the server limits to 1 MiB."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from chatlytics_hermes.adapter import INLINE_FILE_MAX_BYTES, FileTooLarge, _coerce_success_payload
from tests.test_media import CHAT_ID, adapter, mock_router  # noqa: F401

SERVER_BODY_LIMIT = 1024 * 1024


def _route(router: Any) -> Any:
    """A server that takes no uploads. See test_upload.py for one that does."""
    router.get("/api/v1/bot/me").mock(return_value=httpx.Response(200, json={"limits": {"version": 1}}))
    return router.post("/api/v1/send").mock(return_value=httpx.Response(200, json={"success": True, "messageId": "m1"}))


async def test_the_largest_file_fits_the_servers_limit(adapter: Any, mock_router: Any, tmp_path: Path) -> None:  # noqa: F811
    mock_router.get("/health").mock(return_value=httpx.Response(200, json={}))
    route = _route(mock_router)
    await adapter.connect()
    file = tmp_path / "report.pdf"
    file.write_bytes(b"x" * INLINE_FILE_MAX_BYTES)
    try:
        result = await adapter.send_document(CHAT_ID, file, caption="c" * 1024)
        assert result.success is True
        assert len(route.calls.last.request.content) <= SERVER_BODY_LIMIT
    finally:
        await adapter.disconnect()


@pytest.mark.parametrize("form", ["path", "string", "bytes"])
async def test_a_larger_file_is_not_sent_and_the_agent_is_told_why(
    adapter: Any, mock_router: Any, tmp_path: Path, form: str,  # noqa: F811
) -> None:
    mock_router.get("/health").mock(return_value=httpx.Response(200, json={}))
    route = _route(mock_router)
    await adapter.connect()
    data = b"x" * (3 * 1024 * 1024)
    file = tmp_path / "clip.mp4"
    file.write_bytes(data)
    try:
        result = await adapter.send_video(CHAT_ID, resource={"path": file, "string": str(file), "bytes": data}[form])
    finally:
        await adapter.disconnect()
    assert result.success is False and not result.retryable
    assert result.error == (
        "File too large: it is 3.0 MB, and a local file can be at most 764 KB. "
        "Nothing was sent. Make it smaller or, only if it is already online, send its link instead."
    )
    assert not route.called


async def test_a_long_caption_counts_too(adapter: Any, mock_router: Any, tmp_path: Path) -> None:  # noqa: F811
    mock_router.get("/health").mock(return_value=httpx.Response(200, json={}))
    route = _route(mock_router)
    await adapter.connect()
    file = tmp_path / "report.pdf"
    file.write_bytes(b"x" * INLINE_FILE_MAX_BYTES)
    try:
        refused = await adapter.send_document(CHAT_ID, file, caption="ש" * 4000)
        assert refused.success is False and "Send the caption as a separate message" in refused.error
        assert not route.called
        file.write_bytes(b"x" * (INLINE_FILE_MAX_BYTES - 6000))
        assert (await adapter.send_document(CHAT_ID, file, caption="ש" * 4000)).success is True
        assert len(route.calls.last.request.content) <= SERVER_BODY_LIMIT
    finally:
        await adapter.disconnect()


async def test_a_link_has_no_such_limit(adapter: Any, mock_router: Any) -> None:  # noqa: F811
    mock_router.get("/health").mock(return_value=httpx.Response(200, json={}))
    route = _route(mock_router)
    await adapter.connect()
    try:
        assert (await adapter.send_video(CHAT_ID, "https://cdn.example/large.mp4")).success is True
    finally:
        await adapter.disconnect()
    assert json.loads(route.calls.last.request.content)["file"]["url"] == "https://cdn.example/large.mp4"


def test_a_file_just_over_the_limit_isnt_said_to_be_at_the_limit() -> None:
    assert "it is 765 KB" in str(FileTooLarge(INLINE_FILE_MAX_BYTES + 1))


def test_the_servers_advice_reaches_the_agent() -> None:
    body = {"success": False, "code": "payload_too_large", "error": "Request body too large", "hint": "Send larger files as file.url."}
    assert _coerce_success_payload(413, body) == (False, "Request body too large. Send larger files as file.url.")
    assert _coerce_success_payload(400, {**body, "error": "bad"}) == (False, "bad")
    assert _coerce_success_payload(413, {"error": "too large", "hint": {"a": 1}}) == (False, "too large")
