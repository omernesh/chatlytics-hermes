"""chatlytics#451 — a media message and the text sent right after it are ONE turn.

hermes-agent merges a follow-up into the pending turn only for a PHOTO burst,
so a video followed by "forward this to X" reached the agent as two turns and it
answered twice. The adapter now holds a media envelope for a short window and
folds in a text-only envelope from the same sender, chat and bot connection.
"""

from __future__ import annotations

import asyncio
import itertools
from typing import Any, Dict, List

from chatlytics_hermes.adapter import ChatlyticsAdapter, _BotConn
from tests._fixtures import FakePlatformConfig
from tests.test_dispatch import BASE_URL, BOT_TOKEN, SESSION_ID

OWNER = "972500000451@c.us"
OTHER = "972500000452@c.us"
GROUP = "120363000000000451@g.us"
WINDOW_MS = 80


def _adapter(**extra_over: Any) -> ChatlyticsAdapter:
    extra: Dict[str, Any] = {
        "base_url": BASE_URL,
        "bot_token": BOT_TOKEN,
        "inbound_mode": "longpoll",
        "media_coalesce_ms": WINDOW_MS,
        "text_coalesce_ms": 0,  # texts have their own window: tests/test_text_coalesce.py
    }
    extra.update(extra_over)
    a = ChatlyticsAdapter(FakePlatformConfig(extra=extra))
    a._running = True  # a connected adapter; _coalesce_key refuses to hold otherwise
    return a


def _record(adapter: ChatlyticsAdapter) -> List[Any]:
    events: List[Any] = []

    async def _rec(event: Any) -> None:
        events.append(event)

    adapter.handle_message = _rec  # type: ignore[assignment]
    return events


_media_ids = itertools.count(1)


def _env(text: str, sender: str = OWNER, chat: str = GROUP, media: bool = False) -> Dict[str, Any]:
    env: Dict[str, Any] = {
        "bot_token": BOT_TOKEN,
        "session_id": SESSION_ID,
        "chat_type": "group" if chat.endswith("@g.us") else "dm",
        "entity_jid": chat,
        "sender_jid": sender,
        "text": text,
        "dispatch": {"reason": "trigger-single", "god_mode": False},
        "ts": 1791283983000,
    }
    if media:
        env.update(has_media=True, media_type="video", message_id=f"AC{next(_media_ids)}")
    return env


async def _settle() -> None:
    await asyncio.sleep(WINDOW_MS / 1000 * 2.5)


async def test_video_then_text_is_one_turn() -> None:
    a = _adapter()
    events = _record(a)
    await a._dispatch_envelope(_env("[media] mime=video/mp4 url=https://x/m/1", media=True))
    assert events == []  # held, waiting for a follow-up
    await a._dispatch_envelope(_env("Forward this to the X group"))
    assert len(events) == 1
    assert events[0].text == "Forward this to the X group\n[media] mime=video/mp4 url=https://x/m/1"
    await _settle()
    assert len(events) == 1  # the cancelled timer never re-sends the media


async def test_media_alone_is_released_after_the_window() -> None:
    a = _adapter()
    events = _record(a)
    await a._dispatch_envelope(_env("[media] video", media=True))
    assert events == []
    await _settle()
    assert [e.text for e in events] == ["[media] video"]


async def test_text_first_does_not_wait_for_media() -> None:
    a = _adapter()
    events = _record(a)
    await a._dispatch_envelope(_env("hello"))
    assert [e.text for e in events] == ["hello"]


async def test_other_sender_or_chat_does_not_merge() -> None:
    a = _adapter()
    events = _record(a)
    await a._dispatch_envelope(_env("[media] video", media=True))
    await a._dispatch_envelope(_env("from someone else", sender=OTHER))
    await a._dispatch_envelope(_env("same sender, other chat", chat=OWNER))
    assert [e.text for e in events] == ["from someone else", "same sender, other chat"]
    await _settle()
    assert [e.text for e in events][-1] == "[media] video"
    assert len(events) == 3


async def test_media_burst_keeps_one_turn_per_media_and_the_last_takes_the_text() -> None:
    a = _adapter()
    events = _record(a)
    await a._dispatch_envelope(_env("[media] one", media=True))
    await a._dispatch_envelope(_env("[media] two", media=True))
    assert [e.text for e in events] == ["[media] one"]
    await a._dispatch_envelope(_env("caption"))
    assert [e.text for e in events] == ["[media] one", "caption\n[media] two"]


