"""Issue #41: a reply refused by the server's burst cap waits for the window and is sent.

The host resends a refused reply at once as plain text, and the same cap refuses that too, so the
reply was lost. These run the host's own ``_send_with_retry`` against a server with a rolling
window and a fake clock. Fake ids only.
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List, Optional, Tuple

import pytest

from chatlytics_hermes import burst_cap
from chatlytics_hermes.adapter import SendResult, _burst_cap_wait
from tests.test_owner_tagging import _lp_adapter
from tests.test_summon_outbound import _Resp

CHAT = "120363000000000001@g.us"
CAP = "[mimicry] Send blocked: Burst cap reached (5/5 in 60s)"

waits_for_the_server = pytest.mark.skipif(
    "retry_after" not in getattr(SendResult, "__dataclass_fields__", {}),
    reason="this host's SendResult has no retry_after",
)


class _Server:
    """Five sends per rolling 60 s, as the gateway's burst ceiling."""

    def __init__(self, refusal: Optional[str] = None) -> None:
        self.now = 0.0
        self.sent: List[Tuple[float, str]] = []
        self.refused_at: List[float] = []
        self.refusal = refusal

    async def post(self, path: str, json: Dict[str, Any], timeout: Any = None, headers: Any = None) -> _Resp:  # noqa: A002
        recent = [t for t, _ in self.sent if self.now - t < 60.0]
        if self.refusal or len(recent) >= 5:
            self.refused_at.append(self.now)
            return _Resp(403, {"error": self.refusal or CAP, "blocked": True})
        self.sent.append((self.now, json["text"]))
        return _Resp(200, {"success": True, "messageId": f"m{len(self.sent)}"})

    async def sleep(self, seconds: float, *_: Any) -> None:
        self.now += seconds


def _setup(monkeypatch: pytest.MonkeyPatch, server: _Server) -> Any:
    adapter = _lp_adapter()
    if not hasattr(adapter, "_send_with_retry"):
        pytest.skip("host without the retry loop")
    adapter._client = server
    monkeypatch.setattr(asyncio, "sleep", server.sleep)
    return adapter


@waits_for_the_server
async def test_a_reply_over_the_burst_cap_is_sent_once_when_the_window_passes(monkeypatch: Any) -> None:
    server = _Server()
    adapter = _setup(monkeypatch, server)
    for n in range(5):
        assert (await adapter._send_with_retry(CHAT, f"part {n}")).success
    result = await adapter._send_with_retry(CHAT, "**the answer**")
    assert result.success
    assert server.refused_at == [0.0]
    when, text = server.sent[-1]
    assert [t for _, t in server.sent].count(text) == 1 and "the answer" in text
    assert "plain text" not in text.lower()
    assert 60.0 <= when <= 61.0


@waits_for_the_server
async def test_a_cap_that_never_lifts_ends_as_a_failure_without_a_notice(monkeypatch: Any) -> None:
    server = _Server(refusal=CAP)
    adapter = _setup(monkeypatch, server)
    result = await adapter._send_with_retry(CHAT, "the answer")
    assert not result.success and result.retry_after == 60.0
    assert len(server.refused_at) == 3 and server.sent == []


async def test_another_refusal_does_not_wait(monkeypatch: Any) -> None:
    server = _Server(refusal="[mimicry] Send blocked: Hourly cap reached (60/60)")
    adapter = _setup(monkeypatch, server)
    assert not (await adapter._send_with_retry(CHAT, "the answer")).success
    assert server.now == 0.0


@pytest.mark.parametrize(
    ("status", "error", "wait"),
    [
        (403, CAP, 60.0),
        (403, "[mimicry] Send blocked: Burst cap reached (3/3 in 20s)", 20.0),
        (403, "[mimicry] Send blocked: Burst cap reached (3/3 in 600s)", 60.0),
        (403, "[mimicry] Send blocked: Daily cap reached (9/9)", None),
        (403, None, None),
        (500, CAP, None),
    ],
)
def test_burst_cap_wait(status: int, error: Optional[str], wait: Optional[float]) -> None:
    assert _burst_cap_wait(status, error) == wait


def test_a_text_the_owner_holds_back_takes_no_room() -> None:
    pace = burst_cap.Pace()
    refusal = "[mimicry] Send blocked: Burst cap reached (5/5 in 60s)"
    pace.note({"type": "text"}, 403, refusal, {"error": refusal})
    pace._closed_until = pace._messages_until = 0.0  # as if that window is over
    for _ in range(9):
        pace.note({"type": "text"}, 200, "", {"ok": True, "not_sent": "text_rule"})
    assert pace.file_wait() == 0
    for _ in range(5):
        pace.note({"type": "text"}, 200, "", {"ok": True, "message_id": "m"})
    assert pace.file_wait() > 0