async def test_text_after_the_window_is_its_own_turn() -> None:
    a = _adapter()
    events = _record(a)
    await a._dispatch_envelope(_env("[media] video", media=True))
    await _settle()
    await a._dispatch_envelope(_env("late text"))
    assert [e.text for e in events] == ["[media] video", "late text"]


async def test_zero_window_disables_coalescing() -> None:
    a = _adapter(media_coalesce_ms=0)
    events = _record(a)
    await a._dispatch_envelope(_env("[media] video", media=True))
    await a._dispatch_envelope(_env("text"))
    assert [e.text for e in events] == ["[media] video", "text"]


async def test_env_var_overrides_and_bad_values_fall_back(monkeypatch) -> None:
    monkeypatch.setenv("CHATLYTICS_MEDIA_COALESCE_MS", "0")
    assert _adapter().media_coalesce_s == 0
    monkeypatch.setenv("CHATLYTICS_MEDIA_COALESCE_MS", "nope")
    assert _adapter().media_coalesce_s == 1.5
    monkeypatch.delenv("CHATLYTICS_MEDIA_COALESCE_MS")
    assert _adapter(media_coalesce_ms=None).media_coalesce_s == 1.5
    assert _adapter(media_coalesce_ms=99_999).media_coalesce_s == 10.0


async def test_disconnect_releases_a_held_media_turn() -> None:
    a = _adapter()
    events = _record(a)
    await a._dispatch_envelope(_env("[media] video", media=True))
    await a.disconnect()
    assert [e.text for e in events] == ["[media] video"]
    await _settle()
    assert len(events) == 1


async def test_text_inside_the_window_merges_even_after_half_of_it() -> None:
    a = _adapter()
    events = _record(a)
    await a._dispatch_envelope(_env("[media] video", media=True))
    await asyncio.sleep(WINDOW_MS / 1000 / 2)
    await a._dispatch_envelope(_env("forward it"))
    assert [e.text for e in events] == ["forward it\n[media] video"]


async def test_two_bot_connections_do_not_merge() -> None:
    a = _adapter()
    events = _record(a)
    c1, c2 = _BotConn("tok-a", index=0), _BotConn("tok-b", index=1)
    await a._dispatch_envelope(_env("[media] video", media=True), c1)
    await a._dispatch_envelope(_env("text on the other bot"), c2)
    assert [e.text for e in events] == ["text on the other bot"]
    await _settle()
    assert [e.text for e in events] == ["text on the other bot", "[media] video"]


async def test_control_envelope_does_not_overtake_held_media() -> None:
    a = _adapter()
    events = _record(a)

    async def _ctl(env: Dict[str, Any]) -> None:
        events.append("CONTROL:" + env["action"])

    a._handle_control_envelope = _ctl  # type: ignore[assignment]
    await a._dispatch_envelope(_env("[media] video", media=True))
    await a._dispatch_envelope({**_env(""), "kind": "control", "action": "interrupt"})
    assert [e if isinstance(e, str) else e.text for e in events] == ["[media] video", "CONTROL:interrupt"]
    await _settle()
    assert len(events) == 2  # the released media is not sent again


async def test_slash_command_text_is_never_merged_with_media() -> None:
    a = _adapter()
    events = _record(a)
    await a._dispatch_envelope(_env("[media] video", media=True))
    await a._dispatch_envelope(_env("/model gpt-x"))
    assert [e.text for e in events] == ["[media] video", "/model gpt-x"]
    await _settle()
    assert len(events) == 2


async def test_plaintext_gateway_command_is_never_merged_with_media() -> None:
    a = _adapter()
    events = _record(a)
    await a._dispatch_envelope(_env("[media] video", media=True, chat=OWNER))
    await a._dispatch_envelope(_env("restart gateway", chat=OWNER))
    assert [e.text for e in events] == ["[media] video", "restart gateway"]


async def test_nothing_is_held_once_disconnect_started() -> None:
    a = _adapter()
    events = _record(a)
    await a.disconnect()
    await a._dispatch_envelope(_env("[media] late video", media=True))
    assert [e.text for e in events] == ["[media] late video"]  # straight through
    assert a._held_media == {}


async def test_merge_drops_the_duplicated_sender_tag() -> None:
    from chatlytics_hermes.adapter import _merge_media_and_text
    from types import SimpleNamespace

    m = SimpleNamespace(text="[u1] [media: video | id: A]")
    t = SimpleNamespace(text="[u1] forward it")
    assert _merge_media_and_text(m, t).text == "[u1] forward it\n[media: video | id: A]"
