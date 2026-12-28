"""Chatlytics WhatsApp Platform Adapter for Hermes Agent (v0.14+).

This module defines the structural plugin contract for the Chatlytics
platform: a ``BasePlatformAdapter`` subclass plus the ``register(ctx)``
entry point that Hermes discovers via the ``hermes_agent.plugins`` entry
point group declared in ``pyproject.toml``.

HERMES-01 scaffolded the contract.  HERMES-02 (this phase) fills in
``connect``, ``disconnect``, ``send``, ``send_typing``, and
``get_chat_info`` against the Chatlytics REST gateway using a shared
``httpx.AsyncClient`` instance owned by the adapter.

Future phases:

- HERMES-03 -- embedded aiohttp inbound webhook server inside
  ``connect`` / ``disconnect`` (inbound transport migration)
- HERMES-04 -- media handlers (``send_image``, ``send_voice``,
  ``send_video``, ``send_document``, ``send_animation``) and
  ``_keep_typing`` heartbeat. HERMES-15 (v3.0 BREAKING) collapsed
  the v2.0 ``send_image`` / ``send_image_file`` split into one
  unified ``send_image(chat_id, resource: str | Path | bytes, ...)``;
  ``send_image_file`` takes the same, for hermes-agent.
- HERMES-05 -- full Chatlytics tool surface via ``ctx.register_tool``

The upstream import block is wrapped in ``try/except ImportError`` so
that ``from chatlytics_hermes import register`` works in environments
without ``hermes-agent`` installed (HERMES-01 acceptance criterion 1).
The ``ChatlyticsAdapter`` class only raises when instantiated without
the runtime dependency present.

Log level convention (HERMES-09)
--------------------------------

This module (and the rest of the plugin) follows a consistent log-level
convention so operators can tune verbosity without re-reading source:

- **DEBUG**: steady-state telemetry; expected transient hiccups; swallowed-by-design
  exceptions on non-critical paths (typing heartbeats, JSON-decode fallbacks,
  ``ctx`` accessor probes).  Off by default in production logging configs.
- **INFO**: lifecycle events (connect, disconnect, webhook server start/stop).
- **WARNING**: operator-actionable degraded states (``_keep_typing`` initial-fire
  failure, dropped reserved-metadata keys, bind errors, HMAC reject, webhook reject,
  ``get_chat_info`` non-200 lookup).
- **ERROR / EXCEPTION**: dispatch failures and teardown failures.

UX-hint paths (notably ``send_typing``) intentionally log at DEBUG even on
transport / non-200 failures: typing is a cosmetic affordance and a flapping
gateway should not flood operator logs with hundreds of WARNING lines.  The
``_keep_typing`` initial-fire WARNING (in ``_keep_typing``) is the canonical
operator-actionable surface for sustained typing-pipeline failure.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import contextvars
import hashlib
import importlib
import inspect
import json
import logging
import mimetypes
import os
import re
import sys
import threading
import time
import uuid
import dataclasses
from collections import OrderedDict, deque
from pathlib import Path
from typing import Any, Deque, Dict, List, Mapping, NamedTuple, Optional, Tuple, Union

import httpx
from aiohttp import web

from ._version import __version__
from .host_names import APPROVAL, CLARIFY, host_attr
from .burst_cap import burst_cap_wait as _burst_cap_wait
from .client import ChatlyticsClient, USER_AGENT
from .diagnostics import (
    check_hermes_agent_version,
    extract_bot_name,
    inbound_warning,
    map_connect_error,
)
from . import inbound as _inbound_module
from .inbound import (
    TURN_BOT_KEY,
    ChatOrder,
    delivery_key,
    envelope_to_body,
    forget_delivery,
    is_duplicate_delivery,
    make_deduplicator,
    make_health_handler,
    make_webhook_handler,
    normalize_payload,
)
from .stream import (
    CLOSE_SLOW_CONSUMER,
    CLOSE_SUPERSEDED,
    HEALTHY_RESET_S,
    DedupeCache,
    StreamOutcome,
    NotTaken,
    mark_not_delivered,
    reconnect_delay,
    run_stream_once,
)
from . import doctor, group_context, host_uses, loaded, memory_strip, pictures, read_scope, rendezvous, unacked
from .lane import Lane
from .log_ids import log_id
from .send_once import SEND_TIMEOUT, VIDEO_TIMEOUT, DeliveryUnknown, post_bubble, post_send
from .trigger_context import FROM_ME, clean_chat_name, with_trigger_context
from .owner import (
    apply_owner_access,
    apply_owner_tagging,
    apply_typed_answer,
    canonical_identity,
    is_owner,
    neutralize_event_text,
    reauthorize_owner_role,
    report_gateway_refusal,
)


# HERMES-V2 (Phase 336): chatlytics v4.0 introduces per-bot bearer tokens
# (``sk_bot_<43-char-base64url>``). The plugin prefers ``CHATLYTICS_BOT_TOKEN``
# over the legacy admin/operator ``CHATLYTICS_API_KEY``. Both share the same
# Bearer header transport — only the token shape differs, so the chatlytics
# gateway can distinguish (``resolveBotFromBearer`` vs ``requirePublicApiAuth``)
# without the plugin needing to know which auth path the gateway picked.
#
# Detection prefix is documented at chatlytics.ai/CLAUDE.md (API Keys table,
# CHATLYTICS_BOT_TOKEN row) — sk_bot_ prefix is the canonical shape.
_BOT_TOKEN_PREFIX: str = "sk_bot_"

# v4.6.0 (MULTIBOT): chat -> bot-connection binding cap. One entry per chat
# the adapter has seen inbound traffic for; bounded LRU so a long-lived
# gateway serving many chats cannot grow memory without limit. Sized to match
# _LAST_MESSAGE_MEMO_MAX's order of magnitude — an evicted binding falls back
# to the PRIMARY bot, which is exactly the pre-v4.6.0 behavior.
_CHAT_BOT_BINDING_MAX: int = 512

# v4.1.5 (telegram-style onboarding): when NO bot token is configured the
# adapter loads in a degraded "no-credential" state instead of hard-failing
# at gateway boot. Every agent-callable DATA tool returns this relayable
# get-a-token prompt so the user is guided to provision a token on first use.
# DO NOT mention BotDaddy — that onboarding route is not live yet.
NO_TOKEN_PROMPT = (
    "⚠️ Chatlytics needs a bot token before it can send or read WhatsApp.\n\n"
    "No CHATLYTICS_BOT_TOKEN is configured yet. Get one (it looks like `sk_bot_…`) either way:\n"
    "  • Web UI — sign in at https://app.chatlytics.ai → Bots → Create Bot, then copy the token (shown only once).\n"
    "  • CLI — `chatlytics bots create --session <your-session-id> --name <bot-name>` (needs an admin API key).\n\n"
    "Then set CHATLYTICS_BOT_TOKEN in your gateway profile config/.env (or run `hermes config`) and restart the gateway."
)

# v4.3.0 (chatlytics v5.4 P6): capability advertisement. The stream's
# ``ready`` frame carries ``caps: ["control"]`` so the chatlytics server knows
# this gateway understands control envelopes (``kind == "control"`` — /new
# /stop /retry conversation commands typed by WhatsApp users). DO NOT remove
# it — without it the server silently withholds control envelopes and
# conversation commands no-op.
_STREAM_CAPS: str = "control"

# v5.0.0 (bot stream, chatlytics#793): the accepted ``transport`` values for
# pull mode. Both mean the stream: the server retired long-poll
# (omernesh/chatlytics.ai#1821).
_TRANSPORTS: frozenset = frozenset({"auto", "stream"})
# Server with no stream route (404/426): retry cadence.
_STREAM_FORCED_RETRY_S: float = 60.0
# A bot whose token the stream rejected (4401/4403 or HTTP 401/403) is
# stopped; it retries this rarely (a rotated token needs a config update).
_STREAM_AUTH_RETRY_S: float = 300.0
# chatlytics-hermes#41: a stream that stays down is an ERROR after this long, repeated this often. Before,
# a lasting outage was one WARNING and then only DEBUG lines, so nobody saw it until a manual check.
_STREAM_DOWN_ALERT_S: float = 300.0
_STREAM_DOWN_REPEAT_S: float = 3600.0
# chatlytics-hermes#41: the stream can be open while the bot's WhatsApp connection is down, and then nothing
# arrives either. Checked this often; two checks in a row must agree, so a server restart is no alert.
_SESSION_CHECK_S: float = 300.0
_SESSION_DOWN: frozenset = frozenset({"STOPPED", "FAILED", "PAIRING"})

# v4.3.0: control-envelope action set (chatlytics v5.4 wire contract).
# ``kind=="control"`` envelopes carry one of these in ``action``; anything
# else is logged once and IGNORED (forward-compat — a newer server may emit
# actions this plugin predates, and they must NEVER be dispatched as
# message text to the agent).
#
# v4.5.1 (review-d3 X20): the action set is now DERIVED from this handler
# map, and ``_handle_control_envelope`` dispatches through it — adding a new
# control action means adding exactly one entry here (the frozenset and the
# dispatch can no longer drift apart).
_CONTROL_ACTION_HANDLERS: Dict[str, str] = {
    "new_conversation": "_control_new_conversation",
    "stop": "_control_stop",
    "retry_last": "_control_retry_last",
    # v4.5.0 (chatlytics v5.4 P8): ``question_resolved`` joined the set —
    # the owner's /approve /deny /answer reply to an owner-DM question
    # rides the SAME control cap (``caps=control``); no new capability
    # token is advertised for it.
    "question_resolved": "_control_question_resolved",
}
_CONTROL_ACTIONS: frozenset = frozenset(_CONTROL_ACTION_HANDLERS)

# v4.3.0: bounded per-chat last-message memo for ``retry_last``. Keyed by
# entity_jid, value = the last NORMAL message envelope dispatched for that
# chat (the full envelope dict is the minimal re-dispatch unit — it feeds
# straight back through _dispatch_envelope). LRU-evicted past this cap.
_LAST_MESSAGE_MEMO_MAX: int = 128

# v4.3.0: cap on the warn-once dedup set for unknown envelope kinds /
# control actions, so a misbehaving server emitting unbounded distinct
# unknown values cannot grow adapter memory without limit.
_UNKNOWN_CONTROL_WARN_CAP: int = 64

# v4.4.0 (chatlytics v5.4 P7): progress-bubble edit-in-place bounds.
# ``_progress_bubbles`` maps chat_id -> (waha message id, monotonic ts) for
# the ONE un-consumed "working…" bubble per chat. LRU-evicted past the cap;
# entries older than the TTL are treated as stale (the turn they belonged to
# is long gone — editing a 10-minute-old bubble into a fresh reply would be
# confusing, so the reply falls back to a plain send). v4.7.3: turn-boundary
# drops in ``_keep_typing`` (start + end) mean a bubble can never survive to
# a later turn — the TTL remains only as a hard bound for the send-time pop.
_PROGRESS_BUBBLE_MAX: int = 100
_PROGRESS_BUBBLE_TTL_S: float = 600.0
# How long the end of a turn waits for the id of a bubble that is still being sent.
_LATE_BUBBLE_WAIT_S = 5.0

# v4.5.1 (review-d3 X20): default threshold (seconds) before the ONE
# "working…" progress bubble fires. Was a magic 8.0 inline in __init__.
_STATUS_BUBBLE_AFTER_DEFAULT_S: float = 8.0

# v4.5.0 (chatlytics v5.4 P8): pending owner-DM question registry bounds.
# ``_pending_questions`` maps request_id -> {kind, session_key, clarify_id,
# future, chat_id, created} for every question POSTed to
# ``/api/v1/bot/questions`` that has not yet seen its ``question_resolved``
# control envelope. FIFO-evicted past the cap (WARNING — an evicted
# approval/clarify can no longer be resolved by the owner's reply and will
# time out gateway-side, fail-closed). Entries older than the TTL are
# pruned on insert — the server-side question TTL tops out at 86400 s but
# the gateway-side approval/clarify waits time out far sooner (default
# 600 s), so a 2 h-old registry entry is unresolvable dead weight.
_PENDING_QUESTIONS_MAX: int = 64
_PENDING_QUESTION_TTL_S: float = 7200.0

# Questions that were open when an adapter was closed. hermes-agent 1.x replaces the adapter in the running gateway when
# the plugin is updated, but the agent goes on waiting for the answer. DO NOT drop them there: the owner's /approve then
# ran nothing, and the agent stayed blocked. Ids are random, so all bots of the process share this.
# In memory, not in the plugin's data folder: a question can't outlive the process, because the agent that waits for it
# doesn't. It works because the host's reload drops ``hermes_plugins.chatlytics`` from ``sys.modules``, but not this
# package. test_a_reload_by_the_host_keeps_open_questions fails when that changes.
_LEFT_QUESTIONS: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()

# The chatlytics server refuses a question whose ``text`` is longer than this,
# counted as JavaScript does: an emoji is 2 (``ANSWER_MAX_LEN`` there).
_QUESTION_TEXT_MAX: int = 2000

# The server puts "Reply /approve <id> ..." below the question. A new message or one that quotes the
# question both do, from server 6.381.5 on (#139).
_ANSWER_HINT: str = "\n\nSend the answer below, with the id."

# What a long description keeps when it and the command don't fit together.
_QUESTION_DESCRIPTION_MAX: int = 500

# v4.5.1 (review-d3 X15): question-POST outcome discriminants returned by
# _post_question. CREATED also covers 409 ``duplicate_request_id`` (the
# question already exists server-side and WILL resolve/expire normally —
# keep waiting). UNKNOWN means the POST's fate is unknowable (transport
# error / unexpected raise) — the question MAY have been delivered, so the
# pending-registry entry is KEPT and the caller's wait timeout / registry
# TTL cleans up. FAILED is a definitive server rejection — pop the entry.
_QPOST_CREATED: str = "created"
_QPOST_UNKNOWN: str = "unknown"
_QPOST_FAILED: str = "failed"

# v4.5.1 (review-d3 X15): the hermes runner's gateway-side approval/clarify
# wait defaults to 600 s (gateway run.py exec-approval + clarify timeouts).
# send_exec_approval / send_clarify pass ``ttl_s = wait + 60`` so the
# server-side question outlives the gateway wait by a small margin instead
# of defaulting to the server's much longer TTL (dead questions linger in
# the owner DM long after the wait has fail-closed).
_GATEWAY_QUESTION_WAIT_S: float = 600.0

# Server-side ttl_s validation bounds (chatlytics v5.4 P8 wire contract:
# ``ttl_s?: int 60..86400``). _question_ttl_s clamps into this range.
_QUESTION_TTL_MIN_S: int = 60
_QUESTION_TTL_MAX_S: int = 86400


def _question_ttl_s(wait_s: float) -> int:
    """ttl_s aligned to the caller's wait (wait + 60 s), server-clamped."""
    return max(_QUESTION_TTL_MIN_S, min(_QUESTION_TTL_MAX_S, int(wait_s + 60.0)))

# v4.2.0 (P3 survivability): unmissable load-failure prefix. EVERY partial
# load failure (missing token, unreachable base_url, register() raise) logs
# one ERROR line starting with this string, so an operator grepping the
# gateway log for the "2 platforms instead of 3 / bot silent for days"
# symptom finds the reason + fix in one hit. Keep the prefix stable — it is
# a documented grep target (README "Self-check" section).
_LOAD_FAIL_PREFIX: str = "CHATLYTICS PLUGIN FAILED TO LOAD:"

# Plugin version for log lines. From ``_version``, not ``chatlytics_hermes.__init__``, which imports
# this module (circular).
_PLUGIN_VERSION: str = __version__


def _coerce_flag(value: Any, default: bool) -> bool:
    """Defensively coerce an env-var / extra-block value to a bool.

    v4.4.0 (P7): config-knob parsing for ``status_edit_in_place``. Accepts
    the usual textual spellings; anything unrecognized (including ``None``)
    falls back to ``default`` — a typo'd env var must never flip a
    default-ON feature into a surprising state, and must never raise at
    adapter ``__init__`` (gateway boot path).
    """
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off"):
        return False
    return default


def _token_fingerprint(token: str, length: int = 8) -> str:
    """8-char SHA256 fingerprint of an auth token for safe log lines.

    INV-02 (chatlytics v4.0 invariant — token plaintext discipline): bot
    tokens MUST NEVER appear in logs. This helper produces the same 8-char
    fingerprint shape that the chatlytics-side ``tokenFingerprint`` helper
    emits, so an operator grepping logs across plugin + gateway sees
    matching fingerprints for the same token.
    """
    if not token:
        return "<empty>"
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:length]


# Chatlytics ``mediaType`` field uses platform-specific tokens that do
# not always match the BasePlatformAdapter handler name.  Keeping this
# table near the handlers documents the mapping in one place:
#
#   voice  -> "voice"  (NOT "audio" -- voice bubbles vs media-player audio)
#   document -> "file" (Chatlytics gateway calls all generic uploads files)
#   animation -> "video" (gif/mp4 animations are delivered as inline video)
_MEDIA_TYPE_MAP: Dict[str, str] = {
    "image": "image",
    "voice": "voice",
    "video": "video",
    "document": "file",
    "animation": "video",
    "image_file": "image",
}

# Media-send fix: the chatlytics gateway has NO ``/api/v1/send-media`` or
# ``/api/v1/upload`` route. The ONLY send endpoint is ``POST /api/v1/send``,
# which routes by a top-level ``type`` field through ``SEND_TYPE_TO_PATH``
# (src/proxy-send-handler.ts: text→/api/sendText, image→/api/sendImage,
# video→/api/sendVideo, file→/api/sendFile) and forwards the rest of the body
# verbatim to WAHA. WAHA carries the media in a ``file`` field (src/send.ts
# buildFilePayload: {url, mimetype?, filename?} for a remote URL, or
# {data(base64), mimetype, filename} for inlined bytes) and the optional
# ``caption``. This map turns the adapter's internal ``media_kind`` into the
# ``type`` value /api/v1/send accepts. ``type`` only supports
# {text,image,video,file}; voice (a true push-to-talk bubble) is NOT reachable
# through proxy-send, so it degrades to ``file`` (best available — the audio
# still delivers as a downloadable attachment) and animation rides ``video``.
_HEBREW_RE = re.compile(r"[\u0590-\u05FF]")


def _rtl_align(text: str) -> str:
    """Prepend an RLM (U+200F) so Hebrew-bearing texts render RTL-aligned.

    Owner directive (2026-09-23): Hebrew replies must ALWAYS be right-aligned
    in WhatsApp. The invisible Right-to-Left Mark forces the paragraph
    direction to RTL even when the text leads with Latin/digits/emoji that
    would otherwise resolve the paragraph LTR. English-only texts are
    untouched; already-prefixed texts are not double-marked.
    """
    if text and _HEBREW_RE.search(text) and not text.startswith("\u200f"):
        return "\u200f" + text
    return text


def _cut_units(text: str, limit: int) -> str:
    """``text``, or as much of it as fits in ``limit`` UTF-16 units, ending in "…"."""
    raw = text.encode("utf-16-le", "surrogatepass")
    if len(raw) <= limit * 2:
        return text
    return raw[: (limit - 1) * 2].decode("utf-16-le", "ignore") + "…"


def _with_answer_hint(text: str) -> str:
    """``text`` (already aligned) and how to answer; without the hint if the server's limit has no room for both."""
    full = text + _ANSWER_HINT
    return full if _cut_units(full, _QUESTION_TEXT_MAX) == full else text


def _approval_text(description: str, command: str) -> str:
    """An approval question's text: the whole command wherever the server's limit allows it."""
    # _rtl_align may put one mark in front, and _with_answer_hint adds the hint.
    limit = _QUESTION_TEXT_MAX - 1 - len(_ANSWER_HINT)
    text = f"{description}:\n{command}"
    if _cut_units(text, limit) == text:
        return text
    return _cut_units(f"{_cut_units(description, _QUESTION_DESCRIPTION_MAX)}:\n{command}", limit)


_MEDIA_KIND_TO_SEND_TYPE: Dict[str, str] = {
    "image": "image",
    "image_file": "image",
    "video": "video",
    "animation": "video",
    "document": "file",
    # v4.6.1 (2026-09-03): voice now routes as type=voice -> /api/sendVoice.
    # The server has supported it since chatlytics Phase 168 and defaults
    # convert=true (v6.132.x), so any source audio becomes a real push-to-talk
    # bubble. The old voice->file downgrade made agent voice notes arrive as
    # downloadable attachments (measured 2026-09-03); the stale rationale in
    # the block comment above is OBSOLETE for voice.
    "voice": "voice",
}

# Media sends route through WAHA, which TRANSCODES video/animation (ffmpeg,
# convert:true) before sending — far slower than image/file. The chatlytics
# server waits up to ~120s for that transcode, so the client read timeout MUST
# exceed it or every video/animation send trips an httpx ReadTimeout (surfaced
# as "send transport error") while images (no transcode) succeed instantly.
# Non-video media still gets a generous window for large base64 uploads. The
# client-level default (~30s) was the root cause of send_animation/send_video
# failing on every URL.
_MEDIA_VIDEO_TIMEOUT: httpx.Timeout = VIDEO_TIMEOUT
_MEDIA_DEFAULT_TIMEOUT: httpx.Timeout = SEND_TIMEOUT


def _guess_content_type(filename: Optional[str]) -> str:
    """Best-effort MIME guess for upload payloads."""
    if not filename:
        return "application/octet-stream"
    guess, _ = mimetypes.guess_type(filename)
    return guess or "application/octet-stream"


def _url_file_field(
    url: str, filename: Optional[str] = None, content_type: Optional[str] = None
) -> Dict[str, str]:
    """The ``/api/v1/send`` ``file`` field for a remote URL: WAHA fetches it.

    mimetype/filename are added when derivable so WAHA renders proper media instead of a generic
    attachment. Shared by the adapter's media sends and ``chatlytics_dispatch``'s media verbs.
    """
    field: Dict[str, str] = {"url": url}
    base = os.path.basename(url.split("?", 1)[0])
    mime = content_type or _guess_content_type(filename or base)
    if mime and mime != "application/octet-stream":
        field["mimetype"] = mime
    derived_name = filename or base or None
    if derived_name:
        field["filename"] = derived_name
    return field


# A local file goes inside the JSON body of /api/v1/send as base64, and the server takes 1 MiB for the whole body.
# The server's own number (chatlytics.ai src/media-limits.ts, inline_file_max_bytes). A larger one is uploaded first, if the server takes uploads.
INLINE_FILE_MAX_BYTES = 1024 * 1024 * 3 // 4 - 4096
# That leaves about 5 KB for the caption and the rest, so a long caption can still go over. 1 KB is kept spare.
_BODY_MAX_BYTES = 1024 * 1024 - 1024
_UPLOAD_WAIT_MAX_S = 30.0
_TOOL_TIMEOUT_S = 420.0  # hermes-agent's default for one tool call
_FILE_NAME_MAX = 200  # the server's limit
_BODY_TOO_LARGE = (
    "Too large: the file and its caption are too long together. Nothing was sent. "
    "Send the caption as a separate message, or make the file smaller."
)


def _json_size(body: Dict[str, Any]) -> int:
    """Bytes of ``body`` as httpx sends it."""
    return len(json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8", "replace"))


def _is_speech(audio: Any, is_voice: Optional[bool]) -> bool:
    """Whether audio from hermes-agent is speech. ``is_voice`` is its own mark, which 0.14 doesn't pass on."""
    if is_voice or isinstance(audio, (bytes, bytearray)):
        return True
    path = str(audio or "").split("?", 1)[0]
    # Its speech tool names a file tts_<time>, and marks it only on platforms that need Opus. This one doesn't:
    # the server converts.
    if os.path.basename(path).startswith("tts_"):
        return True
    return is_voice is None and path.lower().endswith((".ogg", ".opus"))


def _shown_size(size: int) -> str:
    return f"{size / 1024 / 1024:.1f} MB" if size >= 1024 * 1024 else f"{-(-size // 1024)} KB"


class _Shown(NamedTuple):
    """How the chat hears about a file: hermes-agent's word for its kind, and its name in the chat."""

    host_kind: str
    name: str


def _shown_file(kind: str, resource: Any) -> _Shown:
    english, host_kind = {
        "voice": ("a voice message", "audio"), "image": ("a picture", "image"), "document": ("a file", "file"),
    }.get(kind, ("a video", "video"))
    # A link's own name can be long or hold a key, so only a local file is named.
    if kind != "voice" and not isinstance(resource, (bytes, bytearray)) and not _is_link(resource):
        return _Shown(host_kind, "`" + re.sub(r"[`\s]+", " ", os.path.basename(str(resource))) + "`")
    if _host_speaks_english():
        return _Shown(host_kind, english)
    return _Shown(host_kind, _host_text("media_kind." + host_kind) or "\U0001f4ce")


def _unclear_line(file: _Shown) -> str:
    return f"I'm not sure that {file.name} arrived." if _host_speaks_english() else f"\u2753 {file.name}"


def _lost_line(file: _Shown) -> str:
    return f"I couldn't send {file.name}." if _host_speaks_english() else file.name


def _too_big_line(file: _Shown, answer: Any) -> Optional[str]:
    """What to tell the chat about a file over a size limit, ``None`` if ``answer`` is another failure.

    ``answer`` is the server's refusal, or ``FileTooLarge.answer``, which has the same shape.
    """
    if not isinstance(answer, dict) or answer.get("error") != "media_too_large":
        return None
    size, limit = (_shown_size(n) if isinstance(n, int) else "" for n in (answer.get("file_bytes"), answer.get("limit_bytes")))
    if not _host_speaks_english():
        # Only what needs no words: hermes-agent's own sentence goes before it.
        return f"{file.name}: " + (f"{size} > {limit}".strip() if limit else "> ?")
    if not limit:
        return f"I couldn't send {file.name}: it's too big."
    if not size:
        return f"I couldn't send {file.name}: it's bigger than {limit}, the most I can send."
    return f"I couldn't send {file.name}: it's {size}, and the most I can send is {limit}."


def _host_speaks_english() -> bool:
    try:
        from agent.i18n import get_language

        return str(get_language()).lower().startswith("en")
    except Exception:  # noqa: BLE001 -- a host without a language setting
        return True


def _host_text(key: str, **values: str) -> str:
    """hermes-agent's own words in its language, empty if it has none for ``key`` (0.14 doesn't)."""
    try:
        from agent.i18n import t

        text = str(t("gateway.notify." + key, **values))
    except Exception:  # noqa: BLE001 -- the notice goes out without them
        return ""
    return "" if text.startswith("gateway.notify.") else text


def _is_link(resource: Any) -> bool:
    return isinstance(resource, str) and resource.startswith(("http://", "https://"))


# While a batch of pictures is sent: the lines about those too big, for one notice instead of one each.
# By whether the file may have arrived; ``None`` holds failures that hermes-agent tells about itself.
_batch_lines: "contextvars.ContextVar[Optional[Dict[Optional[bool], List[Tuple[str, str]]]]]" = contextvars.ContextVar(
    "chatlytics_batch_lines", default=None)


class FileTooLarge(ValueError):
    """A local file the server would refuse. The message is for the agent: DO NOT tell it to put the file online."""

    def __init__(self, size: int, limit: int = INLINE_FILE_MAX_BYTES) -> None:
        self.size = size
        self.answer = {"error": "media_too_large", "file_bytes": size, "limit_bytes": limit}
        # With uploads, a link has the same limit.
        link = " or, only if it is already online, send its link instead" if limit == INLINE_FILE_MAX_BYTES else ""
        shown = f"{limit // 1024} KB" if limit < 1024 * 1024 else _shown_size(limit)
        super().__init__(
            f"File too large: it is {_shown_size(size)}, and a local file can be at most {shown}. "
            f"Nothing was sent. Make it smaller{link}."
        )


def _json_answer(response: httpx.Response) -> Dict[str, Any]:
    try:
        answer = response.json()
    except Exception:  # noqa: BLE001 -- a proxy's error page
        return {}
    return answer if isinstance(answer, dict) else {}


def _tool_times() -> Tuple[float, float]:
    """Seconds a tool call may take for a file: until the upload must be done, and in all.

    hermes-agent gives a tool call up (420 s by default) while it runs on. The agent then sees a timeout, may send the
    file again, and it arrives twice. So the plugin answers first. The server allows an upload 285 s.
    """
    limits: List[float] = []
    try:
        from agent import tool_executor

        for name in ("_resolve_sequential_tool_timeout", "_resolve_concurrent_tool_timeout"):
            limits.append(float(getattr(tool_executor, name)() or 0))
    except Exception:  # noqa: BLE001 -- hermes-agent 0.14 has no such limit
        pass
    total = 0.85 * min([limit for limit in limits if limit > 0], default=_TOOL_TIMEOUT_S)
    return total * 0.8, total


async def _until(end: Optional[float], work: Any) -> Any:
    """Await ``work``, but not beyond ``end`` (``time.monotonic()``): then ``asyncio.TimeoutError``."""
    return await (work if end is None else asyncio.wait_for(work, max(end - time.monotonic(), 0.0)))


def _busy_wait(response: httpx.Response) -> Optional[float]:
    """Seconds the server wants before the next upload. ``None`` if that is too long to hold up the turn."""
    answer = _json_answer(response)
    try:
        wait = float(answer.get("retry_after_ms") or answer.get("retryAfterMs") or 0) / 1000
        wait = wait or float(response.headers.get("Retry-After") or 5)
    except (TypeError, ValueError):
        wait = 5.0
    return max(wait, 0.0) if wait <= _UPLOAD_WAIT_MAX_S else None


def _upload_limit(me: httpx.Response, send_type: str) -> Optional[int]:
    """The largest upload for ``send_type``, by ``GET /api/v1/bot/me``. ``None`` if the server takes none."""
    found: Any = _json_answer(me)
    for key in ("limits", "upload", "max_bytes", send_type):
        found = found.get(key) if isinstance(found, dict) else None
    return found if isinstance(found, int) and not isinstance(found, bool) and found > 0 else None


def _read_inline_file(path: str) -> Tuple[bytes, str]:
    """The file's bytes and name. Never reads more than the server takes; for ``asyncio.to_thread``."""
    with open(path, "rb") as fh:
        content = fh.read(INLINE_FILE_MAX_BYTES + 1)
        if len(content) > INLINE_FILE_MAX_BYTES:
            raise FileTooLarge(max(os.fstat(fh.fileno()).st_size, len(content)))
    return content, os.path.basename(path) or "upload.bin"


# HERMES-10 (03-LOW-01 + PR-MED-01): webhook_path validation at __init__.
# C0 + DEL control range; rejected so adapters fail fast on copy-paste glitches
# and possible injection attempts. Module-level constant so the validator and
# its tests share one source of truth.
_CONTROL_CHARS: str = "".join(chr(i) for i in range(32)) + "\x7f"


# HERMES-18 (closes v2.1 Phase 9 INFO-02): module-level constant for the
# reserved top-level keys of the /api/v1/send request body. ``send()``
# assigns these keys unconditionally (chatId/text) or conditionally
# (accountId/replyTo) above the metadata-merge block and must NOT let a
# caller-passed metadata kwarg shadow them. Lifting the set here ensures
# a future contributor who adds a new top-level body field updates the
# reserved-key check in lockstep instead of silently regressing the
# 02-LOW-01 WARNING contract.
# v4.4.0 (P7): ``edit_message_id`` and ``progress`` joined the reserved set —
# they are server-interpreted /api/v1/send body fields (progress-bubble
# edit-in-place) that the adapter assigns itself; caller metadata must not
# be able to inject them.
_RESERVED_BODY_KEYS: frozenset = frozenset(
    {"chatId", "text", "accountId", "replyTo", "session", "edit_message_id", "progress", "request_id"}
)


def _validate_webhook_path(path: Any) -> None:
    """Validate ``webhook_path`` at adapter ``__init__``.

    Raises :class:`ValueError` with a clear message identifying the
    offending value and the rule violated. Closes:

    - **03-LOW-01** — v2.0 audit: ``webhook_path`` was not validated; a
      missing leading slash silently sent the aiohttp router into a
      route shape it does not honor (``add_post("webhook", ...)``
      registers ``/webhook`` on some aiohttp versions and raises on
      others — non-portable).
    - **PR-review MED-01** — route collision when
      ``CHATLYTICS_WEBHOOK_PATH=/health``. The embedded webhook server
      registers ``GET /health`` for liveness; allowing
      ``POST /health`` to be the inbound webhook path means a curl
      probe and a real inbound delivery share a URL, which silently
      mixes traffic and confuses operators.

    Rules (any violation raises):

    1. Path is a non-empty string AND has no leading/trailing
       whitespace (operators copy-paste paths with stray newlines or
       spaces often enough that silently accepting them defeats the
       validator's fail-fast contract — aiohttp's ``UrlDispatcher``
       does NOT strip route paths, so ``"  /webhook  "`` would either
       404 silently or raise during route compilation depending on
       aiohttp version).
    2. Starts with ``/``.
    3. No C0 or DEL control characters.
    4. No ``..`` segments (path-traversal smell).
    5. No ``?`` or ``#`` (URL queries/fragments belong to the client
       request, not the route registration).
    6. Not equal to ``/health`` (reserved for the health endpoint).

    Fail-fast at ``__init__`` matches Hermes conventions; the adapter
    deliberately does NOT silently rewrite the path. Operators see the
    error immediately at gateway start and can correct config.
    """
    if not isinstance(path, str):
        raise ValueError(
            "CHATLYTICS_WEBHOOK_PATH must be a string; got "
            f"{type(path).__name__}"
        )
    if not path:
        raise ValueError(
            "CHATLYTICS_WEBHOOK_PATH must be a non-empty string"
        )
    # WARNING-01 fix (10-REVIEW): reject whitespace-padded inputs
    # explicitly. Previously the validator stripped before checking and
    # passed inputs like "  /webhook  " through with whitespace intact,
    # which then broke aiohttp route registration silently.
    if path != path.strip():
        raise ValueError(
            "CHATLYTICS_WEBHOOK_PATH must not have leading or trailing "
            f"whitespace; got {path[:80]!r}"
        )
    if not path.strip():
        # Defensive (path was all-whitespace) -- caught by the previous
        # equality check, but kept for symmetry with the original.
        raise ValueError(
            "CHATLYTICS_WEBHOOK_PATH must be a non-empty string"
        )
    if not path.startswith("/"):
        raise ValueError(
            "CHATLYTICS_WEBHOOK_PATH must start with '/'; got "
            f"{path[:80]!r}"
        )
    if any(c in _CONTROL_CHARS for c in path):
        raise ValueError(
            "CHATLYTICS_WEBHOOK_PATH must not contain control characters; "
            f"got {path[:80]!r}"
        )
    if ".." in path:
        raise ValueError(
            "CHATLYTICS_WEBHOOK_PATH must not contain '..' segments; "
            f"got {path[:80]!r}"
        )
    if "?" in path or "#" in path:
        raise ValueError(
            "CHATLYTICS_WEBHOOK_PATH must not contain '?' or '#'; "
            f"got {path[:80]!r}"
        )
    if path == "/health":
        raise ValueError(
            "CHATLYTICS_WEBHOOK_PATH cannot be '/health' (reserved for the "
            "health endpoint route registered by the embedded webhook server)"
        )


def _coerce_success_payload(
    status_code: int,
    payload: Any,
) -> Tuple[bool, Optional[str]]:
    """Single source of truth for Chatlytics gateway response success derivation.

    Returns ``(success, error_msg)`` where ``error_msg`` is non-None
    only when ``success`` is False.

    Coercion rules (resolves MD-01 from the v2.0 milestone code review):

    - HTTP 4xx/5xx -> ``(False, payload.error or "HTTP {status}")``
    - HTTP 207 + ``partial`` -> ``(False, <what arrived>)``: a long message was cut off (issue #1)
    - HTTP 2xx + ``payload.get("success") is False`` ->
      ``(False, payload.error or "gateway reported success=false")``
    - HTTP 2xx + ``payload.success`` truthy/absent / non-dict payload ->
      ``(True, None)``

    Used by :meth:`ChatlyticsAdapter._make_send_result`,
    :func:`_standalone_send`, and the tool-layer ``_post``/``_get``
    helpers (via :mod:`chatlytics_hermes.tools`) so all three sites
    agree on the contract.  Eliminates the 200+``success:false``
    divergence flagged in the milestone code review (MD-01).
    """
    if status_code >= 400:
        err = (
            payload.get("error") if isinstance(payload, dict) else None
        ) or f"HTTP {status_code}"
        # The server's advice for a body over its limit (code payload_too_large) and for a chat the bot isn't paired
        # with: the error alone doesn't say what to do.
        hint = payload.get("hint") if isinstance(payload, dict) and (status_code == 413 or err == "bot_unpaired") else None
        return False, f"{err}. {hint}" if isinstance(hint, str) and hint else err
    if isinstance(payload, dict) and status_code == 207 and payload.get("partial"):
        if payload.get("unconfirmed_chunk"):  # From server 6.388.0: this part timed out (chatlytics#2415).
            return False, (
                f"only {payload.get('chunks_sent', 'some')} of {payload.get('chunks', 'several')} parts of this message "
                f"were confirmed, and part {payload['unconfirmed_chunk']} may have arrived too. Do not send the whole "
                "message again. That part is the first text in remaining_chunks, if it is there: check the chat, and "
                "leave it out if it arrived. The parts after it were not sent"
            )
        return False, (
            f"only {payload.get('chunks_sent', 'some')} of {payload.get('chunks', 'several')} parts of this message "
            "were delivered. Do not send the whole message again: send only the text in remaining_chunks, if it is there"
        )
    if isinstance(payload, dict) and payload.get("success") is False:
        err = payload.get("error") or "gateway reported success=false"
        return False, err
    return True, None


# How often the rest of a cut-off reply is tried.
_PARTIAL_ROUNDS = 3
# A request is at most 1 MB, so this is also the limit for the memory they take.
_QUEUED_FILES_PER_CHAT = 30
_QUEUED_FILES_MAX = 60
_QUEUED_FILE_MAX_S = 1800.0


_Resource = Union[str, Path, bytes, bytearray]


class _Lane(NamedTuple):
    """The files that wait behind each other. DO NOT leave ``client`` out: two bots can share a chat, and each
    file must leave with the token of the bot it was made for."""

    chat_id: str
    client: Any
    summon_key: Optional[str]
    voice: bool  # an answer, so it doesn't wait behind files


class _Upload(NamedTuple):
    """What it takes to upload a file, and to do it again when the server no longer has it."""

    send_type: str
    resource: Any
    filename: Optional[str]
    content_type: Optional[str]
    too_large: Optional["FileTooLarge"]  # None when only the caption makes the request too long


@dataclasses.dataclass
class _QueuedFile:
    """A file the burst cap refused. It holds the whole request: hermes-agent may delete the file right away."""

    body: Dict[str, Any]
    shown: _Shown
    metadata: Optional[Dict[str, Any]]
    timeout: Any
    until: float
    upload: Optional[_Upload] = None


@dataclasses.dataclass
class _Queue:
    files: "Deque[_QueuedFile]"
    sender: "asyncio.Task[None]"


def _transport_failure(exc: httpx.RequestError) -> "SendResult":
    """The result of a send that got no answer. Only one that never left may be sent again (issue #2)."""
    if isinstance(exc, DeliveryUnknown):
        logger.warning("%s", exc)
        return SendResult(success=False, error=str(exc), raw_response={"delivery_uncertain": True}, retryable=False)
    return SendResult(
        success=False, error=f"Transport error ({type(exc).__name__}): {str(exc) or 'no detail'}", retryable=True
    )


# chatlytics#451: default media + follow-up text coalescing window.
_DEFAULT_MEDIA_COALESCE_MS = 1500
# chatlytics-hermes#65: default quiet time before a text turn starts, and the longest a run of
# quick texts is collected.
_DEFAULT_TEXT_COALESCE_MS = 800
_TEXT_BURST_MAX_S = 5.0


def _int_setting(env_name: str, extra: Dict[str, Any], key: str, default: int, most: int) -> int:
    """0 to ``most``, from the environment, else ``extra``; a bad value gives the default."""
    raw = _host_secret(env_name)
    if raw is None or not raw.strip():
        raw = extra.get(key)
    try:
        value = default if raw is None or str(raw).strip() == "" else int(str(raw).strip())
    except (TypeError, ValueError):
        logger.warning("%s=%r is not an integer; using %d", key, raw, default)
        value = default
    return max(0, min(value, most))


def _coalesce_window_s(env_name: str, extra: Dict[str, Any], key: str, default_ms: int, max_ms: int) -> float:
    """A hold window in seconds. See :func:`_int_setting`."""
    return _int_setting(env_name, extra, key, default_ms, max_ms) / 1000.0


_SAY_TIMEOUT_S = 10.0
_APPROVAL_TOO_LATE = (
    "⚠️ Nothing was approved. The request you answered is no longer open, or I can't tell it from another one. "
    "If it is still needed, ask me again."
)
_ANSWER_TOO_LATE = "⚠️ Your answer didn't reach me: that question is no longer open. If it still matters, ask me again."


class _Held(NamedTuple):
    """An event waiting for a follow-up."""

    event: Any
    timer: "asyncio.Task[None]"
    env: Dict[str, Any]
    since: float
    taken: List["asyncio.Future[None]"]  # done once the host has it: only then is it acknowledged


def _mark_taken(taken: List["asyncio.Future[None]"]) -> None:
    for future in taken:
        if not future.done():
            future.set_result(None)


def _merge_texts(first: Any, second: Any) -> Any:
    """``first`` with the text of the message that followed it (chatlytics-hermes#65)."""
    import dataclasses

    a = getattr(first, "text", "") or ""
    b = getattr(second, "text", "") or ""
    # Both carry the same "[sender id] " / "[owner reply] " tags; keep one.
    tags = _LEADING_TAGS.match(a)
    if tags and b.startswith(tags.group(0)):
        b = b[len(tags.group(0)):]
    changes: Dict[str, Any] = {"text": f"{a}\n{b}" if a and b else (a or b)}
    rendezvous.join_contexts(changes, first, second)
    try:
        return dataclasses.replace(first, **changes)
    except Exception:  # noqa: BLE001 -- non-dataclass event (harness drift)
        for k, v in changes.items():
            setattr(first, k, v)
        return first


def _merge_text_envs(first: Dict[str, Any], second: Dict[str, Any]) -> Dict[str, Any]:
    """The envelope of :func:`_merge_texts`'s event, as /retry sends it again."""
    pair = (first, second)
    agent = {rendezvous.FIELD: second[rendezvous.FIELD]} if rendezvous.note(second) else {}
    return {
        **agent,
        **first,
        "text": "\n".join(e.get("text") or "" for e in pair),
        "agent_text": "\n".join(e.get("agent_text") or e.get("text") or "" for e in pair),
    }


_PLAINTEXT_GATEWAY_FALLBACK = (
    re.compile(r"^(?:please\s+)?restart\s+(?:the\s+)?(?:hermes\s+)?gateway[.!?\s]*$", re.IGNORECASE),
    re.compile(r"^(?:please\s+)?restart\s+hermes[.!?\s]*$", re.IGNORECASE),
)
_LEADING_TAGS = re.compile(r"^(?:\[[^\]\n]*\] )+")


def _is_command_text(text: Any) -> bool:
    """True for text core treats as a command: ``/...`` or a plaintext gateway phrase."""
    t = text.strip() if isinstance(text, str) else ""
    if not t:
        return False
    if t.startswith("/"):
        return True
    try:
        from gateway.platforms.base import _PLAINTEXT_GATEWAY_RESTART_PATTERNS as pats
    except Exception:  # noqa: BLE001 -- older/other host: use the local copy
        pats = _PLAINTEXT_GATEWAY_FALLBACK
    return any(p.match(t) for p in pats)


def _merge_media_and_text(media_event: Any, text_event: Any) -> Any:
    """One event for a media message and the text that followed it.

    The TEXT's event is the base (it is what the owner is asking for); the
    media's text (the ``[media] ... url=`` fold) is appended below it, and any
    media urls/types are carried over.
    """
    import dataclasses

    t = getattr(text_event, "text", "") or ""
    m = getattr(media_event, "text", "") or ""
    # Both carry the same "[sender id] " / "[owner reply] " tags; keep one.
    tags = _LEADING_TAGS.match(t)
    if tags and m.startswith(tags.group(0)):
        m = m[len(tags.group(0)):]
    changes: Dict[str, Any] = {"text": f"{t}\n{m}" if t and m else (t or m)}
    for field in ("media_urls", "media_types"):
        if hasattr(text_event, field):
            changes[field] = list(getattr(text_event, field) or []) + list(
                getattr(media_event, field, None) or []
            )
    rendezvous.join_contexts(changes, media_event, text_event)
    try:
        return dataclasses.replace(text_event, **changes)
    except Exception:  # noqa: BLE001 -- non-dataclass event (harness drift)
        for k, v in changes.items():
            setattr(text_event, k, v)
        return text_event


# This guard does not only trip when hermes-agent is absent. The trip can be
# transient, e.g. a plugin load racing the host's own imports, and it latches:
# ``ChatlyticsAdapter`` below binds ``object`` as its base, so flipping a flag
# cannot repair it. ``_create_adapter`` re-runs the module instead.
_HERMES_IMPORT_ERROR: Optional[Exception] = None
try:
    from gateway.platforms.base import BasePlatformAdapter, SendResult
    from gateway.config import Platform, PlatformConfig
    from gateway.session import build_session_key

    _HERMES_AVAILABLE = True
except ImportError as _import_exc:  # hermes-agent not installed (e.g. acceptance criterion 1)
    _HERMES_IMPORT_ERROR = _import_exc
    BasePlatformAdapter = object  # type: ignore[assignment, misc]
    SendResult = None  # type: ignore[assignment]
    Platform = None  # type: ignore[assignment]
    PlatformConfig = None  # type: ignore[assignment]
    build_session_key = None  # type: ignore[assignment]

    _HERMES_AVAILABLE = False


logger = logging.getLogger("chatlytics_hermes.adapter")


def _sethome_name(chat: Any) -> str:
    return f"{chat} (/sethome)"


def _note_own_session(conn: Optional["_BotConn"], me: Any) -> None:
    """Record ``session_id`` of a ``GET /api/v1/bot/me`` answer on its connection."""
    session = me.get("session_id") if isinstance(me, dict) else None
    if conn is not None and isinstance(session, str) and session:
        conn.own_session = session
        conn.own_session_confirmed = True


@dataclasses.dataclass
class _SummonTurn:
    """What the adapter keeps about one running summon. The chat's facts are in its read scope."""

    key: str
    chat_id: str
    session: Optional[str]
    conn: Optional["_BotConn"]
    # None when no trustworthy owner id came with the envelope: see _owner_of_summon.
    owner: Optional[str]
    chat_name: Optional[str]
    stopped: bool = False


# Summons of one chat that /stop and /new still try. The hub allows a guest 5 a minute per chat.
_SUMMONS_PER_CHAT_MAX = 16
_ROUTE_EXPIRED = read_scope.ROUTE_EXPIRED
_ROUTE_CLOSED_ERROR = read_scope.SummonRouteClosed.error
_SUMMON_REFUSALS = {cls.error: cls.code for cls in (read_scope.SummonScopeLost, read_scope.SummonTargetUnclear)}


def _same_sender(one: Mapping[str, Any], other: Mapping[str, Any]) -> bool:
    """True when both envelopes name the same WhatsApp user. An id that can't be read matches nobody."""
    who = canonical_identity(one.get("sender_jid"))
    return who is not None and who == canonical_identity(other.get("sender_jid"))


def _runs_as_owner_elsewhere(memo: Mapping[str, Any], extra: Any) -> bool:
    """Would a replay of this DM message run as the owner, in a chat with someone else?

    A summon always does. So does an owner's message in that chat that lacks the summon mark (see
    owner.is_owner_dm). A group's messages have their own check, by sender.
    """
    if memo.get("trigger_source") == FROM_ME:
        return True
    chat = memo.get("entity_jid")
    return memo.get("chat_type") == "dm" and is_owner(memo.get("sender_jid"), "dm", extra, chat) and not is_owner(
        chat, "dm", extra, chat)


def _with_retry_opt_in(memo: Mapping[str, Any], retry: Mapping[str, Any]) -> Dict[str, Any]:
    """The memoized envelope to replay, with the owner's memory opt-in taken from the retry.

    chatlytics#952. DO NOT replay the memo's own flag: the owner may have turned sharing off since that
    message, and a /retry would bring it back. Only the retry's own ``dispatch.owner_memory_sharing``,
    exactly True, turns it on for the replay; anything else replays with it off.
    """
    replay = dict(memo)
    dispatch = dict(memo["dispatch"]) if isinstance(memo.get("dispatch"), Mapping) else {}
    dispatch.pop("owner_memory_sharing", None)
    if read_scope.owner_memory_shared(retry):
        dispatch["owner_memory_sharing"] = True
    if dispatch or "dispatch" in memo:
        replay["dispatch"] = dispatch
    return replay


def _summon_refusal_raw(error: Optional[str]) -> Optional[Dict[str, str]]:
    """``raw_response`` of a send refused here, so the host doesn't retry what can't change."""
    code = _SUMMON_REFUSALS.get(error or "")
    return {"code": code} if code else None


def _hermes_is_absent(exc: Optional[Exception]) -> bool:
    """True when ``exc`` means the host is not there at all, not half imported.

    A plain ``ImportError`` can also carry ``name="gateway"`` ("cannot import
    name 'x' from 'gateway'"), which is a host that exists, hence the type check.
    """
    return isinstance(exc, ModuleNotFoundError) and exc.name == "gateway"


def _log_host_import() -> None:
    """Log each distinct host import failure once per process, and its recovery once (issue #42).

    The host creates the adapter again on every reconnect, and each attempt re-runs the import.
    The last text logged is kept on the process-wide logger, because this module can be reloaded.
    """
    error = _HERMES_IMPORT_ERROR or _inbound_module._HERMES_IMPORT_ERROR
    logged = getattr(logger, "_chatlytics_host_import_error", None)
    if error is None:
        if logged is not None:
            logger.info("importing hermes-agent's modules succeeds now, after the earlier failure.")
            logger._chatlytics_host_import_error = None  # type: ignore[attr-defined]
        return
    text = f"{type(error).__name__}: {error}"
    if _hermes_is_absent(error) or text == logged:
        return
    logger._chatlytics_host_import_error = text  # type: ignore[attr-defined]
    logger.warning(
        "importing hermes-agent's modules failed while the chatlytics plugin "
        "loaded: %s. The import will be retried when the adapter is created.",
        text,
    )


_log_host_import()


class ChatlyticsConnectError(RuntimeError):
    """Raised when the adapter cannot complete its health check on connect."""


class ChatlyticsLookupError(RuntimeError):
    """Raised by :meth:`ChatlyticsAdapter.get_chat_info` on lookup failures.

    Carries a machine-readable ``code`` so the tool-layer wrapper
    (:func:`chatlytics_hermes.tools.chatlytics_get_chat_info`) can
    translate the exception into the v3.0 canonical failure dict
    (``{"success": False, "error": str, "_error": code}``) without
    re-classifying the underlying cause.

    Codes (lowercase snake_case):

    - ``transport_error``  — :class:`httpx.RequestError`
      (network / timeout / DNS / connection-refused).
    - ``auth_error``       — HTTP 401 / 403.
    - ``server_error``     — HTTP 5xx.
    - ``validation_error`` — HTTP 4xx other than 401/403. **404 from
      the gateway for an unknown chatId is `validation_error`** (the
      JID was malformed or unknown — NOT a "chat-not-found legitimate
      empty"; the empty branch is reserved for HTTP 200 + falsy body).
    - ``unknown_error``    — non-JSON body on 2xx, unexpected raise,
      or adapter-not-connected.

    Introduced in HERMES-13 (v3.0 BREAKING). The v2.1 bare-``{}``
    return on lookup errors is gone. See the v3.0 CHANGELOG entry
    "BREAKING — get_chat_info return shape" for migration guidance.
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


# chatlytics-hermes#21: (chat id, fingerprint) of the bot whose message started the turn running in this
# context. Two bots in one group both get a message there, and the later one took over the reply of
# the turn the first had started.
_TURN_BOT: "contextvars.ContextVar[Tuple[Optional[str], Optional[str]]]" = contextvars.ContextVar(
    "chatlytics_turn_bot", default=(None, None)
)
# hermes-agent 1.0.8 runs a session's queued messages in one task and lets the adapter set each one's own
# state (``claim_admission_turn``). An older host can run them in one task without asking, so there the
# bot is left unset and the per-chat map answers, as before #21. DO NOT set it there.
_HOST_CLAIMS_ROWS = "_admission_raw" in getattr(_inbound_module.MessageEvent, "__dataclass_fields__", {})


@contextlib.contextmanager
def _turn_bot_bound(event: Any, raw: Any) -> Any:
    """Everything sent to the event's chat in this block goes through the bot ``raw`` arrived on, if known."""
    if not _HOST_CLAIMS_ROWS:
        yield
        return
    bot = raw.get(TURN_BOT_KEY) if isinstance(raw, dict) else None
    token = _TURN_BOT.set((getattr(getattr(event, "source", None), "chat_id", None), bot))
    try:
        yield
    finally:
        _TURN_BOT.reset(token)


class _BotConn:
    """One authenticated chatlytics bot connection (v4.6.0 — MULTIBOT).

    A single ``chatlytics`` platform instance serves N bots. Each bot owns
    its OWN bearer, its OWN :class:`ChatlyticsClient`, its OWN stream
    cursor, and its OWN backoff/degraded state — so one bot's outage
    (revoked token, dead session, server 500s) cannot take the others down.

    WHY a per-bot client and not one client with a swapped header: the
    reply bearer IS the routing decision. Chatlytics resolves the WhatsApp
    session server-side FROM the bot token (``resolveBotFromBearer`` — bot
    tokens pin the session, see ``_build_send_body``). Replying to a
    message that arrived on bot B using bot A's bearer would egress on the
    WRONG WhatsApp account. Keeping one immutable bearer per client makes
    that mistake unrepresentable rather than merely discouraged.

    ``index`` 0 is ALWAYS the primary bot (``extra.bot_token`` /
    ``CHATLYTICS_BOT_TOKEN``). Its client is the same object as
    ``adapter._client``, so every non-chat-scoped path (health probe, boot
    identity, tools, cron, home-channel sends, uploads) keeps using the
    primary bot exactly as it did before v4.6.0.
    """

    __slots__ = (
        "token",
        "fp",
        "client",
        "label",
        "index",
        "task",
        "cursor",
        "dedupe",
        "transport",
        "transport_since",
        "transport_detail",
        "down_from",
        "down_alerted",
        "own_session",
        "own_session_confirmed",
        "own_session_probe",
        "lane",
    )

    def __init__(self, token: str, index: int) -> None:
        self.token: str = token
        # Fingerprint is the ONLY form of the token that may be logged or
        # reported (chatlytics INV-02). Plaintext never leaves this object.
        self.fp: str = _token_fingerprint(token, 8)
        self.client: Optional[ChatlyticsClient] = None
        self.lane = Lane()
        # Display name from GET /api/v1/bot/me; falls back to the fingerprint
        # until the identity probe resolves it.
        self.label: str = f"bot fp={self.fp}"
        self.index: int = index
        # chatlytics#956: this bot's own WhatsApp session. See _outbound_session.
        self.own_session: Optional[str] = None
        # True once GET /bot/me said so: see ChatlyticsAdapter._note_envelope_session.
        self.own_session_confirmed: bool = False
        self.own_session_probe: Optional["asyncio.Future"] = None
        self.task: Optional["asyncio.Task"] = None
        # v5.0.0 (bot stream): inbound state. The bot resumes from the cursor it
        # acked. The dedupe cache holds stream ``env.id``s (stable across
        # redelivery, failover and token rotation) and survives reconnects.
        self.cursor: str = ""
        self.dedupe: DedupeCache = DedupeCache()
        # "starting" | "stream" | "stopped" (+ a detail line) —
        # reported by inbound_status() / chatlytics_health / logs.
        self.transport: str = "starting"
        self.transport_since: float = time.time()
        self.transport_detail: str = ""
        # time.monotonic() of when the stream was last seen down, None while it is open or was never tried,
        # and of the last ERROR about it (chatlytics-hermes#41).
        self.down_from: Optional[float] = None
        self.down_alerted: Optional[float] = None

    def down_s(self) -> Optional[int]:
        """Seconds without an open stream; None while it is open."""
        return None if self.down_from is None else int(time.monotonic() - self.down_from)

    def set_transport(self, transport: str, detail: str = "") -> bool:
        """Record the live inbound transport; True when it CHANGED."""
        changed = transport != self.transport
        if changed:
            self.transport = transport
            self.transport_since = time.time()
        self.transport_detail = detail
        return changed

    @property
    def is_primary(self) -> bool:
        return self.index == 0

    def __repr__(self) -> str:  # pragma: no cover -- diagnostics only
        return f"<_BotConn #{self.index} {self.label} fp={self.fp}>"


class ChatlyticsAdapter(BasePlatformAdapter):  # type: ignore[misc]
    """Async Chatlytics adapter implementing the ``BasePlatformAdapter`` contract.

    Instantiated by the ``adapter_factory`` passed to
    ``ctx.register_platform`` in :func:`register`.  HERMES-02 wires up
    the outbound text + control surface (connect, disconnect, send,
    send_typing, get_chat_info).  Inbound webhook + media handlers land
    in HERMES-03 / HERMES-04.
    """

    def __init__(self, config: "PlatformConfig", **kwargs: Any) -> None:
        if not _HERMES_AVAILABLE:
            message = (
                "hermes-agent>=0.14 must be installed to instantiate "
                "ChatlyticsAdapter. Install or update hermes-agent via the "
                "host (e.g. `hermes update`); never let pip resolve it "
                "from this plugin."
            )
            if _HERMES_IMPORT_ERROR is not None:
                message += (
                    " The import of hermes-agent's modules failed with "
                    f"{type(_HERMES_IMPORT_ERROR).__name__}: {_HERMES_IMPORT_ERROR}."
                    " A partial import of an installed hermes-agent is a "
                    "different problem from a missing install, and updating "
                    "will not fix it."
                )
            raise RuntimeError(message) from _HERMES_IMPORT_ERROR

        super().__init__(config=config, platform=Platform("chatlytics"))

        extra: Dict[str, Any] = getattr(config, "extra", {}) or {}

        # Connection settings (env vars override config.yaml ``extra`` block).
        # v4.1.0: base_url defaults to the public DNS name so token-only
        # onboarding works with no URL set. Env var > config.yaml extra >
        # DNS default. An explicit empty value in either source still falls
        # through to the default.
        self.base_url: str = (
            _host_secret("CHATLYTICS_BASE_URL")
            or extra.get("base_url")
            or "https://node.chatlytics.ai"
        )
        # HERMES-V2 (Phase 336): bot_token is the PREFERRED auth mechanism in
        # chatlytics v4.0. Falls back to api_key (legacy) when bot_token is
        # absent. Resolution precedence (highest first):
        #   1. CHATLYTICS_BOT_TOKEN env var
        #   2. extra.bot_token   (config.yaml chatlytics.extra block)
        #   3. CHATLYTICS_API_KEY env var (legacy)
        #   4. extra.api_key     (legacy config.yaml fallback)
        # The empty-string sentinel from the first three falsy results lets
        # the next branch take over; final empty string defers the error to
        # connect() time so registration phase doesn't crash on partial env.
        self.bot_token: str = (
            _host_secret("CHATLYTICS_BOT_TOKEN") or extra.get("bot_token", "") or ""
        )
        self.api_key: str = _host_secret("CHATLYTICS_API_KEY") or extra.get("api_key", "")
        # _auth_token: the actual Bearer the client uses. Both shapes flow
        # through the SAME header; the chatlytics gateway distinguishes by
        # token shape (sk_bot_ prefix → resolveBotFromBearer; otherwise →
        # requirePublicApiAuth). Plugin stays agnostic to the gateway path.
        self._auth_token: str = self.bot_token or self.api_key
        # v4.6.0 (MULTIBOT): ADDITIONAL bot tokens this ONE platform instance
        # also consumes. Each gets an independent stream loop and its own
        # reply bearer (see :class:`_BotConn`).
        #
        # WHY this lives here and not in a second `platforms:` key: hermes's
        # `platforms` config is a dict KEYED BY PLATFORM IDENTITY and
        # ``PlatformConfig`` has no type/plugin indirection, so a second
        # "chatlytics-proxy" key has no plugin to bind to — and
        # ``GatewayConfig.from_dict`` DROPS unknown keys SILENTLY (bare
        # `except ValueError: pass`). A second key produces no error, no
        # warning, and no second connection. Multiplexing inside the one
        # registered platform is the only route. DO NOT "simplify" this back
        # to a second platform entry.
        #
        # Sources (both accepted; env WINS and REPLACES rather than merges,
        # matching every other setting's precedence in this constructor):
        #   1. CHATLYTICS_EXTRA_BOT_TOKENS — comma/whitespace-separated
        #   2. extra.extra_bot_tokens      — YAML list (or a single string)
        # Default is an EMPTY list, so a config that never mentions it keeps
        # the exact single-bot v4.5.x behavior.
        self.extra_bot_tokens: List[str] = self._parse_extra_bot_tokens(
            _host_secret("CHATLYTICS_EXTRA_BOT_TOKENS"),
            extra.get("extra_bot_tokens"),
        )
        # Populated in connect(); index 0 is always the primary bot.
        self._conns: List[_BotConn] = []
        # chat_id -> the _BotConn the chat's inbound arrived on. Bounded LRU;
        # an evicted (or never-seen) chat falls back to the primary bot.
        self._chat_bot: "OrderedDict[str, _BotConn]" = OrderedDict()
        self._owner_notes: "set[asyncio.Task[Any]]" = set()  # keeps the running ones alive
        self._late_bubbles: "set[asyncio.Future[Any]]" = set()  # the same, for _delete_late_bubble
        # v4.1.5 (telegram-style onboarding): degraded "no-credential" state.
        # Set True by connect() when no auth token is configured. When True the
        # adapter has loaded (platform registered, tools callable) but has NO
        # authed client — every data tool short-circuits with NO_TOKEN_PROMPT
        # instead of hitting the gateway. False on every token'd deployment, so
        # the existing path is byte-for-byte unchanged when a token IS present.
        self._no_credential: bool = False
        self.account_id: Optional[str] = (
            _host_secret("CHATLYTICS_ACCOUNT_ID") or extra.get("account_id")
        )
        # P-19 fix (carried forward from the production host's running tree): Chatlytics
        # gateway's /api/v1/send REQUIRES `session` (the WAHA session name,
        # e.g. "1a2b3c4d_mybot"). Without it the server returns 400
        # "chatId and session are required" and every reply fails.
        # Resolution order at send() time:
        #   1. per-chat session recorded on inbound (webhook handler OR
        #      stream consumer) via register_chat_session() — preferred,
        #      works multi-tenant. The InboundEnvelope ALWAYS carries
        #      session_id, so pull-mode deployments populate this map
        #      on every inbound message.
        #   2. self.session_name (env var / extra fallback for single-tenant
        #      operator config; required for webhook deployments where the
        #      chatlytics-server hermes transform does not forward `session`).
        #
        #      DEPRECATED (v4.5.8): CHATLYTICS_SESSION is a no-op when
        #      CHATLYTICS_BOT_TOKEN is set — bot tokens pin the session
        #      server-side.  The env var will be removed in v5.0.
        _session_env: Optional[str] = _host_secret("CHATLYTICS_SESSION")
        self.session_name: Optional[str] = _session_env or extra.get("session")
        # Per-chat session map populated by inbound (webhook / stream).
        # Bounded growth: each chat_id is a WhatsApp JID (under ~50 chars),
        # collection naturally tracks active conversations only.
        self._chat_session_map: Dict[str, str] = {}

        # v4.3.0 (control envelopes): bounded LRU of the last NORMAL message
        # envelope dispatched per chat (entity_jid -> envelope dict), consumed
        # by the ``retry_last`` control action. See _remember_last_message.
        self._last_message_memo: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
        # v4.3.0: warn-once dedup for unknown envelope kinds / control
        # actions so a stream of unknown envelopes does not spam the log
        # per envelope. Bounded by _UNKNOWN_CONTROL_WARN_CAP.
        self._unknown_control_warned: set = set()

        # asyncio.Task handle for the primary bot's inbound stream loop,
        # started in connect() in pull mode and cancelled in disconnect().
        # None when in webhook mode (default).
        self._poll_task: Optional[asyncio.Task] = None
        # Inbound mode: "webhook" (default — PRESERVES the existing aiohttp
        # webhook-server behavior for all deployments) or "longpoll". The
        # "longpoll" value keeps its old name and means PULL MODE: inbound
        # over the bot stream. Live configs use it; do not rename it.
        self.inbound_mode: str = (
            _host_secret("CHATLYTICS_INBOUND_MODE")
            or extra.get("inbound_mode")
            or "webhook"
        ).strip().lower()
        # v5.0.0 (bot stream, chatlytics#793): pull mode receives over the
        # WebSocket stream. ``auto`` (default) and ``stream`` both mean that;
        # the setting is kept so existing configs stay valid. An old
        # ``longpoll`` value must not stop inbound: warn and use the stream.
        # Env CHATLYTICS_TRANSPORT > extra.transport.
        _transport_raw = str(
            _host_secret("CHATLYTICS_TRANSPORT") or extra.get("transport") or "auto"
        ).strip().lower()
        if _transport_raw == "longpoll":
            logger.warning(
                "chatlytics transport 'longpoll' is ignored: the chatlytics "
                "server retired long-poll, so the bot stream is used. Remove "
                "the setting (CHATLYTICS_TRANSPORT / extra.transport)."
            )
            _transport_raw = "auto"
        elif _transport_raw not in _TRANSPORTS:
            logger.warning(
                "chatlytics transport %r is not one of %s — using 'auto'",
                _transport_raw,
                "/".join(sorted(_TRANSPORTS)),
            )
            _transport_raw = "auto"
        self.transport: str = _transport_raw
        # Emit a one-time deprecation warning when CHATLYTICS_SESSION is set
        # AND bot-token auth is in use (the env var is a no-op in that path).
        if _session_env and self._auth_token and self._auth_token.startswith("sk_bot_"):
            logger.warning(
                "CHATLYTICS_SESSION is deprecated; "
                "bot tokens pin the session server-side."
            )

        # v4.4.0 (chatlytics v5.4 P7): progress-bubble edit-in-place knobs.
        # Default ON — zero behavior change for fast turns (no bubble is ever
        # sent before the threshold elapses, so no edit happens either).
        # Flag False disables BOTH the bubble and the edit entirely →
        # byte-identical to v4.3.0. Env wins over the extra block (matches
        # the inbound_mode precedence pattern above); env values like
        # "false"/"0"/"off" disable.
        _seip_raw: Any = _host_secret("CHATLYTICS_STATUS_EDIT_IN_PLACE")
        if _seip_raw is None:
            _seip_raw = extra.get("status_edit_in_place")
        self.status_edit_in_place: bool = _coerce_flag(_seip_raw, default=True)
        # Threshold (seconds) before the ONE "working…" bubble fires; <= 0
        # disables the bubble. Parsed defensively — a bad value falls back
        # to _STATUS_BUBBLE_AFTER_DEFAULT_S instead of raising at gateway boot.
        _bubble_after_raw: Any = _host_secret("CHATLYTICS_STATUS_BUBBLE_AFTER_S")
        if _bubble_after_raw is None:
            _bubble_after_raw = extra.get("status_bubble_after_s")
        try:
            self.status_bubble_after_s: float = (
                float(_bubble_after_raw)
                if _bubble_after_raw is not None
                else _STATUS_BUBBLE_AFTER_DEFAULT_S
            )
        except (TypeError, ValueError):
            self.status_bubble_after_s = _STATUS_BUBBLE_AFTER_DEFAULT_S
        self.status_bubble_text: str = str(
            _host_secret("CHATLYTICS_STATUS_BUBBLE_TEXT")
            or extra.get("status_bubble_text")
            or "⏳ working…"
        )
        # chat_id -> (waha message id of the un-consumed bubble, monotonic
        # timestamp). Bounded LRU (cap _PROGRESS_BUBBLE_MAX); entries older
        # than _PROGRESS_BUBBLE_TTL_S are stale and ignored on pop. Exactly
        # ONE pending bubble per chat (turn) — see _send_progress_bubble.
        self._progress_bubbles: "OrderedDict[str, Tuple[str, float]]" = OrderedDict()
        # v4.7.4: per-turn ownership. chat_id -> owning turn token of the
        # pending bubble, and chat_id -> tokens of turns whose
        # ``_keep_typing`` is still live (overlapping turns on one chat are
        # possible: the base class serializes per SESSION key, and group
        # chats can carry several session keys).
        self._progress_bubble_owner: Dict[str, str] = {}
        # chatlytics#956: scope key -> its summon, which runs in its own Hermes session, so /stop and
        # /new have to reach it, and sends its own session and bearer name.
        self._summon_turns: "OrderedDict[str, _SummonTurn]" = OrderedDict()
        self._live_typing_turns: Dict[str, set] = {}

        # v4.5.0 (chatlytics v5.4 P8): pending owner-DM questions. request_id
        # -> {"kind": "approval"|"clarify"|"future", "session_key": str|None,
        #     "clarify_id": str|None, "future": asyncio.Future|None,
        #     "chat_id": str, "created": float (monotonic)}. Bounded FIFO
        # (cap _PENDING_QUESTIONS_MAX, warn on evict) + stale pruning on
        # insert (_PENDING_QUESTION_TTL_S). Resolved entries are popped by
        # _control_question_resolved when the owner's /approve /deny /answer
        # reply arrives as a question_resolved control envelope.
        self._pending_questions: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
        self._answered_questions: "OrderedDict[str, None]" = OrderedDict()  # the last ones, for a second delivery

        # Webhook server settings (HERMES-03).
        self.webhook_host: str = (
            _host_secret("CHATLYTICS_WEBHOOK_HOST") or extra.get("webhook_host", "0.0.0.0")
        )
        try:
            self.webhook_port: int = int(
                _host_secret("CHATLYTICS_WEBHOOK_PORT") or extra.get("webhook_port", 8765)
            )
        except (TypeError, ValueError):
            self.webhook_port = 8765
        self.webhook_path: str = (
            _host_secret("CHATLYTICS_WEBHOOK_PATH") or extra.get("webhook_path", "/webhook")
        )
        # HERMES-10 (03-LOW-01 + PR-MED-01): validate the resolved value so
        # invalid configs raise at gateway startup instead of failing silently
        # at the aiohttp route registration in connect().
        _validate_webhook_path(self.webhook_path)
        self.webhook_secret: Optional[str] = (
            _host_secret("CHATLYTICS_WEBHOOK_SECRET") or extra.get("webhook_secret")
        )

        # Cron / notification default channel (used by HERMES-04).
        self.home_channel: Optional[str] = (
            _host_secret("CHATLYTICS_HOME_CHANNEL") or extra.get("home_channel")
        )
        self._server_home: Optional[str] = None  # the server's, as last seen; None until it named one

        # The folders local files may be sent from (HERMES-08). Unset means no limit: which files
        # a bot may send is up to hermes-agent and the operator.
        # Use OS pathsep separator (``:`` on POSIX, ``;`` on Windows).
        _roots_raw: str = (
            _host_secret("CHATLYTICS_UPLOAD_ALLOWED_ROOTS")
            or str(extra.get("upload_allowed_roots") or "")
        )
        self._file_queues: Dict[_Lane, _Queue] = {}  # files the burst cap refused
        self.upload_allowed_roots: List[Path] = []
        # Set, but with no folder that can be used, still limits: then nothing is sent.
        self.uploads_limited: bool = bool(_roots_raw.strip())
        if _roots_raw:
            for entry in _roots_raw.split(os.pathsep):
                entry = entry.strip()
                if not entry:
                    continue
                try:
                    self.upload_allowed_roots.append(
                        Path(entry).expanduser().resolve()
                    )
                except (OSError, RuntimeError) as exc:
                    logger.warning(
                        "CHATLYTICS_UPLOAD_ALLOWED_ROOTS entry %r could not be "
                        "resolved (%s); skipping",
                        entry,
                        exc,
                    )

        # Identity bridge (opt-in): prefix inbound message text with the
        # sender's authoritative platform id so an agent session always sees
        # WHO is speaking (display names are absent on WhatsApp; the envelope
        # sender_jid is the platform truth). Env CHATLYTICS_INJECT_SENDER_IDS
        # or extra.inject_sender_ids.
        _ids_raw = (
            _host_secret("CHATLYTICS_INJECT_SENDER_IDS")
            or str(extra.get("inject_sender_ids") or "")
        ).strip().lower()
        self.inject_sender_ids: bool = _ids_raw in ("1", "true", "yes", "on")

        # Media markers (opt-in): append a machine-readable "[media: <type> |
        # id: <message_id>]" marker to inbound messages that carry media, so
        # agent sessions know a file arrived (the envelope carries has_media /
        # media_type / message_id; the media itself is fetched out-of-band).
        _markers_raw = (
            _host_secret("CHATLYTICS_INJECT_MEDIA_MARKERS")
            or str(extra.get("inject_media_markers") or "")
        ).strip().lower()
        self.inject_media_markers: bool = _markers_raw in ("1", "true", "yes", "on")

        # chatlytics#451 — media + follow-up text coalescing window (seconds).
        # See _handle_or_coalesce. CHATLYTICS_MEDIA_COALESCE_MS /
        # extra.media_coalesce_ms; 0 turns it off; clamped to 10 s.
        self.media_coalesce_s: float = _coalesce_window_s(
            "CHATLYTICS_MEDIA_COALESCE_MS", extra, "media_coalesce_ms", _DEFAULT_MEDIA_COALESCE_MS, 10_000
        )
        # chatlytics-hermes#65: the same for texts (CHATLYTICS_TEXT_COALESCE_MS / extra.text_coalesce_ms).
        self.text_coalesce_s: float = _coalesce_window_s(
            "CHATLYTICS_TEXT_COALESCE_MS", extra, "text_coalesce_ms", _DEFAULT_TEXT_COALESCE_MS, 5_000
        )
        # Messages the bot gets only to read (group_context.py). 0: they are dropped.
        self._group_context = group_context.GroupContext(_int_setting(
            "CHATLYTICS_GROUP_CONTEXT_MESSAGES", extra, "group_context_messages",
            group_context.DEFAULT_MESSAGES, group_context.MAX_MESSAGES,
        ))
        # chatlytics-hermes#51: ONE message-id dedup for the webhook and stream
        # paths (a host MessageDeduplicator where available; any hand-over on reconnect is the host's).
        self._dedup: Any = make_deduplicator()
        # chatlytics-hermes#52: per-chat arrival order of concurrent webhook POSTs.
        self._webhook_order: ChatOrder = ChatOrder()
        # (bot conn id, chat, sender, session) -> the media or text waiting for a follow-up
        self._held_media: Dict[tuple, _Held] = {}
        # The host takes no more messages. What it hasn't got yet stays unacknowledged, so the server sends it again.
        self._inbound_closed: bool = False

        # HTTP client is constructed lazily on ``connect()`` so that
        # misconfigured adapters (empty base_url/api_key) raise only at
        # connect time, never at registration time.
        self._client: Optional[ChatlyticsClient] = None

        # Embedded aiohttp webhook server -- started in ``connect()``,
        # shut down in ``disconnect()`` via ``runner.cleanup()``.
        self._runner: Optional[web.AppRunner] = None
        self._site: Optional[web.TCPSite] = None

    @property
    def name(self) -> str:
        return "Chatlytics"

    @property
    def client(self) -> Optional[ChatlyticsClient]:
        """Public access to the shared httpx wrapper.

        HERMES-05 tool handlers (in :mod:`chatlytics_hermes.tools`) call
        through this property to reuse the adapter's authenticated
        ``ChatlyticsClient`` instead of opening a fresh httpx.AsyncClient
        per call.  Returns ``None`` when the adapter has not yet been
        connected.
        """
        return self._client

    # --- Multi-bot fan-out (v4.6.0 — MULTIBOT) ----------------------------

    def _parse_extra_bot_tokens(
        self, env_value: Optional[str], config_value: Any
    ) -> List[str]:
        """Normalize the extra-bot-token setting into a clean token list.

        Accepts a comma/whitespace-separated string (env var) OR a YAML list
        (config) OR a single YAML string. Entries are stripped, empties
        dropped, and duplicates removed while PRESERVING order — including
        any entry equal to the primary token, which is dropped so a
        copy-paste of the primary into the extras list cannot open a second
        redundant stream against the same bot (two consumers on one token
        fight over the same server-side cursor).

        Never raises: a malformed value degrades to "no extra bots" with a
        WARNING rather than failing gateway boot over an optional feature.
        """
        raw: List[Any]
        if env_value is not None and str(env_value).strip():
            raw = [p for p in re.split(r"[,\s]+", str(env_value)) if p]
        elif isinstance(config_value, str):
            raw = [p for p in re.split(r"[,\s]+", config_value) if p]
        elif isinstance(config_value, (list, tuple)):
            raw = list(config_value)
        elif config_value is None:
            return []
        else:
            logger.warning(
                "extra_bot_tokens must be a list or a comma-separated string "
                "(got %s) — ignoring; no extra bots will be served",
                type(config_value).__name__,
            )
            return []

        tokens: List[str] = []
        seen = {self._auth_token} if self._auth_token else set()
        for entry in raw:
            if not isinstance(entry, str):
                logger.warning(
                    "extra_bot_tokens entry of type %s ignored (expected a "
                    "token string)",
                    type(entry).__name__,
                )
                continue
            token = entry.strip()
            if not token:
                continue
            if token in seen:
                # Either a duplicate within the list or the primary itself.
                logger.warning(
                    "extra_bot_tokens: duplicate token (fp=%s) ignored — a "
                    "second stream on one token would contend for the "
                    "same server-side cursor",
                    _token_fingerprint(token, 8),
                )
                continue
            seen.add(token)
            if not token.startswith(_BOT_TOKEN_PREFIX):
                # Extra bots MUST be per-bot bearers: a legacy operator
                # api_key has no bot identity, so the server cannot pin a
                # session for it and replies would have nowhere to egress.
                logger.warning(
                    "extra_bot_tokens: entry fp=%s does not look like a bot "
                    "token (expected the %s prefix) — ignoring. Extra bots "
                    "require per-bot bearers; a legacy operator api_key "
                    "cannot pin a WhatsApp session.",
                    _token_fingerprint(token, 8),
                    _BOT_TOKEN_PREFIX,
                )
                continue
            tokens.append(token)
        return tokens

    def _bind_chat_bot(self, chat_id: str, conn: Optional["_BotConn"]) -> None:
        """Record which bot connection ``chat_id``'s inbound arrived on.

        This is the multi-bot analogue of :meth:`register_chat_session`, and
        it is deliberately the SAME shape: a per-chat map written on inbound
        and read on the reply path.

        chatlytics-hermes#21: a running turn's own bot comes first (see :data:`_TURN_BOT`). This map
        is for every send made outside a turn.

        WHY not a contextvar alone: ``BasePlatformAdapter.handle_message``
        "returns quickly by spawning background tasks", and the reply is sent
        from one of SEVERAL task/handler paths inside the harness
        (``_process_message_background``, the active-session command bypass,
        the clarify text-intercept, ``_send_with_retry`` retries, scheduled
        ephemeral deletes). Every one of them reaches the adapter through a
        ``chat_id``-keyed call. Keying on chat_id therefore routes ALL of
        them; a contextvar would only route the ones that happen to inherit
        our context and would silently mis-route the rest — i.e. reply from
        the wrong WhatsApp account, the exact failure this exists to prevent.
        """
        if conn is None or not chat_id:
            return
        prior = self._chat_bot.get(chat_id)
        if prior is not None and prior is not conn:
            # A chat that moves between bots is legitimate (both bots are in
            # the group), but it is worth one line: it changes which account
            # the replies egress from.
            logger.info(
                "chat %s re-bound from %s to %s — sends outside a running turn now egress on "
                "the latter's connection",
                log_id(chat_id),
                prior.label,
                conn.label,
            )
        self._chat_bot[chat_id] = conn
        self._chat_bot.move_to_end(chat_id)
        while len(self._chat_bot) > _CHAT_BOT_BINDING_MAX:
            self._chat_bot.popitem(last=False)

    # chatlytics-hermes#21. Every place a turn starts sets the turn's own bot, as the host's Google Chat
    # adapter does for its sender. DO NOT drop one: a queued message runs in a task that the message
    # before it started, and would reply from that one's bot.

    async def handle_message(self, event: Any) -> None:
        self._add_group_context(event)
        with _turn_bot_bound(event, getattr(event, "raw_message", None)):
            await super().handle_message(event)

    def _conversation(self, source: Any) -> str:
        """The session key after the host's own first step (``_canonicalize``: the profile), on a copy."""
        source = dataclasses.replace(source)
        canonicalize = getattr(self, "_canonicalize", None)
        if callable(canonicalize):
            canonicalize(source)
        return self._control_session_key(source)

    def _add_group_context(self, event: Any) -> None:
        """Give the turn what was written in the chat since this conversation's last one (group_context.py).

        Here, not in the dispatch: a held text is merged with the next one first (_handle_or_coalesce), and only
        one event is left of the two.
        """
        raw = getattr(event, "raw_message", None)
        # pop: the host can hand the same event over again.
        turn = raw.pop(group_context.TAKES_CONTEXT_KEY, None) if isinstance(raw, dict) else None
        if not turn or not hasattr(event, "channel_context"):
            return
        try:
            key = self._conversation(event.source)
            text = self._group_context.take(
                raw.get(TURN_BOT_KEY), str(raw.get("chatId")), key, message_id=turn,
                # The host can fold this message into the running turn, and then it drops the field. DO NOT count
                # it as seen: better twice than never.
                keep=key in (getattr(self, "_active_sessions", None) or {}),
            )
        except Exception:  # noqa: BLE001 -- background must not cost the message
            logger.warning("group context could not be added", exc_info=True)
            return
        if text:
            event.channel_context = "\n\n".join(t for t in (event.channel_context, text) if t)
            logger.info("%d characters of earlier group messages go with this turn", len(text))

    async def _process_message_background(self, event: Any, *args: Any, **kwargs: Any) -> None:
        with _turn_bot_bound(event, getattr(event, "raw_message", None)):
            await super()._process_message_background(event, *args, **kwargs)

    def claim_admission_turn(self, event: Any, raw_message: Any) -> Any:
        """The host's hook for one queued message: one task runs them all. No raw message after a restart."""
        return _turn_bot_bound(event, raw_message)

    async def on_processing_start(self, event: Any) -> None:
        """A follow-up that runs inside the turn before it has only this. That turn's own scope ends it."""
        raw = getattr(event, "raw_message", None)
        if _HOST_CLAIMS_ROWS and isinstance(raw, dict) and raw.get(TURN_BOT_KEY):
            _TURN_BOT.set((event.source.chat_id, raw[TURN_BOT_KEY]))

    def _conn_for_chat(self, chat_id: str) -> Optional["_BotConn"]:
        """The bot of the turn running here, else the one bound to ``chat_id``, else the primary."""
        turn_chat, turn_fp = _TURN_BOT.get()
        if chat_id and chat_id == turn_chat:
            for own in self._conns:
                if own.fp == turn_fp:
                    return own
        conn = self._chat_bot.get(chat_id) if chat_id else None
        if conn is not None:
            self._chat_bot.move_to_end(chat_id)
            return conn
        return self._conns[0] if self._conns else None

    def _client_for_chat(self, chat_id: str) -> Optional[ChatlyticsClient]:
        """Resolve the outbound client whose bearer matches ``chat_id``'s bot.

        Falls back to ``self._client`` (the PRIMARY bot) for any chat with no
        binding — an un-seen chat, an LRU-evicted one, a tool-initiated send,
        or a single-bot deployment. That fallback IS the pre-v4.6.0 behavior,
        so nothing changes for a gateway that configures no extra bots.
        """
        conn = self._conn_for_chat(chat_id)
        if conn is not None and conn.client is not None:
            return conn.client
        return self._client

    async def _verify_bot_identity(self, conn: "_BotConn") -> bool:
        """Probe ``GET /api/v1/bot/me`` for ``conn``; log WHO it is.

        Returns True when the bot authenticated (so its stream loop should
        start), False on a definitive auth rejection (401/403 — a revoked or
        mistyped token; starting a stream loop for it would just log a 401
        forever).

        A non-auth failure (transport error, legacy server with no
        ``/api/v1/bot/me``, 5xx) returns True: the identity probe is
        best-effort and must never be the reason a working bot goes unserved.
        Mirrors :meth:`_log_boot_identity`'s never-fail-connect contract.
        Token plaintext is NEVER logged — only ``conn.fp``.
        """
        if conn.client is None:
            return False
        try:
            resp = await conn.client.get("/api/v1/bot/me")
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 -- probe is best-effort
            logger.warning(
                "extra bot fp=%s identity probe failed (%s) — starting its "
                "stream anyway; watch for 401s if the token is bad",
                conn.fp,
                exc,
            )
            return True
        if resp.status_code == 200:
            try:
                payload: Any = resp.json()
            except Exception:  # noqa: BLE001
                payload = None
            name = extract_bot_name(payload)
            if name:
                conn.label = name
            _note_own_session(conn, payload)
            logger.info(
                "chatlytics extra bot #%d authenticated as %s (fp=%s)",
                conn.index,
                conn.label,
                conn.fp,
            )
            return True
        if resp.status_code in (401, 403):
            logger.error(
                "%s extra bot fp=%s REJECTED (HTTP %d on /api/v1/bot/me) — "
                "this bot will NOT be served; the other bots are unaffected. "
                "%s",
                _LOAD_FAIL_PREFIX,
                conn.fp,
                resp.status_code,
                map_connect_error(status_code=401),
            )
            return False
        logger.warning(
            "extra bot fp=%s identity probe returned HTTP %d — starting its "
            "stream anyway",
            conn.fp,
            resp.status_code,
        )
        return True

    async def _start_extra_bots(self) -> None:
        """Build a client + identity-check + stream task per extra bot.

        Called from :meth:`connect` AFTER the primary bot is fully up, and
        ONLY in pull mode (inbound_mode ``longpoll``; the webhook PUSH transport
        is a single server-registered URL — there is no per-bot fan-in to
        multiplex, so extra bots in webhook mode are a config error, reported
        as such).

        FAILURE ISOLATION is the contract: each bot is built, probed, and
        started inside its own try/except. One bad token, one unreachable
        probe, one task that fails to spawn — none of it may prevent the
        remaining bots (INCLUDING the primary, which is already running by
        the time we get here) from being served.
        """
        if not self.extra_bot_tokens:
            return
        if self.inbound_mode != "longpoll":
            logger.error(
                "%s extra_bot_tokens is configured (%d extra bot(s)) but "
                "inbound_mode is %r — extra bots are served ONLY in pull "
                "mode (webhook mode has a single server-registered URL with "
                "no per-bot fan-in). The extra bots are NOT being served; "
                "set inbound_mode: longpoll (pull mode).",
                _LOAD_FAIL_PREFIX,
                len(self.extra_bot_tokens),
                self.inbound_mode,
            )
            return

        for token in self.extra_bot_tokens:
            existing = next((c for c in self._conns if c.token == token), None)
            if existing is not None:
                # Reconnect: the conn survives, only a dead task is respawned.
                conn = existing
            else:
                conn = _BotConn(token, index=len(self._conns))
                self._conns.append(conn)
            try:
                if conn.client is None:
                    conn.client = ChatlyticsClient(
                        base_url=self.base_url, api_key=conn.token
                    )
                if not await self._verify_bot_identity(conn):
                    continue
                if conn.task is None or conn.task.done():
                    conn.task = asyncio.create_task(self._inbound_loop(conn))
                    conn.task.add_done_callback(self._on_poll_task_done)
                    self._start_session_watch(conn, conn.task)
                    logger.info(
                        "chatlytics inbound: stream loop started for extra "
                        "bot #%d %s (fp=%s)",
                        conn.index,
                        conn.label,
                        conn.fp,
                    )
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 -- isolation: one bad bot only
                logger.exception(
                    "extra bot fp=%s failed to start — the other bots "
                    "(including the primary) are unaffected",
                    conn.fp,
                )

    # --- Session threading (P-19, carried forward) ------------------------

    def register_chat_session(self, chat_id: str, session: str) -> None:
        """Record the WAHA session name observed for ``chat_id`` on inbound.

        Called by the inbound webhook handler (when a payload carries a
        top-level ``session``) AND by the stream consumer (every
        InboundEnvelope carries ``session_id``). The mapping is read back in
        :meth:`_resolve_session_for_chat` so the outbound ``/api/v1/send``
        body includes the same WAHA session the message originated on
        (required by the Chatlytics gateway since v3.x — without it the
        server returns 400 "chatId and session are required").
        """
        if not chat_id or not session:
            return
        self._chat_session_map[chat_id] = session

    def _resolve_session_for_chat(self, chat_id: str) -> Optional[str]:
        """Return the best-known WAHA session name for ``chat_id``.

        Order:
            1. per-chat map populated by inbound (webhook / stream)
            2. ``self.session_name`` (env var / extra config fallback)

        Returns ``None`` if neither is available — the caller surfaces a
        clear error so misconfigured adapters fail loudly at send() time
        instead of silently dropping replies.
        """
        mapped = self._chat_session_map.get(chat_id)
        if mapped:
            return mapped
        return self.session_name

    # --- Which account a send leaves from (chatlytics#956) -------------------

    @staticmethod
    def _summon_key_of(metadata: Optional[Dict[str, Any]]) -> Optional[str]:
        """The scope key of the summon this send belongs to, or None for any other turn.

        The host passes the turn's ``source.thread_id`` in ``metadata`` on its delivery paths. A tool
        (``send_message``, a media tool) passes none, but runs inside the turn's context.
        """
        thread_id = metadata.get("thread_id") if isinstance(metadata, dict) else None
        return thread_id if read_scope.is_scope_key(thread_id) else read_scope.current_turn_key()

    def _is_bot_token_mode(self) -> bool:
        return bool(self._auth_token and self._auth_token.startswith("sk_bot_"))

    def _outbound_session(self, chat_id: str, key: Optional[str]) -> Optional[str]:
        """The session a bot-bearer send to ``chat_id`` names, or None to name none.

        DO NOT CHANGE without reading the hub's ``resolveBotSendSession`` (src/from-me-bot.ts). A
        send naming no session follows the chat's live reply route, or the bot's number when the
        route is closed, and each summon now runs alongside the chat's other turns. So with an
        ordinary turn running when the owner summons in the same chat, its reply left from the OWNER's
        number; and with a person messaging the bot during a summon (which closes the route), the
        summon's reply left from the BOT's. So each names its own: the summon its session, where a
        closed route is a 409 and not the wrong number; anything else the bot's own, where the hub
        answers exactly as it does for no session when no route is open.

        Raises :class:`read_scope.SummonSendRefused` when a summon's account can't be named.
        """
        if self._summon_route_chat(chat_id, key):
            return read_scope.scope_for_key(key).session  # type: ignore[arg-type,union-attr]
        conn = self._summon_conn(key) or self._conn_for_chat(chat_id)
        return conn.own_session if conn is not None else None

    @staticmethod
    def _summon_route_chat(chat_id: str, key: Optional[str]) -> Optional[str]:
        """The envelope's spelling of the chat when ``chat_id`` is the summon's chat, else None.

        DO NOT send the caller's spelling on a route. The hub reads the route by a JID, without
        adding ``@c.us`` to a bare or ``+`` phone, so a send naming the owner's session with one would
        get a 409 for a chat whose route is open. The envelope's own id is always on the route.

        Raises :class:`read_scope.SummonScopeLost` with no scope, and
        :class:`read_scope.SummonTargetUnclear` when the target may be this chat under another id.
        """
        if not key:
            return None
        scope = read_scope.scope_for_key(key)
        if scope is None:
            raise read_scope.SummonScopeLost(key)
        verdict = read_scope.send_target(scope, chat_id)
        if verdict == read_scope.UNCLEAR_CHAT:
            raise read_scope.SummonTargetUnclear(key)
        return scope.chat_id if verdict == read_scope.THIS_CHAT else None

    def _summon_conn(self, key: Optional[str]) -> Optional["_BotConn"]:
        turn = self._summon_turns.get(key) if key else None
        return turn.conn if turn is not None else None

    def tool_send_route(self, chat_id: str) -> Tuple[Optional[str], Optional[str]]:
        """``(session to name, spelling of the chat to send to)`` for a ``chatlytics_*`` tool's send."""
        key = read_scope.current_turn_key()
        routed = self._summon_route_chat(chat_id, key)
        if routed:
            if read_scope.route_closed(key, chat_id):
                raise read_scope.SummonRouteClosed(key)
            return read_scope.scope_for_key(key).session, routed  # type: ignore[arg-type,union-attr]
        if not self._is_bot_token_mode():
            return None, None
        # The bearer tool_client_for_turn gave this tool: the summon's bot, or the primary's.
        conn = self._summon_conn(key) or (self._conns[0] if self._conns else None)
        return (conn.own_session if conn is not None else None), None

    def tool_client_for_turn(self, key: Optional[str]) -> Optional[ChatlyticsClient]:
        """The client for a ``chatlytics_*`` tool: the primary, except on a summon.

        DO NOT REMOVE. A summon that arrived on an extra bot has its route on that bot's bearer. With
        the primary's, the hub re-pinned the send to the PRIMARY's number, whichever session it named
        (chatlytics#956 review).
        """
        conn = self._summon_conn(key)
        return conn.client if conn is not None and conn.client is not None else self._client

    def _client_for_turn(self, chat_id: str, key: Optional[str]) -> Optional[ChatlyticsClient]:
        """A summon's bearer is the one it arrived on, whatever the chat was bound to since."""
        conn = self._summon_conn(key)
        if conn is not None and conn.client is not None:
            return conn.client
        return self._client_for_chat(chat_id) or self._client

    def _note_envelope_session(self, conn: "_BotConn", session: str) -> None:
        """An ordinary envelope's session: this bot's own, on any hub that marks every summon.

        The hub dispatches an ordinary envelope only to a bot on that session (bot-router.ts), so this
        heals a boot probe that failed. DO NOT let it overwrite what GET /bot/me said without asking
        again: an owner-session envelope with no ``trigger_source`` (queued by a hub before 6.247.0,
        or any gap in the marker) made every later ordinary send name the owner's session and get a
        409. A bot really moved to another session is confirmed by the probe, and then named.
        """
        if not conn.own_session_confirmed:
            conn.own_session = session
            return
        probe = conn.own_session_probe
        if session != conn.own_session and (probe is None or probe.done()):
            # Not awaited: an ordinary turn doesn't wait on this, and its send uses the known value.
            conn.own_session_probe = asyncio.ensure_future(self._probe_own_session(conn))

    @staticmethod
    async def _probe_own_session(conn: "_BotConn") -> None:
        try:
            resp = await asyncio.wait_for(conn.client.get("/api/v1/bot/me"), timeout=5.0)
            if resp.status_code == 200:
                _note_own_session(conn, resp.json())
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 -- never the reason a turn is lost
            logger.debug("chatlytics#956: own session probe failed: %s", exc)

    @staticmethod
    def _owner_of_summon(env: Dict[str, Any], scope: Any) -> Optional[str]:
        """The owner's chat id from the envelope, or None if it might be somebody else.

        DO NOT widen. The hub leaves a DM's sender as the PEER when it has no session owner on
        record, and a reply meant for the owner must never reach the peer from the bot's number. An
        @lid sender of a DM can't be compared with a phone chat id, so it is not trusted either.
        """
        sender = env.get("sender_jid")
        if not isinstance(sender, str) or not sender:
            return None
        # A @c.us sender of a @lid DM with no phone may be the peer under their other id, too.
        if read_scope.send_target(scope, sender) != read_scope.OTHER_CHAT:
            return None
        if not scope.is_group and sender.casefold().endswith("@lid"):
            return None
        return sender

    async def _learn_own_session(self, conn: Optional["_BotConn"]) -> None:
        """A summon opens a route, so the bot's own session has to be known by now. Best effort."""
        conn = conn or (self._conns[0] if self._conns else None)
        if conn is None or conn.own_session or conn.client is None or not self._is_bot_token_mode():
            return
        await self._probe_own_session(conn)
        if not conn.own_session:
            logger.warning(
                "chatlytics#956: bot %s has no known session of its own, so an ordinary reply sent "
                "during a summon in the same chat may leave from the owner's number", conn.fp,
            )

    async def _open_summon(
        self, env: Dict[str, Any], event: Any, conn: Optional["_BotConn"] = None, *, replay: bool = False
    ) -> Tuple[Any, Optional[str]]:
        """Open a summoned turn: ``(scope, None)``, ``(None, why)`` to refuse, ``(None, None)`` to drop.

        One place for both transports. See read_scope.py.
        """
        # DO NOT REMOVE: see "a redelivered summon" in read_scope.py. A /retry is the owner asking.
        if not replay and not read_scope.first_delivery(env):
            logger.warning(
                "chatlytics#956: dropped a redelivered summon in chat %s", log_id(env.get("entity_jid"))
            )
            return None, None
        if replay and conn is None:
            # DO NOT REMOVE. A /retry comes with no connection, and a summon must leave on the bearer
            # that has its route: with another one the hub moves the reply to that bot's number.
            conn = self._conn_of_earlier_summon(env)
            if conn is None and len(self._conns) > 1:
                return None, "a retried summon on a gateway with several bots has no known bearer"
        # chatlytics#952: the owner's opt-in counts only for a summon from a number on the owner list.
        scope = read_scope.open_for_event(env, event, owner_memory=read_scope.summon_shares_owner_memory(
            env, getattr(self.config, "extra", None) or {},
        ))
        if scope is None:
            return None, "the read scope could not be opened"
        try:
            await self._learn_own_session(conn)
        except BaseException:
            # chatlytics-hermes#61: cancelled here (a lost connection), the summon never ran.
            if not replay:
                read_scope.forget_delivery(env)
            raise
        self._summon_turns[scope.key] = _SummonTurn(
            key=scope.key, chat_id=scope.chat_id, session=scope.session, conn=conn,
            owner=self._owner_of_summon(env, scope), chat_name=clean_chat_name(env.get("chat_name")),
        )
        # DO NOT shorten below the scopes': a summon with a scope and no entry here has lost its bearer
        # and its owner, and would leave on the chat's bot.
        while len(self._summon_turns) > read_scope._SCOPES_MAX:
            self._summon_turns.popitem(last=False)
        _note_summon_adapter(scope.key, self)
        return scope, None

    def _conn_of_earlier_summon(self, env: Dict[str, Any]) -> Optional["_BotConn"]:
        for turn in reversed(list(self._summon_turns.values())):
            if turn.chat_id == env.get("entity_jid") and turn.session == env.get("session_id"):
                return turn.conn
        return None

    def _is_host_setup_notice(self, content: str) -> bool:
        """The host's one-time "no home channel" prompt, exactly as the host renders it.

        hermes-agent fires it on any session with no history, so on a stock host every summon would
        post it into the chat from the owner's number. DO NOT REMOVE. The host offers no way to
        decline it for one turn that doesn't also change ordinary turns: it reads the home channel
        from config, and ``internal`` events skip authorization.
        """
        try:
            from agent.i18n import t

            name = getattr(getattr(self, "platform", None), "value", "") or "chatlytics"
            return content == t("gateway.notify.no_home_channel", platform=name.title(), sethome_cmd="/sethome")
        except Exception:  # noqa: BLE001 -- a host without this string can't send it
            return False

    def _send_retry_is_final(self, result: Any) -> bool:
        """Neither a retry nor the host's plain-text fallback changes a closed route or a lost scope."""
        raw = getattr(result, "raw_response", None)
        if isinstance(raw, dict) and raw.get("code") in (_ROUTE_EXPIRED, *_SUMMON_REFUSALS.values()):
            return True
        parent = getattr(super(), "_send_retry_is_final", None)
        return bool(parent(result)) if callable(parent) else False

    async def _summon_reply_not_posted(
        self,
        key: str,
        chat_id: str,
        content: str,
        metadata: Optional[Dict[str, Any]],
        payload: Any,
    ) -> "SendResult":
        """The hub refused a summon's send, so nothing reached the chat. It must not vanish.

        Nothing can be posted there: the route is closed, and the bot's own number is the wrong
        account. So the turn's reply (``notify``, the host's mark for it, unlike progress and notices)
        goes to the owner in their DM with the bot, once per text, with an ERROR in the log either
        way. Only the owner sees it, and it was read from a chat of the owner's.
        """
        logger.error(
            "chatlytics#956: summon reply not posted: no reply route on the owner's number "
            "chat=%s scope=%s final=%s", log_id(chat_id), key, bool(isinstance(metadata, dict) and metadata.get("notify")),
        )
        refused = SendResult(
            success=False,
            error=str(payload.get("message") or _ROUTE_EXPIRED) if isinstance(payload, dict) else _ROUTE_EXPIRED,
            raw_response=payload,
        )
        turn = self._summon_turns.get(key)
        if turn is None or turn.owner is None or not (isinstance(metadata, dict) and metadata.get("notify")):
            return refused
        where = turn.chat_name or chat_id
        text = (
            f"I could not post this in {where}: the window on your number closed before I finished. "
            f"Nothing was sent there. Summon me again to post it. My reply:\n\n{content}"
        )
        sent = await self._send_to_owner(turn.owner, text, turn.conn, f"scope={key}")
        if sent is None:
            return refused
        logger.warning("chatlytics#956: summon reply went to the owner's DM instead scope=%s", key)
        return SendResult(success=True, message_id=self._extract_message_id(sent), raw_response=sent)

    async def _send_to_owner(
        self, owner: str, text: str, conn: Optional["_BotConn"], about: str
    ) -> Optional[Dict[str, Any]]:
        """Send ``text`` to the owner in their DM with the bot: the server's answer, or None. Never raises."""
        body, err = self._build_send_body(owner, text)
        if body is None:
            logger.error("chatlytics#956: could not tell the owner about %s: %s", about, err)
            return None
        # Sent with the summon's bearer, so it names that bot's own session, not the chat's bot's.
        if self._is_bot_token_mode() and conn is not None:
            body.pop("session", None)
            if conn.own_session:
                body["session"] = conn.own_session
        client = conn.client if conn is not None and conn.client is not None else self._client
        try:
            response = await post_send(client, body)
            sent = response.json() if response.status_code == 200 else None
            success, _ = _coerce_success_payload(response.status_code, sent) if sent is not None else (False, None)
        except Exception as exc:  # noqa: BLE001 -- the refusal is still the answer
            logger.error("chatlytics#956: could not tell the owner about %s: %s", about, exc)
            return None
        if not success:
            logger.error("chatlytics#956: could not tell the owner about %s: HTTP %s", about, response.status_code)
            return None
        return sent

    def _summon_refused(self, env: Dict[str, Any], why: str, conn: Optional["_BotConn"] = None) -> None:
        """Log a summon that must not run, and tell the owner in their DM with the bot (chatlytics-hermes#36).

        Nothing is said in the summoned chat. The note goes out on its own task, so a slow server
        doesn't hold up the messages behind this one.
        """
        memory_strip.log_summon_refused(env.get("entity_jid"), why)
        scope = read_scope.scope_of_envelope(env)
        owner = self._owner_of_summon(env, scope) if scope is not None else None
        if owner is None or self._client is None:
            return
        where = clean_chat_name(env.get("chat_name")) or scope.chat_id
        text = (
            f"I did not answer when you called me in {where}, and I sent nothing there. "
            f"This gateway can't run such a turn safely right now: {why}."
        )
        task = asyncio.ensure_future(self._send_to_owner(owner, text, conn, "a refused summon"))
        self._owner_notes.add(task)
        task.add_done_callback(self._owner_notes.discard)

    def _build_send_body(
        self, chat_id: str, text: str, metadata: Optional[Dict[str, Any]] = None
    ) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        """Build the base /api/v1/send body shared by send() and the bubble.

        v4.4.0 (P7): factored out of :meth:`send` so the progress-bubble
        emitter reuses the EXACT same chatId/text/session/accountId
        resolution instead of duplicating the P-19 session logic. Returns
        ``(body, None)`` on success or ``(None, error_message)`` when no
        WAHA session can be resolved for ``chat_id`` (the caller decides
        whether that is fail-loud — send() — or skip-quietly — bubble).
        """
        body: Dict[str, Any] = {
            "chatId": chat_id,
            "text": _rtl_align(text),
        }
        # P-19 fix (carried forward): Chatlytics gateway's /api/v1/send
        # REQUIRES `session` (the WAHA session name) in legacy (api_key) mode.
        # Bot-token auth (sk_bot_*) pins the session server-side — do NOT
        # include `session` in the outbound body when bot-token auth is active.
        # chatlytics#956: except that the pin follows the chat's reply route when no session is named,
        # so a bot that knows its own session names it, and a summon names its own.
        key = self._summon_key_of(metadata)
        try:
            summon_or_own = self._outbound_session(chat_id, key)
            routed_chat = self._summon_route_chat(chat_id, key)
        except read_scope.SummonSendRefused as exc:
            read_scope.log_send_refused(exc, chat_id, key)
            return None, exc.error
        if routed_chat:
            body["chatId"] = routed_chat
        if self._is_bot_token_mode():
            if summon_or_own:
                body["session"] = summon_or_own
        else:
            # Legacy operator-key path: session must be resolved and sent.
            if routed_chat:
                session_name = read_scope.scope_for_key(key).session  # type: ignore[arg-type,union-attr]
            else:
                session_name = self._resolve_session_for_chat(chat_id)
            if session_name:
                body["session"] = session_name
            else:
                return None, (
                    "Chatlytics adapter missing WAHA session for chat "
                    f"{chat_id!r}: in legacy webhook mode, set the WAHA "
                    "session via the per-chat inbound map or the "
                    "extra.session / extra.account_id config block. "
                    "In bot-token mode (CHATLYTICS_BOT_TOKEN=sk_bot_*) "
                    "the session is pinned server-side and no config is needed."
                )
        if self.account_id:
            body["accountId"] = self.account_id
        return body, None

    # --- Progress bubbles (v4.4.0 — chatlytics v5.4 P7) ---------------------

    def _store_progress_bubble(
        self, chat_id: str, message_id: str, owner: Optional[str] = None
    ) -> None:
        """Record the un-consumed bubble id for ``chat_id`` (LRU-bounded)."""
        self._progress_bubbles[chat_id] = (message_id, time.monotonic())
        self._progress_bubbles.move_to_end(chat_id)
        if owner is not None:
            self._progress_bubble_owner[chat_id] = owner
        else:
            self._progress_bubble_owner.pop(chat_id, None)
        while len(self._progress_bubbles) > _PROGRESS_BUBBLE_MAX:
            evicted, _ = self._progress_bubbles.popitem(last=False)
            self._progress_bubble_owner.pop(evicted, None)

    def _pop_progress_bubble(self, chat_id: str) -> Optional[str]:
        """Pop and return the fresh pending bubble id for ``chat_id``.

        Returns ``None`` when no bubble is pending OR the entry is older
        than :data:`_PROGRESS_BUBBLE_TTL_S` (stale — the turn it belonged
        to is long gone; the entry is dropped either way so it can never
        be consumed twice).
        """
        entry = self._progress_bubbles.get(chat_id)
        if entry is None:
            return None
        # v4.7.4 ownership gate. send() runs in the handler task, while the
        # turn token lives in the _keep_typing task (a ContextVar set there
        # never reaches send()), so ownership is decided from the live set:
        # a bubble with an owner is consumed ONLY when its owner is the
        # single live turn on this chat. Overlapping turns (owner not live,
        # or >1 live) make the sender ambiguous -> leave the bubble alone
        # (the turn-boundary drops clean it up) and send a fresh message.
        # Un-owned bubbles (no typing scope) keep the legacy consume.
        owner = self._progress_bubble_owner.get(chat_id)
        if owner is not None:
            live = self._live_typing_turns.get(chat_id) or set()
            if not (owner in live and len(live) == 1):
                logger.debug(
                    "progress bubble for chat %s not consumed: owner %s "
                    "ambiguous/not sole live turn",
                    chat_id,
                    owner,
                )
                return None
        self._progress_bubbles.pop(chat_id, None)
        self._progress_bubble_owner.pop(chat_id, None)
        message_id, ts = entry
        if time.monotonic() - ts > _PROGRESS_BUBBLE_TTL_S:
            logger.debug(
                "progress bubble for chat %s is stale; dropping", chat_id
            )
            return None
        return message_id

    async def _put_back_progress_bubble(self, chat_id: str, entry: Tuple[str, float], owner: Optional[str]) -> None:
        """The hub sent nothing (``not_sent``), so the bubble :meth:`_pop_progress_bubble` took is still in the chat.

        The next text of the same turn edits it, or the end of the turn removes it. If that turn is over, or the
        chat has another bubble by now, nothing would do either: then it is removed here.
        """
        gone = owner is not None and owner not in self._live_typing_turns.get(chat_id, ())
        if gone or chat_id in self._progress_bubbles:
            await self._delete_progress_bubble(chat_id, entry[0])
            return
        self._store_progress_bubble(chat_id, entry[0], owner)
        self._progress_bubbles[chat_id] = entry  # as old as it was

    def _has_pending_progress_bubble(self, chat_id: str) -> bool:
        """True when a fresh un-consumed bubble exists for ``chat_id``.

        One-bubble-per-turn guard for :meth:`_send_progress_bubble`. Stale
        entries are evicted on inspection (and report False).
        """
        entry = self._progress_bubbles.get(chat_id)
        if entry is None:
            return False
        if time.monotonic() - entry[1] > _PROGRESS_BUBBLE_TTL_S:
            self._progress_bubbles.pop(chat_id, None)
            return False
        return True

    async def _drop_leftover_progress_bubble(
        self, chat_id: str, turn_token: Optional[str] = None
    ) -> None:
        """Remove a leftover bubble for ``chat_id`` and delete it on WhatsApp.

        v4.7.3 fix: called at turn boundaries (start and end of
        :meth:`_keep_typing`). A bubble still pending when its own turn is
        over can never be legitimately consumed - the turn's ``send()``
        already ran before typing teardown - and a bubble left over from a
        previous turn must never be edited by a newer reply (editing it in
        place makes the reply appear "before" the user's triggering
        message). No TTL check: at a turn boundary every entry is a
        leftover by definition.

        v4.7.4: (a) the message is also DELETED server-side (best effort),
        otherwise the "working" text stays visible forever; (b) ownership:
        a bubble owned by ANOTHER still-live turn on the same chat is left
        alone. Start of turn: drops only bubbles whose owner is no longer
        live. End of turn: drops the bubble this turn owns (or an
        unowned/legacy one).
        """
        entry = self._progress_bubbles.get(chat_id)
        if entry is None:
            return
        owner = self._progress_bubble_owner.get(chat_id)
        if owner is not None and owner != turn_token:
            if owner in self._live_typing_turns.get(chat_id, ()):
                logger.debug(
                    "progress bubble for chat %s belongs to a live "
                    "overlapping turn; not dropping",
                    chat_id,
                )
                return
        self._progress_bubbles.pop(chat_id, None)
        self._progress_bubble_owner.pop(chat_id, None)
        logger.debug(
            "leftover progress bubble for chat %s dropped (turn boundary)",
            chat_id,
        )
        await self._delete_progress_bubble(chat_id, entry[0])

    async def _delete_progress_bubble(self, chat_id: str, message_id: str) -> None:
        """Best-effort unsend of a dropped bubble. Never raises, bounded to 5 s."""
        try:
            if self._client is None or self._no_credential or not self._auth_token:
                return
            base, err = self._build_send_body(chat_id, "")
            if base is None:
                logger.debug("bubble delete skipped: %s", err)
                return
            # Hub /api/v1/actions is .strict(): only action/params/parameters/
            # session are accepted (anything else -> 400 UNKNOWN_FIELD).
            # Top-level `session` is legacy-mode only; never `accountId`.
            body: Dict[str, Any] = {
                "action": "unsend",
                "params": {"chatId": chat_id, "messageId": message_id},
            }
            if "session" in base and not self._is_bot_token_mode():
                body["session"] = base["session"]
            _client = self._client_for_chat(chat_id) or self._client
            response = await asyncio.wait_for(
                _client.post("/api/v1/actions", json=body), timeout=5.0
            )
            if response.status_code >= 400:
                logger.warning(
                    "progress bubble %s for chat %s could not be deleted "
                    "(HTTP %d); working text may remain visible",
                    log_id(message_id),
                    log_id(chat_id),
                    response.status_code,
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 -- UX cleanup, never propagate
            logger.warning(
                "progress bubble %s for chat %s delete failed: %s",
                log_id(message_id),
                log_id(chat_id),
                exc,
            )

    @staticmethod
    def _extract_message_id(payload: Any) -> Optional[str]:
        """Dig the normalized WAHA message id out of a /api/v1/send response.

        chatlytics v5.4 P7 servers return top-level ``message_id``; older /
        intermediate shapes used ``messageId``; defensive fallbacks dig the
        raw WAHA echo (``waha.id._serialized`` / ``waha.id`` / ``waha.key.id``)
        so the edit-in-place feature degrades to "no edit" rather than
        crashing on a response-shape drift.
        """
        if not isinstance(payload, dict):
            return None
        for key in ("message_id", "messageId"):
            mid = payload.get(key)
            if isinstance(mid, str) and mid:
                return mid
        waha = payload.get("waha")
        if isinstance(waha, dict):
            wid = waha.get("id")
            if isinstance(wid, dict):
                for key in ("_serialized", "id"):
                    ser = wid.get(key)
                    if isinstance(ser, str) and ser:
                        return ser
            elif isinstance(wid, str) and wid:
                return wid
            wkey = waha.get("key")
            if isinstance(wkey, dict):
                kid = wkey.get("id")
                if isinstance(kid, str) and kid:
                    return kid
        return None

    async def _send_progress_bubble(
        self, chat_id: str, owner: Optional[str] = None, metadata: Optional[Dict[str, Any]] = None
    ) -> None:
        """POST the ONE "working…" bubble for ``chat_id`` and memo its id.

        Failure philosophy mirrors :meth:`_send_typing_once`: the bubble is
        a UX affordance — every failure path logs at DEBUG and returns
        without raising, so a flapping gateway can never affect the agent
        turn it decorates. The bubble body carries ``progress: true`` so the
        server suppresses reaction-feedback correlation for it.
        """
        if self._has_pending_progress_bubble(chat_id):
            logger.debug(
                "progress bubble already pending for chat %s; not sending another",
                chat_id,
            )
            return
        if self._client is None or self._no_credential or not self._auth_token:
            logger.debug(
                "progress bubble skipped for chat %s: adapter not connected "
                "or no credential",
                chat_id,
            )
            return
        summon_key = self._summon_key_of(metadata)
        if read_scope.route_closed(summon_key, chat_id):
            return
        body, err = self._build_send_body(chat_id, self.status_bubble_text, metadata)
        if body is None:
            logger.debug("progress bubble skipped: %s", err)
            return
        body["progress"] = True
        _client = self._client_for_turn(chat_id, summon_key)
        # v4.7.4: shield the in-flight POST. If the timer is cancelled while
        # the server is posting the bubble, we must still learn its id -
        # otherwise it is an orphan nobody can ever drop/delete. On
        # cancellation we wait for the POST, record the id, THEN re-raise.
        # The turn is over then, so it waits only _LATE_BUBBLE_WAIT_S: after
        # that a task of its own deletes the bubble once its id is known.
        post_task = asyncio.ensure_future(post_bubble(_client, body))
        cancelled = False
        try:
            try:
                response = await asyncio.shield(post_task)
            except asyncio.CancelledError:
                cancelled = True
                try:
                    response = await asyncio.wait_for(asyncio.shield(post_task), _LATE_BUBBLE_WAIT_S)
                except (asyncio.TimeoutError, asyncio.CancelledError):
                    late = asyncio.ensure_future(self._delete_late_bubble(chat_id, post_task))
                    self._late_bubbles.add(late)
                    late.add_done_callback(self._late_bubbles.discard)
                    raise
        except httpx.RequestError as exc:
            logger.debug(
                "progress bubble transport error for chat %s: %s", chat_id, exc
            )
            if cancelled:
                raise asyncio.CancelledError()
            return
        except Exception:  # noqa: BLE001
            if cancelled:
                raise asyncio.CancelledError()
            raise
        try:
            await self._record_bubble_response(chat_id, owner, response)
        finally:
            if cancelled:
                raise asyncio.CancelledError()

    async def _delete_late_bubble(self, chat_id: str, post_task: "asyncio.Future[Optional[httpx.Response]]") -> None:
        """Delete a bubble whose turn ended before the server said its id. Never raises."""
        try:
            response = await post_task
            payload = response.json() if response is not None and response.status_code == 200 else None
        except (httpx.RequestError, ValueError):
            return
        message_id = self._extract_message_id(payload)
        if message_id:
            await self._delete_progress_bubble(chat_id, message_id)

    async def _record_bubble_response(
        self, chat_id: str, owner: Optional[str], response: Optional[httpx.Response]
    ) -> None:
        if response is None:
            return
        if response.status_code != 200:
            logger.debug(
                "progress bubble send returned HTTP %d for chat %s",
                response.status_code,
                chat_id,
            )
            return
        try:
            payload: Any = response.json()
        except Exception:  # noqa: BLE001
            payload = None
        message_id = self._extract_message_id(payload)
        if not message_id:
            logger.debug(
                "progress bubble response carried no message id for chat %s; "
                "edit-in-place unavailable for this turn",
                chat_id,
            )
            return
        self._store_progress_bubble(chat_id, message_id, owner)
        logger.debug(
            "progress bubble sent for chat %s (message_id=%s)",
            chat_id,
            message_id,
        )

    async def _progress_bubble_timer(
        self,
        chat_id: str,
        stop_event: Optional[asyncio.Event],
        owner: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Wait ``status_bubble_after_s``; if the turn is still running, bubble.

        Spawned by :meth:`_keep_typing` (the only in-turn hook the adapter
        has). When ``stop_event`` fires before the threshold (the common
        fast-turn case) NO bubble is sent and the request stream is
        byte-identical to v4.3.0. Errors never propagate (DEBUG only).
        """
        try:
            if stop_event is not None:
                try:
                    await asyncio.wait_for(
                        stop_event.wait(), timeout=self.status_bubble_after_s
                    )
                    return  # turn finished before the threshold — no bubble
                except asyncio.TimeoutError:
                    pass
            else:
                await asyncio.sleep(self.status_bubble_after_s)
            await self._send_progress_bubble(chat_id, owner, metadata)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 -- UX affordance, never propagate
            logger.debug(
                "progress bubble timer raised for chat %s; continuing",
                chat_id,
                exc_info=True,
            )

    # --- Inbound bot stream (v5.0.0) --------------------------------------

    async def _inbound_loop(self, conn: "_BotConn") -> None:
        """Serve ONE bot's inbound for the adapter's lifetime (pull mode).

        One task per bot (multiplexed bots each get their own socket and
        their own state — one bot's outage never touches another). The
        transport is the WebSocket stream (:mod:`.stream`) with the §3.6
        reconnect contract; there is no other one.

        - upgrade answers 404/426 (no stream route — stream off on the server,
          or an old server): the bot is STOPPED, logged at ERROR once, and
          retried every :data:`_STREAM_FORCED_RETRY_S`; it recovers by itself
          once the server enables the stream. A transient refusal (503
          store/coordination unavailable, 429, 409, 5xx, transport error,
          close 1013) backs off with jitter and retries.
        - close 1012 (deploy drain, token_rotated) → reconnect after
          ``reconnect.after_ms`` (+ jitter); 4409 (superseded/fenced) → long
          escalating backoff (another consumer holds this bot — logged
          loudly); 4401/4403 or HTTP 401/403 → this bot is STOPPED (other
          bots unaffected) and retried every 5 min.

        Never returns while running, never raises except CancelledError.
        """
        tag: str = "" if conn.is_primary else f"[{conn.label} fp={conn.fp}] "

        attempt: int = 0
        superseded_streak: int = 0
        duplicate_streak: int = 0
        unavailable_logged: bool = False
        last_failure: Optional[str] = None
        max_inflight: Optional[int] = None

        def _on_cursor(c: str) -> None:
            conn.cursor = c

        def _on_open(hello: Dict[str, Any]) -> None:
            nonlocal unavailable_logged
            unavailable_logged = False  # the next outage is a new episode
            if conn.down_alerted is not None:
                logger.warning(
                    "%schatlytics inbound: bot fp=%s is receiving again after %d min without a stream",
                    tag, conn.fp, (conn.down_s() or 0) // 60,
                )
            conn.down_from = conn.down_alerted = None
            if conn.set_transport("stream", f"conn_id={hello.get('conn_id')}"):
                logger.info(
                    "%schatlytics inbound: STREAM connected (conn_id=%s, "
                    "max_inflight=%s)",
                    tag,
                    hello.get("conn_id"),
                    hello.get("max_inflight"),
                )

        async def _on_envelope(env: Dict[str, Any]) -> Optional["asyncio.Future[None]"]:
            progress: Dict[str, Any] = {}
            try:
                await self._dispatch_envelope(env, conn, progress=progress)
                return progress.get("taken")
            except BaseException as exc:
                # chatlytics-hermes#61: as inbound._handle does for a webhook. Once handle_message has the
                # event the host may hold it, so forgetting it from there on would run it twice.
                if progress.get("message") and not progress.get("dispatched"):
                    if progress.get("key"):
                        forget_delivery(self, progress["key"])
                    if isinstance(exc, asyncio.CancelledError):
                        mark_not_delivered(exc)
                raise

        # Read here, not in _BotConn: a reload builds the new adapter while the old one still runs.
        conn.dedupe.unacked = unacked.Unacked(unacked.path_for(conn.fp))
        conn.down_from, conn.down_alerted = time.monotonic(), None
        while self._running:
            client = conn.client
            if client is None:
                return  # teardown race — disconnect() owns the rest
            try:
                outcome: StreamOutcome = await run_stream_once(
                    base_url=self.base_url,
                    token=conn.token,
                    user_agent=USER_AGENT,
                    cursor=conn.cursor or None,
                    dedupe=conn.dedupe,
                    on_envelope=_on_envelope,
                    on_cursor=_on_cursor,
                    on_open=_on_open,
                    caps=[_STREAM_CAPS],
                    max_inflight=max_inflight,
                    should_run=lambda: self._running,
                    log_tag=tag,
                    lane=conn.lane,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 -- the loop must never die
                logger.exception("%sstream attempt raised unexpectedly; backing off", tag)
                outcome = StreamOutcome(error=f"unexpected {type(exc).__name__}")
            if not self._running:
                return
            if conn.down_from is None:
                conn.down_from = time.monotonic()

            if outcome.unavailable:
                conn.set_transport(
                    "stopped",
                    f"server has no stream route (HTTP {outcome.http_status}); "
                    f"retrying every {_STREAM_FORCED_RETRY_S:.0f}s",
                )
                # ONE loud line per episode; repeats stay at DEBUG.
                (logger.debug if unavailable_logged else logger.error)(
                    "%schatlytics inbound: bot fp=%s is NOT receiving — the "
                    "server has no stream route (HTTP %d). Retrying every %.0fs; "
                    "enable the bot stream on the chatlytics server.",
                    tag,
                    conn.fp,
                    outcome.http_status,
                    _STREAM_FORCED_RETRY_S,
                )
                unavailable_logged = True
                self._alert_stream_down(conn, tag, outcome.describe())
                attempt = 0
                await asyncio.sleep(_STREAM_FORCED_RETRY_S)
                continue

            if outcome.auth_rejected:
                conn.set_transport("stopped", f"token rejected ({outcome.describe()})")
                logger.error(
                    "%s%sbot fp=%s token REJECTED by the stream (%s) — this bot "
                    "is stopped (other bots unaffected); retrying every %.0fs. "
                    "%s Update the token in the profile config and restart the "
                    "gateway.",
                    _LOAD_FAIL_PREFIX + " " if conn.is_primary else "",
                    tag,
                    conn.fp,
                    outcome.describe(),
                    _STREAM_AUTH_RETRY_S,
                    map_connect_error(status_code=401),
                )
                await asyncio.sleep(_STREAM_AUTH_RETRY_S)
                attempt = 0
                continue

            # A normal / transient ending: reconnect.
            if outcome.connected_s >= HEALTHY_RESET_S:
                attempt = 0
            if outcome.duplicate_consumer:
                duplicate_streak += 1
                # ONE loud line per episode; later refusals stay at DEBUG so a
                # long wait cannot flood the log.
                (logger.warning if duplicate_streak == 1 else logger.debug)(
                    "%schatlytics stream REFUSED for bot fp=%s: another gateway "
                    "is already consuming this bot token (409 duplicate_consumer). "
                    "Two gateways are running for one bot -- stop one. Backing "
                    "off (60s doubling to 10min); will take over when the other "
                    "one stops.",
                    tag,
                    conn.fp,
                )
            elif outcome.hello or outcome.close_code is not None:
                duplicate_streak = 0
            if outcome.close_code == CLOSE_SUPERSEDED:
                superseded_streak += 1
                logger.warning(
                    "%schatlytics stream SUPERSEDED (4409) for bot fp=%s — another "
                    "consumer connected with this token (two gateways running "
                    "for one bot?). Backing off before reclaiming (streak %d).",
                    tag,
                    conn.fp,
                    superseded_streak,
                )
            elif outcome.connected_s >= HEALTHY_RESET_S:
                superseded_streak = 0
            if outcome.close_code == CLOSE_SLOW_CONSUMER:
                max_inflight = max(1, (max_inflight or 32) // 2)
            delay = reconnect_delay(outcome, attempt, superseded_streak, duplicate_streak)
            attempt += 1
            failure = outcome.describe()
            if outcome.hello:
                conn.set_transport("stream", f"reconnecting after {failure}")
                logger.info(
                    "%schatlytics stream disconnected (%s, up %.0fs) — "
                    "reconnecting in %.1fs",
                    tag,
                    failure,
                    outcome.connected_s,
                    delay,
                )
                last_failure = None
            else:
                conn.set_transport(
                    "starting" if conn.transport == "starting" else conn.transport,
                    f"stream attempt failed: {failure}",
                )
                cls = failure.split(" (")[0]
                log = logger.warning if cls != last_failure else logger.debug
                log(
                    "%schatlytics stream attempt failed: %s — retrying in %.1fs "
                    "(transient)",
                    tag,
                    failure,
                    delay,
                )
                last_failure = cls
            self._alert_stream_down(conn, tag, failure)
            await asyncio.sleep(delay)

    def _alert_stream_down(self, conn: "_BotConn", tag: str, failure: str) -> None:
        """One ERROR once the stream has been down for a while, then a reminder (chatlytics-hermes#41).

        Not called for a rejected token: that logs its own ERROR on every retry.
        """
        now = time.monotonic()
        if conn.down_from is None or now - conn.down_from < _STREAM_DOWN_ALERT_S:
            return
        if conn.down_alerted is not None and now - conn.down_alerted < _STREAM_DOWN_REPEAT_S:
            return
        conn.down_alerted = now
        logger.error(
            "%schatlytics inbound: bot fp=%s has had NO stream for %d min, so it receives no messages. Last "
            "failure: %s. It keeps retrying by itself; check that the chatlytics server is reachable.",
            tag, conn.fp, (conn.down_s() or 0) // 60, failure,
        )

    def _start_session_watch(self, conn: "_BotConn", inbound: "asyncio.Task") -> None:
        """Watch the bot's WhatsApp connection for as long as its inbound task lives."""
        watch = asyncio.create_task(self._watch_session(conn))
        inbound.add_done_callback(lambda _t: watch.cancel())

    async def _watch_session(self, conn: "_BotConn") -> None:
        """An ERROR while the bot's own WhatsApp connection is down, repeated hourly (chatlytics-hermes#41).

        Reads ``session_status`` of ``GET /api/v1/bot/me``. Silent when the server doesn't send it, when its
        last check is old (a paused session's is), and for MUTED or UNKNOWN: none of them says it is down.
        """
        tag: str = "" if conn.is_primary else f"[{conn.label} fp={conn.fp}] "
        down_from: Optional[float] = None
        alerted: Optional[float] = None
        while True:
            await asyncio.sleep(_SESSION_CHECK_S)
            if conn.down_from is not None or conn.client is None:
                down_from = None
                continue  # no stream: that has its own alert
            try:
                resp = await asyncio.wait_for(conn.client.get("/api/v1/bot/me"), timeout=30.0)
                me = resp.json() if resp.status_code == 200 else {}
                state = me.get("session_status")
                if conn.is_primary:
                    await self._note_home_channel(me)
            except Exception as exc:  # noqa: BLE001 -- a check must never hurt the bot
                logger.debug("%sWhatsApp connection check failed: %s", tag, type(exc).__name__)
                state = None
            if not isinstance(state, dict) or state.get("stale") is not False:
                down_from = None  # two in a row, or it would count the time nobody knew as down
                continue
            now = time.monotonic()
            if state.get("connected") is True:
                if alerted is not None:
                    logger.warning("%schatlytics: the WhatsApp connection of bot fp=%s is up again", tag, conn.fp)
                down_from = alerted = None
            elif state.get("status") in _SESSION_DOWN:
                if down_from is None:
                    down_from = now
                elif alerted is None or now - alerted >= _STREAM_DOWN_REPEAT_S:
                    alerted = now
                    logger.error(
                        "%schatlytics: the WhatsApp connection of bot fp=%s is DOWN (%s, for at least %d min), so it "
                        "receives and sends nothing. Check the bot's WhatsApp session in chatlytics; it may need to "
                        "be started or linked again with the QR code.",
                        tag, conn.fp, state["status"], (now - down_from) // 60,
                    )
            else:
                down_from = None

    def inbound_status(self) -> List[Dict[str, Any]]:
        """Per-bot inbound transport report (no secrets — fingerprints only)."""
        out: List[Dict[str, Any]] = []
        for c in self._conns:
            out.append(
                {
                    "bot": c.label,
                    "fp": c.fp,
                    "primary": c.is_primary,
                    "transport": c.transport,
                    "since": int(c.transport_since),
                    "detail": c.transport_detail,
                    "down_s": c.down_s(),
                    "configured": self.transport,
                }
            )
        return out

    async def _dispatch_envelope(
        self, env: Dict[str, Any], conn: Optional["_BotConn"] = None, *, replay: bool = False,
        progress: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Translate one InboundEnvelope -> MessageEvent and dispatch it.

        v4.6.0 (MULTIBOT): ``conn`` is the bot connection this envelope
        ARRIVED on — the receiving stream loop, which is the authoritative
        and unambiguous discriminator. We deliberately do NOT read
        ``env["bot_token"]`` for this: it is a plaintext secret we must never
        handle or risk logging (chatlytics INV-02), and the loop already
        knows the answer without it.

        The binding is recorded BEFORE dispatch, next to (and for the same
        reason as) :meth:`register_chat_session` — so the reply, whichever
        harness path emits it, goes out under the bearer of the bot that
        received the message. ``conn=None`` (webhook transport, tests,
        ``retry_last`` replays) falls back to the primary bot, which is the
        pre-v4.6.0 behavior.

        InboundEnvelope shape (chatlytics v4.0 bot-updates contract)::

            { bot_token, session_id, chat_type: "dm"|"group"|"newsletter",
              entity_jid, sender_jid, text, dispatch:{reason,god_mode}, ts }

        We reuse the existing :func:`inbound.normalize_payload` by building
        the webhook-shaped ``body`` it already understands, then thread the
        WAHA session via :meth:`register_chat_session` (every envelope
        carries ``session_id``) so the outbound reply resolves the correct
        session.

        v4.3.0 (chatlytics v5.4 P6 — control envelopes): each envelope MAY
        now carry a ``kind`` discriminator. Routing rules (wire contract,
        FIXED — keep in lockstep with the chatlytics server):

        - absent ``kind`` OR ``kind == "message"`` → the existing message
          path below, byte-for-byte (plus the retry_last memo record).
        - ``kind == "control"``      → :meth:`_handle_control_envelope`.
        - any other ``kind``         → log once + IGNORE (forward-compat).
          NEVER dispatched as message text to the agent.

        Control envelopes ride the same seq space and are acked exactly
        like message envelopes (the stream worker acks each one).
        """
        # v4.6.0 (MULTIBOT): bind the chat to its bot FIRST — before the kind
        # branch — so CONTROL envelopes (/new, /stop, /retry, /approve) reply
        # on the right connection too. Those paths emit user-visible text via
        # the same chat_id-keyed send path as a normal reply, so binding only
        # on the message branch would leave them egressing from the primary
        # bot's WhatsApp account.
        if self._inbound_closed:
            raise NotTaken("the gateway is stopping")
        chat_key = env.get("entity_jid")
        kind = env.get("kind")
        # Before anything that a message to answer does. See group_context.py. Keep in sync with inbound.py.
        if kind in (None, "message") and group_context.is_context(env):
            self._group_context.add(
                conn.fp if conn is not None else None, chat_key, sender=env.get("sender_jid"),
                text=env.get("agent_text") or env.get("text"), message_id=env.get("message_id"), ts=env.get("ts"),
                note=rendezvous.note(env),
            )
            return
        # chatlytics#956: a summon runs alongside the chat's other turns and sends with its own bearer
        # (_client_for_turn), so it must not move the chat's other sends to its bot. DO NOT REMOVE.
        is_summon = kind in (None, "message") and env.get("trigger_source") == FROM_ME
        if isinstance(chat_key, str) and not (is_summon and chat_key in self._chat_bot):
            self._bind_chat_bot(chat_key, conn)
        session_of_env = env.get("session_id")
        if conn is not None and kind in (None, "message") and not is_summon and isinstance(session_of_env, str) and session_of_env:
            self._note_envelope_session(conn, session_of_env)

        # How far this envelope got, for a caller that is cancelled (chatlytics-hermes#61).
        progress = {} if progress is None else progress
        progress["message"] = True
        if kind is not None and kind != "message":
            if kind == "control":
                # chatlytics#451: a held media turn was received BEFORE this
                # control (/stop, /new ...), so it must reach core first.
                # Those of the bot's other chats too, see _handle_or_coalesce.
                await self._flush_held_media(conn=conn)
                # chatlytics-hermes#122: one that is cut off runs again when the server re-sends it. DO NOT add
                # new_conversation or retry_last: they could end a new conversation, or run a turn twice.
                progress["dispatched"] = env.get("action") not in ("stop", "question_resolved")
                try:
                    await self._handle_control_envelope(env)
                finally:
                    # After it: until then the running turn could still add files.
                    if env.get("action") in ("stop", "new_conversation"):
                        self._drop_queued_files(env, conn)
            else:
                self._warn_unknown_control(
                    f"kind={kind!r}",
                    "envelope with unknown kind %r — ignoring "
                    "(forward-compat; NOT dispatched as message text)",
                    kind,
                )
            return

        # v4.3.0: record the last normal message per chat so a subsequent
        # ``retry_last`` control envelope can re-dispatch it. Recorded
        # BEFORE dispatch on purpose: a turn that crashes mid-dispatch is
        # exactly what /retry exists to re-run.
        self._remember_last_message(env)

        body = envelope_to_body(env)
        # Thread the WAHA session BEFORE dispatch so the reply path resolves
        # it. InboundEnvelope always carries session_id.
        # chatlytics#956: a summon names its own session (_build_send_body), so it must not change
        # what the chat's other turns send on the legacy path. DO NOT REMOVE.
        if not is_summon or body["chatId"] not in self._chat_session_map:
            self.register_chat_session(body["chatId"], body["session"])
        event = normalize_payload(body, self.platform, build_source=self.build_source)
        if conn is not None:
            body[TURN_BOT_KEY] = conn.fp  # the event's raw_message, which every later copy shares
        # chatlytics-hermes#51: the same message from the webhook and the stream
        # is one turn. A /retry replay re-runs a message on purpose, so it is never a duplicate.
        dkey = delivery_key(
            env.get("entity_jid"),
            env.get("message_id"),
            env.get("trigger_source"),
            0 if conn is None or conn.index == 0 else conn.index,
            edited=env.get("edited"),
            ts=env.get("ts"),
            session=env.get("session_id"),
        )
        if not replay and is_duplicate_delivery(self, dkey):
            logger.info(
                "envelope: duplicate message id %r in chat %s -- not dispatched",
                log_id(env.get("message_id")),
                log_id(env.get("entity_jid")),
            )
            return
        progress["key"] = None if replay else dkey
        # #3 OWNER TAGGING step 1 — cut typed lookalike markers from the RAW
        # text NOW, before the "[<sender id>] " prefix below is added (after
        # it, a typed marker is no longer at the start of line 1 and the
        # anchored match misses it). Step 2 (apply_owner_tagging) runs after
        # the media block.
        event = neutralize_event_text(
            event, getattr(self.config, "extra", None) or {}
        )
        event = apply_typed_answer(event, env, getattr(self.config, "extra", None) or {}, sender_authenticated=True)

        # Identity bridge (opt-in): prefix the message text with the sender's
        # authoritative platform id so the agent always sees WHO is speaking —
        # the envelope's sender_jid is the platform truth (display names are
        # spoofable and often absent). Gated by CHATLYTICS_INJECT_SENDER_IDS /
        # extra.inject_sender_ids so only opted-in profiles change behavior.
        if getattr(self, "inject_sender_ids", False):
            _sid = body.get("senderId")
            _txt = getattr(event, "text", "") or ""
            # hermes-agent knows a command by its leading "/". DO NOT put the id in front of one.
            if _sid and _txt and not _txt.startswith("/"):
                try:
                    event.text = f"[{_sid}] {_txt}"
                except Exception:  # frozen MessageEvent — rebuild a copy
                    import dataclasses as _dc

                    event = _dc.replace(event, text=f"[{_sid}] {_txt}")

        # Media markers (opt-in): make "this message carried a file" visible to
        # the agent. Appended at the END so the sender-id prefix stays first.
        # The media bytes stay out-of-band (envelope carries no URL by design).
        if getattr(self, "inject_media_markers", False) and env.get("has_media"):
            _mtype = str(env.get("media_type") or "media")
            _mid = env.get("message_id")
            _marker = f"[media: {_mtype}" + (f" | id: {_mid}" if _mid else "") + "]"
            _cur = getattr(event, "text", "") or ""
            _new = (f"{_cur}\n{_marker}" if _cur else _marker)
            try:
                event.text = _new
            except Exception:  # frozen MessageEvent — rebuild a copy
                import dataclasses as _dc2

                event = _dc2.replace(event, text=_new)

        # #3 OWNER TAGGING step 2 — keep in sync with
        # inbound.make_webhook_handler. Runs AFTER the sender-id /
        # media-marker blocks so "[owner reply] " is the leading token (raw
        # text was already neutralized in step 1; re-neutralizing here is a
        # no-op on our own prefixes). The decision reads ONLY the hub-delivered
        # sender_jid (authenticated: this envelope arrived under the bot
        # bearer) — never the text. retry_last replays re-run this on the
        # memoized raw envelope, and the transform is idempotent, so no
        # double tag. See owner.py for the full contract.
        event = apply_owner_tagging(
            event,
            getattr(self.config, "extra", None) or {},
            sender_authenticated=True,
        )
        # #5 OWNER ACCESS — same identity decision as tagging, applied to the
        # gateway's admission: an owner can no longer be dropped because a
        # process-level GATEWAY_ALLOW_ALL_USERS is invisible to a multiplexed
        # profile. Non-owners are untouched. Keep in sync with inbound.py.
        _owner_pinned = apply_owner_access(
            event,
            getattr(self.config, "extra", None) or {},
            sender_authenticated=True,
        )

        # v4.5.0 (chatlytics v5.4 P8): per-channel prompt injection.
        # ``MessageEvent.channel_prompt`` is the harness's NATIVE per-turn
        # ephemeral system-prompt channel — the runner combines it into the
        # per-turn system prompt at API call time and NEVER persists it to
        # the transcript. The chatlytics server's bot_module_config
        # "channel-prompts" module is the source of ``env["channel_prompt"]``
        # (an additive MESSAGE-envelope field, absent when none configured);
        # the local config.yaml ``channel_prompts`` map (resolved via the
        # harness's resolve_channel_prompt) is the fallback. retry_last
        # replays stay correct automatically: the memoized envelope carries
        # the field, so a re-dispatch re-runs this exact block.
        cp = env.get("channel_prompt")
        if not (isinstance(cp, str) and cp.strip()):
            try:
                from gateway.platforms.base import resolve_channel_prompt

                cp = resolve_channel_prompt(
                    getattr(self.config, "extra", None) or {}, body["chatId"]
                )
            except Exception as exc:  # noqa: BLE001 -- harness-drift tolerance
                # v4.5.1 (review-d3 H7): version drift is operator-relevant —
                # the local channel_prompts config silently never applies.
                # WARNING once (warn-once dedup), DEBUG thereafter.
                self._warn_unknown_control(
                    "channel_prompt:resolver_unavailable",
                    "channel-prompt config fallback unavailable: "
                    "gateway.platforms.base.resolve_channel_prompt missing or "
                    "raised (%s: %s) — hermes-agent version drift; local "
                    "channel_prompts config will NOT apply",
                    type(exc).__name__,
                    exc,
                )
                cp = None
        # chatlytics#956: a turn the owner summoned from their own number gets
        # its facts here, on the per-turn prompt channel, and NOT on event.text
        # or event.metadata. See trigger_context.py. The memoized envelope keeps
        # the field, so retry_last re-renders it.
        # chatlytics#952: if the memory strip cannot run, the turn does not run.
        # See memory_strip.py. Keep in sync with inbound.py. DO NOT REMOVE.
        refusal = memory_strip.summon_refusal(env)
        if refusal:
            self._summon_refused(env, refusal, conn)
            return
        # chatlytics#956: the turn's read scope, from this envelope, and its own Hermes session
        # (the scope key is source.thread_id, so it inherits no earlier turn). See read_scope.py.
        # Keep in sync with inbound.py. DO NOT REMOVE.
        summon_scope = None
        if is_summon:
            summon_scope, why = await self._open_summon(env, event, conn, replay=replay)
            if summon_scope is None:
                if why:
                    self._summon_refused(env, why, conn)
                return
        cp = with_trigger_context(
            cp, env, summon_scope.key if summon_scope else None,
            read_scope.summon_read_prefix() if summon_scope else None,
            memory_shared=bool(summon_scope and summon_scope.owner_memory),
        )
        # chatlytics#956: any other turn reads only its own chat on this bot's session, except the
        # owner's own DM with the bot. Reads only: see read_scope.open_chat_turn. Keep in sync with
        # inbound.py. DO NOT REMOVE.
        if not is_summon:
            cp = read_scope.with_chat_limit(cp, read_scope.open_chat_turn(
                env, event, getattr(self.config, "extra", None) or {}, authenticated=True,
                own_session=conn.own_session if conn is not None and conn.own_session_confirmed else None,
                adapter=self,
            ))
        # hasattr guard = harness-drift tolerance (older MessageEvent
        # dataclasses without the field must not grow a stray attribute).
        if isinstance(cp, str) and cp.strip():
            if hasattr(event, "channel_prompt"):
                event.channel_prompt = cp.strip()
            else:
                # v4.5.1 (review-d3 H7): a configured prompt was DROPPED —
                # name the missing attribute so the operator knows why.
                self._warn_unknown_control(
                    "channel_prompt:event_attr_missing",
                    "MessageEvent has no channel_prompt attribute "
                    "(hermes-agent too old for per-channel prompts) — the "
                    "configured channel prompt was dropped for chat %s",
                    body["chatId"],
                )
        # chatlytics#952: any chat but the owner's own DM runs without the owner's memory, or not
        # at all, unless the owner opted in. Checked on the final prompt. See memory_strip.chat_refusal. Keep in sync
        # with inbound.py. DO NOT REMOVE.
        if not is_summon:
            refusal = memory_strip.chat_refusal(
                env, event, getattr(self.config, "extra", None) or {}, authenticated=True,
            )
            if refusal:
                memory_strip.log_chat_refused(body["chatId"], refusal)
                return

        # #5: a refusal must never be silent — WARN with the reason before the
        # gateway (which logs only "Unauthorized user") drops it.
        admitted = report_gateway_refusal(
            self,
            event,
            getattr(self.config, "extra", None) or {},
            sender_authenticated=True,
            pinned=_owner_pinned,
        )
        # A picture, video or document as a file, not as an address that needs the bot's token (see pictures.py). Last, so a
        # turn that is refused fetches nothing, and before "dispatched", so a message whose connection drops
        # meanwhile is sent again. Not for a summon: that message is on the owner's session, which this
        # bot's token can't read.
        if pictures.is_unopened(env):
            event = pictures.say_unopened(event, env)
        elif admitted is not False and not is_summon and pictures.is_file(env):
            client = conn.client if conn is not None else self._client_for_chat(body["chatId"])
            # A /retry of a file isn't the stream's current envelope, so it has no say over the ones that wait.
            with conn.lane.downloading() if conn is not None and not replay else contextlib.nullcontext() as cut:
                event = await pictures.attach_file(event, env, client, cut=cut)
        if self._inbound_closed:  # meanwhile: a file can take seconds
            raise NotTaken("the gateway is stopping")
        # A summon has its own reads, and a command isn't a turn. One the host will refuse must not use the messages up.
        if admitted is not False and not is_summon and not _is_command_text(getattr(event, "text", None)):
            group_context.mark_takes(event, body, env.get("message_id") or True)
            rendezvous.add_note(event, env)
        progress["dispatched"] = True
        progress["taken"] = await self._handle_or_coalesce(event, env, conn, replay=replay)

    # --- Media + follow-up text coalescing (chatlytics#451) ----------------

    async def _handle_or_coalesce(
        self, event: Any, env: Dict[str, Any], conn: Optional["_BotConn"], *, replay: bool = False
    ) -> Optional["asyncio.Future[None]"]:
        """Hand ``event`` to core, folding a media message and the text that
        follows it, or a few quick texts, into ONE turn.

        WHY: a video and the text the owner sends right after it ("forward
        this to X") reached the agent as two turns, and it answered twice.
        hermes-agent merges a follow-up into the pending turn only for a PHOTO
        burst (gateway/run_busy.py ``_queue_or_replace_pending_event``); video,
        voice and document follow-ups deliberately get their own turn. On this
        transport every event is TEXT anyway (the media rides in agent_text),
        so core cannot tell the pair apart.

        HOW: an envelope with ``has_media`` is HELD for ``media_coalesce_s``.
        If a text-only envelope from the same sender, in the same chat, on the
        same bot connection arrives inside that window, the two are dispatched
        as one event: the text's event, with the media's text appended. If
        nothing arrives, the media goes alone when the window ends. A second
        media message releases the first one on its own (unchanged behaviour
        for media bursts).

        TEXT (chatlytics-hermes#65): two texts sent 0.3 s apart were two turns, and
        the second was answered without the first. A text waits ``text_coalesce_s``
        (default 0.8 s) for another one from the same sender; each new one starts the
        wait again, up to ``_TEXT_BURST_MAX_S`` in all. The first text's event is the
        base. Not merged: an edit, an owner's summon
        (it has its own session and read scope), a /retry, or one with another
        channel prompt. Anything else that arrives in the chat releases the held text
        first, so the order in the chat stays.

        The envelope timestamp is the server's routing time, not WhatsApp's,
        so the window is measured here, on arrival. disconnect() releases anything
        still held. Text that is a slash command or a plaintext gateway command is
        never merged.

        ACK: a held message is acknowledged when core has it. Until then this returns
        a future for that. So a stop or a crash inside the window loses nothing: the
        server sends it again. DO NOT let a command or a control run while anything of
        the same bot is held: acknowledgements are cumulative, so its own would wait
        too, and a ``/restart`` that comes again after the restart restarts forever.
        """
        key = self._coalesce_key(env, conn)
        if key is None:
            await self.handle_message(event)
            return None
        has_media = bool(env.get("has_media"))
        # The event, not env["text"]: that still has the server's line in front of a typed /approve (#139).
        command = not has_media and _is_command_text(getattr(event, "text", None))
        alone = replay or command or bool(env.get("edited")) or env.get("trigger_source") == FROM_ME
        for other in [k for k, h in self._held_media.items()
                      if k != key and k[:2] == key[:2] and not h.env.get("has_media")]:
            await self._release_now(other)
        if alone:
            await self._flush_held_media(conn=conn, but=key)
        since = time.monotonic()
        taken: List["asyncio.Future[None]"] = []
        held = self._held_media.get(key)
        if held is None:
            pass
        elif not (has_media or command) and held.env.get("has_media"):
            self._drop_held(key)
            taken = held.taken
            event = _merge_media_and_text(held.event, event)
        elif (
            has_media
            or alone
            or getattr(event, "channel_prompt", None) != getattr(held.event, "channel_prompt", None)
        ):
            # A slash command or plaintext gateway command must reach core on its
            # own (args and phrase matching read the whole text): never merged.
            await self._release_now(key)
        else:
            self._drop_held(key)
            taken = held.taken
            event, since = _merge_texts(held.event, event), held.since
            env = _merge_text_envs(held.env, env)
            self._remember_last_message(env)  # /retry repeats all of it
        if has_media:
            wait = self.media_coalesce_s
        else:
            wait = 0.0 if alone else min(self.text_coalesce_s, since + _TEXT_BURST_MAX_S - time.monotonic())
        if wait <= 0:
            try:
                await self.handle_message(event)
            finally:
                _mark_taken(taken)
            return None
        mine: "asyncio.Future[None]" = asyncio.get_running_loop().create_future()
        timer = asyncio.ensure_future(self._release_held_media(key, event, wait))
        self._held_media[key] = _Held(event, timer, env, since, [*taken, mine])
        return mine

    async def reauthorize_native_roles(self, source: Any) -> bool:
        """hermes >= 0.22.5 native-admission hook for a pinned owner (#5).

        Called by ``gateway/session_ingress_context.reauthorize_roles`` when an
        event carries ``role_authorized`` (set only by ``apply_owner_access``)
        and the sender is not otherwise allowlisted. Without this hook the
        gateway refuses the owner with ``permission_denied``.
        """
        return reauthorize_owner_role(
            source, getattr(self.config, "extra", None) or {}
        )

    def _coalesce_key(
        self, env: Dict[str, Any], conn: Optional["_BotConn"]
    ) -> Optional[tuple]:
        # Not running: disconnect() has flushed (or is flushing); nothing may
        # be held after that or it would be lost.
        if max(self.media_coalesce_s, self.text_coalesce_s) <= 0 or not self._running:
            return None
        chat, sender = env.get("entity_jid"), env.get("sender_jid")
        if not (isinstance(chat, str) and chat and isinstance(sender, str) and sender):
            return None
        # The session too: a chat that two sessions see is answered from the one it came through.
        return (id(conn) if conn is not None else None, chat, sender, env.get("session_id"))

    async def _release_held_media(self, key: tuple, event: Any, wait: float) -> None:
        await asyncio.sleep(wait)
        held = self._held_media.get(key)
        if held is None or held.event is not event:
            return
        del self._held_media[key]
        try:
            await self.handle_message(event)
        except Exception:  # noqa: BLE001 -- a background release must not die silently
            logger.exception("held turn failed to dispatch")
        finally:
            _mark_taken(held.taken)

    async def _flush_held_media(self, conn: Optional["_BotConn"] = None, but: Optional[tuple] = None) -> None:
        """Dispatch held turns now, in arrival order: all, or one bot's. ``but`` stays. Never raises."""
        for k in [k for k in self._held_media if k != but and (conn is None or k[0] == id(conn))]:
            await self._release_now(k)

    def _close_inbound(self) -> None:
        """The host takes no more messages: leave what is held to the server, which sends it again."""
        self._inbound_closed = True
        if self._held_media:
            logger.info("%d message(s) not handed over before the stop: the server sends them again", len(self._held_media))
        for key in list(self._held_media):
            held = self._drop_held(key)
            for future in held.taken if held is not None else ():
                future.cancel()

    async def stop_inbound(self) -> None:
        """hermes-agent 1.0.8 calls this before it stops taking messages. Sending still works after it.

        DO NOT hand over what is held here: the host already refuses new turns and says so in the chat.
        The host cancels this after 10 s, and disconnect() then finishes it.
        """
        if self.inbound_mode != "longpoll":
            return
        self._close_inbound()
        tasks = [t for t in (self._poll_task, *(c.task for c in self._conns[1:])) if t is not None and not t.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def set_message_handler(self, handler: Any) -> None:
        """None: the host is stopping. A host without :meth:`stop_inbound` only says it this way."""
        super().set_message_handler(handler)
        if handler is None:
            self._close_inbound()
        else:
            self._inbound_closed = False

    def holds_unadmitted_input(self) -> bool:
        """The host's question before it stops because nothing happens: does a message wait here that it doesn't know?"""
        return bool(self._held_media)

    def _drop_held(self, key: tuple) -> Optional[_Held]:
        held = self._held_media.pop(key, None)
        if held is not None:
            held.timer.cancel()
        return held

    async def _release_now(self, key: tuple) -> None:
        held = self._drop_held(key)
        if held is None:
            return
        try:
            await self.handle_message(held.event)
        except Exception:  # noqa: BLE001 -- must not stop the message that released it
            logger.exception("held turn failed to dispatch at flush")
        finally:
            _mark_taken(held.taken)

    # --- Control envelopes (v4.3.0 — chatlytics v5.4 P6) -------------------

    def _remember_last_message(self, env: Dict[str, Any]) -> None:
        """Record ``env`` as the last normal message for its chat (LRU-bounded).

        Keyed by ``entity_jid`` (the chat key per the v5.4 control
        contract). The stored value is a shallow copy of the envelope —
        the minimal unit ``retry_last`` needs, because re-dispatch feeds
        it straight back through :meth:`_dispatch_envelope` (same
        normalization, session-threading, and handle_message path as the
        original delivery). Bounded at :data:`_LAST_MESSAGE_MEMO_MAX`
        chats, one (the last) message per chat.
        """
        chat_id = env.get("entity_jid")
        if not isinstance(chat_id, str) or not chat_id:
            return
        self._last_message_memo[chat_id] = dict(env)
        self._last_message_memo.move_to_end(chat_id)
        while len(self._last_message_memo) > _LAST_MESSAGE_MEMO_MAX:
            self._last_message_memo.popitem(last=False)

    def _warn_unknown_control(self, dedup_key: str, msg: str, *args: Any) -> None:
        """WARNING once per distinct unknown kind/action; DEBUG thereafter.

        Keeps the forward-compat ignore path from spamming one WARNING per
        envelope when a newer chatlytics server emits values this plugin
        predates. The dedup set is capped (``_UNKNOWN_CONTROL_WARN_CAP``)
        so unbounded distinct unknown values cannot grow memory; past the
        cap every occurrence logs WARNING again (noisy beats silent).
        """
        if dedup_key in self._unknown_control_warned:
            logger.debug(msg, *args)
            return
        if len(self._unknown_control_warned) < _UNKNOWN_CONTROL_WARN_CAP:
            self._unknown_control_warned.add(dedup_key)
        logger.warning(msg, *args)

    def _control_event(self, env: Dict[str, Any], text: str) -> Any:
        """Build a MessageEvent (for its SessionSource) from a control envelope.

        Shares :func:`envelope_to_body` with :meth:`_dispatch_envelope`
        (v4.5.1 review-d3 X20 dedup — previously two hand-kept copies) so
        the SessionSource — and therefore the session key — derived for a
        control envelope is IDENTICAL to the one the chat's normal messages
        produce. ``text`` is cosmetic (the event is never dispatched to the
        agent; it only feeds harness APIs that take an event/source).
        """
        return normalize_payload(
            envelope_to_body(env, text=text), self.platform, build_source=self.build_source
        )

    def _control_session_key(self, source: Any) -> str:
        """Hermes session key for ``source`` — same derivation as inbound.

        The key itself always comes from the host (never composed here):
        ``_source_session_key``, the way hermes-agent's guide for platforms names, and on 0.14,
        which has none, ``build_session_key`` with this adapter's two config flags.
        ``test_the_control_key_is_the_key_base_handle_message_computes`` fails CI if the
        host's keying and this one ever differ (chatlytics-hermes#55).
        """
        host_key = getattr(self, "_source_session_key", None)
        if callable(host_key):
            return host_key(dataclasses.replace(source))  # a copy: the host writes the profile into it
        extra = getattr(self.config, "extra", None) or {}
        return build_session_key(  # hermes-agent 0.14
            source,
            group_sessions_per_user=extra.get("group_sessions_per_user", True),
            thread_sessions_per_user=extra.get("thread_sessions_per_user", False),
        )

    def _gateway_runner(self) -> Any:
        """Best-effort handle on the HermesGateway runner instance.

        The gateway wires ``adapter.set_message_handler(self._handle_message)``
        at startup (gateway/run.py), so the bound method's ``__self__`` IS
        the runner. Used (behind ``hasattr`` feature-detection, never
        required) to reach the runner's own /new and /stop machinery —
        the ONLY code that can fully reset a conversation (session-store
        rotation alone leaves the runner's cached AIAgent, which holds the
        in-memory conversation history, alive). Returns ``None`` when no
        handler is set (tests, partial wiring) — callers degrade gracefully.
        """
        return getattr(getattr(self, "_message_handler", None), "__self__", None)

    async def _handle_control_envelope(self, env: Dict[str, Any]) -> None:
        """Route one ``kind=="control"`` envelope to its action handler.

        Control envelope shape (chatlytics v5.4 wire contract)::

            { kind: "control",
              action: "new_conversation" | "stop" | "retry_last",
              bot_token, session_id, chat_type, entity_jid, sender_jid, ts,
              trigger_actor?: "owner" | "contact" | "api" }

        The chat key is ``entity_jid``. ``trigger_actor`` says who gave the command; missing or
        unknown counts as ``contact`` (issue #25). Unknown actions are logged once and
        IGNORED (forward-compat) — never dispatched as message text.
        """
        chat_id = env.get("entity_jid")
        if not isinstance(chat_id, str) or not chat_id:
            logger.warning(
                "control envelope missing entity_jid; ignoring (action=%r)",
                env.get("action"),
            )
            return
        # Keep the WAHA session map fresh — control envelopes carry
        # session_id like message envelopes do.
        session_id = env.get("session_id")
        if isinstance(session_id, str) and session_id:
            self.register_chat_session(chat_id, session_id)

        # v4.5.1 (review-d3 X20): dispatch through _CONTROL_ACTION_HANDLERS
        # (the same map _CONTROL_ACTIONS is derived from) so the supported
        # action set and the routing can never drift apart.
        action = env.get("action")
        handler_name = (
            _CONTROL_ACTION_HANDLERS.get(action) if isinstance(action, str) else None
        )
        if handler_name is None:
            self._warn_unknown_control(
                f"action={action!r}",
                "control envelope with unknown action %r for chat %s — "
                "ignoring (forward-compat; NOT dispatched as message text)",
                action,
                chat_id,
            )
            return
        await getattr(self, handler_name)(env)

    async def _control_new_conversation(self, env: Dict[str, Any]) -> None:
        """``/new`` from WhatsApp: reset the chat's hermes conversation.

        Resolution ladder (most → least complete; each step is
        feature-detected so harness version drift degrades instead of
        breaking):

        1. Runner ``_interrupt_and_clear_session`` + ``_handle_reset_command``
           — the gateway's OWN /new machinery (same calls run.py makes for a
           typed mid-run /new): interrupts an in-flight agent turn, clears
           queued/pending work, EVICTS the cached AIAgent (which holds the
           in-memory conversation), rotates the session-store entry, clears
           session-scoped overrides, fires session-boundary hooks. The
           destructive-slash confirm gate is deliberately NOT involved —
           the chatlytics server owns the user-facing command UX and has
           already accepted the command.
        2. ``self._session_store.reset_session(session_key)`` — the harness
           session-reset API the gateway hands every adapter via
           ``set_session_store``. Rotates the session id so the next turn
           starts a fresh transcript (partial: cannot evict a runner-cached
           agent — logged).
        3. Neither available → WARNING + ignore (nothing to reset against).

        The handler's reply text (step 1) is discarded — the chatlytics
        server acks the command to the WhatsApp user itself.
        """
        event = self._control_event(env, text="/new")
        source = event.source
        # chatlytics#956: a summon has no history to reset, but it may still be running.
        await self._stop_summon_of(env, source)
        session_key = self._control_session_key(source)
        self._group_context.forget(env["entity_jid"], self._conversation(source))
        gw = self._gateway_runner()

        # Step 1a: cancel any in-flight turn + clear queued work first, so
        # the old conversation cannot keep streaming into the new one.
        if gw is not None and hasattr(gw, "_interrupt_and_clear_session"):
            try:
                await gw._interrupt_and_clear_session(
                    session_key,
                    source,
                    interrupt_reason="chatlytics control: new_conversation",
                    invalidation_reason="control_new_conversation",
                )
            except Exception:  # noqa: BLE001 — best-effort; reset still proceeds
                logger.exception(
                    "control new_conversation: interrupt-and-clear raised; "
                    "continuing with reset"
                )
        else:
            # v4.5.1 (review-d3 H6): no silent suppress — a failed adapter-
            # side interrupt is operator-relevant (the old turn may keep
            # streaming into the "new" conversation).
            try:
                await self.interrupt_session_activity(session_key, source.chat_id)
            except Exception as exc:  # noqa: BLE001 — best-effort; reset proceeds
                logger.warning(
                    "control new_conversation: adapter-side "
                    "interrupt_session_activity raised for %s (%s: %s) — "
                    "an in-flight turn may not have been interrupted; "
                    "continuing with reset",
                    log_id(session_key),
                    type(exc).__name__,
                    exc,
                    exc_info=True,
                )
            getattr(self, "_pending_messages", {}).pop(session_key, None)

        # Step 1b: full reset via the runner's /new handler.
        if gw is not None and hasattr(gw, "_handle_reset_command"):
            try:
                await gw._handle_reset_command(event)
                logger.info(
                    "control new_conversation: session %s reset via gateway "
                    "/new handler",
                    log_id(session_key),
                )
                return
            except Exception:  # noqa: BLE001
                logger.exception(
                    "control new_conversation: gateway reset handler raised; "
                    "falling back to session-store reset"
                )

        # Step 2: session-store rotation (partial reset).
        store = getattr(self, "_session_store", None)
        if store is not None and hasattr(store, "reset_session"):
            try:
                store.reset_session(session_key)
                logger.info(
                    "control new_conversation: session %s rotated via "
                    "session_store.reset_session (gateway /new handler "
                    "unavailable — a runner-cached agent, if any, was only "
                    "interrupted, not evicted)",
                    log_id(session_key),
                )
                return
            except Exception:  # noqa: BLE001
                logger.exception(
                    "control new_conversation: session_store.reset_session raised"
                )

        # Step 3: nothing to reset against.
        logger.warning(
            "control new_conversation: no session-reset API available for "
            "%s (no gateway runner, no session store); ignoring",
            log_id(session_key),
        )

    async def _control_stop(self, env: Dict[str, Any]) -> None:
        """``/stop`` from WhatsApp: best-effort cancel the in-flight turn.

        The hermes harness DOES expose real cancellation: the runner's
        ``_interrupt_and_clear_session`` calls ``running_agent.interrupt()``
        on the live AIAgent, invalidates the run generation, signals the
        adapter's per-session interrupt event, stops typing, and drops any
        adapter-side pending/queued message for the chat — the same path a
        typed /stop takes. When the runner is unreachable we degrade to the
        adapter-local surface (interrupt event + pending-queue drop) and
        log clearly what was NOT cancellable.
        """
        event = self._control_event(env, text="/stop")
        await self._stop_summon_of(env, event.source)
        await self._stop_source(event.source)

    async def _stop_summon_of(self, env: Dict[str, Any], source: Any) -> None:
        """Cancel every summon of the chat, when ``env`` comes from the summoned session.

        DO NOT narrow to the latest: two summons can overlap in one chat, each in its own Hermes
        session, and a /stop that misses one lets it post. A person's /stop in their own DM with the
        bot's number shares the chat id and arrives on the bot's session: that must not reach the
        owner's turn (chatlytics#951).
        """
        same_chat = [
            turn for turn in self._summon_turns.values()
            if turn.chat_id == env.get("entity_jid") and turn.session == env.get("session_id")
        ]
        for turn in same_chat[-_SUMMONS_PER_CHAT_MAX:]:
            if turn.stopped:
                continue
            turn.stopped = True
            try:
                await self._stop_source(dataclasses.replace(source, thread_id=turn.key))
            except Exception:  # noqa: BLE001 -- the chat's other turns still have to stop
                logger.exception("control: could not stop the running summon %s", log_id(turn.key))

    async def _stop_source(self, source: Any) -> None:
        """Cancel the in-flight turn of one session: see :meth:`_control_stop`."""
        session_key = self._control_session_key(source)
        gw = self._gateway_runner()

        if gw is not None and hasattr(gw, "_interrupt_and_clear_session"):
            try:
                await gw._interrupt_and_clear_session(
                    session_key,
                    source,
                    interrupt_reason="chatlytics control: stop",
                    invalidation_reason="control_stop",
                )
                logger.info(
                    "control stop: interrupted in-flight run + cleared queued "
                    "work for %s via gateway cancellation",
                    log_id(session_key),
                )
                return
            except Exception:  # noqa: BLE001
                logger.exception(
                    "control stop: gateway cancellation raised; falling back "
                    "to adapter-side interrupt"
                )

        # Fallback: adapter-local best effort. The per-session interrupt
        # event (when an active handler exists) makes the processing task
        # wind down; dropping the pending slot prevents a queued follow-up
        # from re-firing the turn we just tried to stop.
        had_active = session_key in (getattr(self, "_active_sessions", None) or {})
        # v4.5.1 (review-d3 H6): no silent suppress, and the summary line
        # below only claims the interrupt was signalled when it actually was.
        interrupt_signalled = False
        try:
            await self.interrupt_session_activity(session_key, source.chat_id)
            interrupt_signalled = True
        except Exception as exc:  # noqa: BLE001 — best-effort fallback
            logger.warning(
                "control stop: adapter-side interrupt_session_activity "
                "raised for %s (%s: %s)",
                log_id(session_key),
                type(exc).__name__,
                exc,
                exc_info=True,
            )
        dropped = (
            getattr(self, "_pending_messages", {}).pop(session_key, None)
            is not None
        )
        logger.warning(
            "control stop: gateway cancellation API unavailable for %s — "
            "%s adapter interrupt event (active handler: %s), "
            "dropped pending queued message: %s; an agent turn already "
            "executing inside the runner could NOT be cancelled from the "
            "adapter",
            log_id(session_key),
            "signalled" if interrupt_signalled else "FAILED to signal",
            had_active,
            dropped,
        )

    async def _control_retry_last(self, env: Dict[str, Any]) -> None:
        """``/retry`` from WhatsApp: re-dispatch the chat's last user message.

        Replays the memoized last NORMAL message envelope through the
        regular inbound dispatch path (:meth:`_dispatch_envelope` — same
        normalization, session threading, and handle_message flow as the
        original delivery). No memo for the chat → log + ignore.
        """
        chat_id = env["entity_jid"]
        memo = self._last_message_memo.get(chat_id)
        if memo is None:
            logger.info(
                "control retry_last: no memoized last message for chat %s; "
                "ignoring",
                log_id(chat_id),
            )
            return
        # chatlytics#951: a summoned turn is delivered as the owner. A /retry the
        # other person sends in their own DM with the bot's number shares this
        # memo key but arrives on the bot's session. Replaying it would run the
        # owner's words as the owner on that person's say-so, so only a retry from
        # the summoned session may replay it. DO NOT REMOVE.
        if memo.get("trigger_source") == FROM_ME and env.get("session_id") != memo.get("session_id"):
            logger.warning(
                "control retry_last: refused to replay a summoned turn for chat %s "
                "from another session",
                log_id(chat_id),
            )
            return
        # Issue #25: the session doesn't say who typed it. If this gateway also runs a bot on the owner's own
        # number (extra_bot_tokens), a contact's /retry to that bot arrives on the summon's session too, so the
        # server says who sent the command. DO NOT treat a missing or unknown ``trigger_actor`` as the owner:
        # an older server doesn't send it, and that is a contact here.
        if _runs_as_owner_elsewhere(memo, getattr(self.config, "extra", None) or {}) and env.get("trigger_actor") != "owner":
            logger.warning(
                "control retry_last: refused to replay the owner's message in chat %s: the server doesn't say "
                "that the owner sent the /retry",
                log_id(chat_id),
            )
            return
        # Issue #23: a group shares one memo. The replay runs with the rights of whoever wrote the message, so
        # anyone else's /retry would run an owner's words as the owner. DO NOT REMOVE.
        if "dm" not in (env.get("chat_type"), memo.get("chat_type")) and not _same_sender(env, memo):
            logger.warning(
                "control retry_last: refused in chat %s: the last message there is someone else's", log_id(chat_id)
            )
            return
        logger.info(
            "control retry_last: re-dispatching last user message for chat %s",
            log_id(chat_id),
        )
        # dict() copy so the re-dispatch (which re-records the memo) never
        # aliases the stored entry.
        await self._dispatch_envelope(_with_retry_opt_in(memo, env), replay=True)

    # --- Owner-DM questions (v4.5.0 — chatlytics v5.4 P8) -------------------
    #
    # The chatlytics server delivers approval / clarify questions to the
    # bot's paired OWNER DM (never the triggering chat); the owner replies
    # /approve <id> | /deny <id> | /answer <id> <text> there and the
    # resolution arrives back as a ``question_resolved`` control envelope
    # on the existing inbound channel. Wire contract (chatlytics v5.4 P8, LOCKED):
    #
    #   POST /api/v1/bot/questions
    #     { type: "approval"|"clarify", text: str (<=2000), request_id:
    #       str 8..64 [A-Za-z0-9_-], chat_id: str, ttl_s?: int 60..86400 }
    #     201 -> {request_id, short_id, status:"pending", expires_at}
    #     409 gateway_not_control_capable / owner_unresolved /
    #         duplicate_request_id; 429 too_many_pending_questions;
    #     502 owner_delivery_failed (row rolled back — safe to retry once).
    #
    #   control envelope: { kind:"control", action:"question_resolved",
    #     request_id, resolution:"approved"|"denied"|"answered",
    #     answer?: str, ... entity_jid (owner DM), session_id, ts }
    #
    # No new capability token: question_resolved rides the
    # existing ``caps=control`` advertisement (the server refuses question
    # POSTs from gateways that didn't advertise it).

    def _register_pending_question(
        self, request_id: str, entry: Dict[str, Any]
    ) -> None:
        """Insert ``entry`` into the bounded pending-question registry.

        Stale entries (older than :data:`_PENDING_QUESTION_TTL_S`) are
        pruned on every insert; past :data:`_PENDING_QUESTIONS_MAX` the
        oldest entry is FIFO-evicted with a WARNING — an evicted
        approval/clarify can no longer be resolved by the owner's reply
        and times out gateway-side (fail-closed deny / unanswered).
        """
        now = time.monotonic()
        entry.setdefault("created", now)
        stale = [
            rid
            for rid, e in self._pending_questions.items()
            if now - e.get("created", now) > _PENDING_QUESTION_TTL_S
        ]
        for rid in stale:
            self._pending_questions.pop(rid, None)
            logger.debug(
                "pending question %s older than %.0fs; pruned as stale",
                rid,
                _PENDING_QUESTION_TTL_S,
            )
        self._pending_questions[request_id] = entry
        self._pending_questions.move_to_end(request_id)
        while len(self._pending_questions) > _PENDING_QUESTIONS_MAX:
            old_rid, old_entry = self._pending_questions.popitem(last=False)
            logger.warning(
                "pending-question registry full (cap %d); evicting oldest "
                "request_id %s (kind=%s) — its owner reply can no longer "
                "resolve it and the gateway-side wait will time out",
                _PENDING_QUESTIONS_MAX,
                old_rid,
                old_entry.get("kind"),
            )

    async def _post_question(
        self,
        qtype: str,
        text: str,
        chat_id: str,
        *,
        request_id: str,
        ttl_s: Optional[int] = None,
    ) -> str:
        """POST one question to ``/api/v1/bot/questions``; return an outcome.

        v4.5.1 (review-d3 X15): the caller now generates ``request_id``
        (uuid4().hex — satisfies the server's 8..64 ``[A-Za-z0-9_-]`` rule)
        and registers its pending-question entry BEFORE calling this, so a
        ``question_resolved`` envelope racing the POST response can never
        orphan the resolution. Return value is one of:

        - :data:`_QPOST_CREATED` — 201, OR 409 ``duplicate_request_id``
          (the question already exists server-side — e.g. the 502 retry
          raced a row that was NOT rolled back; it will resolve/expire
          normally, so the caller keeps waiting).
        - :data:`_QPOST_UNKNOWN` — transport error / unexpected raise. The
          POST's fate is unknowable: it MAY have been delivered and the
          owner MAY still resolve it, so the caller KEEPS its registry
          entry (the wait timeout / registry TTL cleans up).
        - :data:`_QPOST_FAILED` — definitive server rejection (any other
          non-201) or no credential. The caller pops its entry.

        Retries exactly ONCE, with the SAME request_id, on 502
        ``owner_delivery_failed`` (the server rolls the row back before
        returning 502, so the same id cannot trip ``duplicate_request_id``;
        if it does anyway, the 409 branch above absorbs it). Never raises.
        """
        if self._client is None or self._no_credential or not self._auth_token:
            logger.warning(
                "question POST skipped (type=%s): adapter not connected or "
                "no credential",
                qtype,
            )
            return _QPOST_FAILED
        body: Dict[str, Any] = {
            "type": qtype,
            "text": _with_answer_hint(_rtl_align(text)),
            "request_id": request_id,
            "chat_id": chat_id,
        }
        if ttl_s is not None:
            body["ttl_s"] = int(ttl_s)
        for attempt in (0, 1):
            try:
                # v4.6.0 (MULTIBOT): the server DMs this question to the
                # PAIRED OWNER OF THE BEARER'S BOT. Using the primary bearer
                # for a question raised in a chat served by another bot would
                # ask the wrong person on the wrong account, and the
                # question_resolved envelope would come back on a stream
                # this chat is not bound to.
                response = await (
                    self._client_for_chat(chat_id) or self._client
                ).post("/api/v1/bot/questions", json=body)
            except asyncio.CancelledError:
                raise
            except httpx.RequestError as exc:
                logger.warning(
                    "question POST transport error (type=%s, request_id=%s): "
                    "%s — outcome UNKNOWN (the question may have been "
                    "delivered; keeping the pending entry so an owner reply "
                    "can still resolve it)",
                    qtype,
                    request_id,
                    exc,
                )
                return _QPOST_UNKNOWN
            except Exception:  # noqa: BLE001 -- never-raises contract
                # v4.5.1 (review-d3 X15): full traceback — an unexpected
                # raise here is a bug, not a network blip.
                logger.exception(
                    "question POST raised unexpectedly (type=%s, "
                    "request_id=%s) — outcome UNKNOWN",
                    qtype,
                    request_id,
                )
                return _QPOST_UNKNOWN
            if response.status_code == 201:
                return _QPOST_CREATED
            err: Optional[str] = None
            try:
                payload = response.json()
                if isinstance(payload, dict):
                    err = payload.get("error")
            except Exception:  # noqa: BLE001 -- diagnostic only
                err = None
            if response.status_code == 409 and err == "duplicate_request_id":
                # The question row already exists for this request_id — it
                # WILL be resolved or expire normally. Keep waiting on it.
                logger.warning(
                    "question POST got 409 duplicate_request_id (type=%s, "
                    "request_id=%s) — question already exists server-side; "
                    "keeping the pending wait",
                    qtype,
                    request_id,
                )
                return _QPOST_CREATED
            if response.status_code == 502 and attempt == 0:
                # owner_delivery_failed: the server rolled the question row
                # back, so retrying with the SAME request_id is safe (and
                # keeps the registry key stable for the caller).
                logger.warning(
                    "question POST got HTTP 502 (%s); retrying once with the "
                    "same request_id",
                    err or "owner_delivery_failed",
                )
                continue
            # Treat ANY other non-201 as definitive failure (LOCKED wire
            # contract).
            logger.warning(
                "question POST failed (type=%s): HTTP %d%s",
                qtype,
                response.status_code,
                f" ({err})" if err else "",
            )
            return _QPOST_FAILED
        return _QPOST_FAILED

    async def _send_exec_approval_prompt(self, prompt: Any) -> SendResult:  # type: ignore[name-defined]
        """The question for a prompt hermes-agent has already put together (0.22 and later).

        DO NOT REMOVE, although nothing in the plugin calls it. Those versions call :meth:`send_exec_approval` only
        when the class has this method (``BasePlatformAdapter.supports_exec_approval_buttons``). Without it every
        approval is plain text in the chat it came from, and the owner DM gets none (#139).
        """
        return await self.send_exec_approval(
            chat_id=prompt.chat_id, command=prompt.command, session_key=prompt.session_key,
            description=prompt.description, metadata=prompt.metadata, request_id=prompt.request_id,
        )

    async def send_exec_approval(
        self,
        chat_id: str,
        command: str,
        session_key: str,
        description: str = "dangerous command",
        metadata: Optional[Dict[str, Any]] = None,
        request_id: Optional[str] = None,
        **_host_options: Any,
    ) -> SendResult:  # type: ignore[name-defined]
        """Route a dangerous-command approval to the chatlytics owner-DM flow.

        The hermes runner feature-detects this method ON THE CLASS and calls
        it with keywords when a dangerous command is pending. It swallows a
        TypeError into the text fallback described below, so an unaccepted
        keyword silently kills approvals; ``_host_options`` takes
        ``allow_permanent``/``allow_session``/``smart_denied`` and whatever a
        newer host adds. They only narrow the choices offered, and the owner
        DM offers only the narrowest (once or deny). ``request_id`` is the
        host's id for this approval (hermes-agent 0.22.6+), used to answer
        exactly this one. Returning ``SendResult(success=True)``
        makes the runner wait; the agent thread unblocks when
        ``tools.approval.resolve_gateway_approval(session_key, choice)``
        fires — which :meth:`_control_question_resolved` does when the
        owner's /approve or /deny reply arrives.

        On POST failure we return ``SendResult(success=False)`` so the
        runner asks in the chat as plain text instead. The typed answer only
        reaches it from a server that passes ``/approve`` on when none of its
        own questions is open (chatlytics.ai#2394); an earlier one keeps it,
        and the approval times out to deny (fail-closed).
        """
        cmd = command or ""
        text = _approval_text(description, cmd)
        shown = None if request_id else self._shown_approval(session_key, cmd, description)
        if shown is not None:  # hermes-agent 0.21 to 0.22.5 has an id, but doesn't pass it on
            request_id = shown.data.get("request_id")
        # v4.5.1 (review-d3 X15): register BEFORE the POST so a
        # question_resolved envelope racing the POST response can never
        # orphan the owner's reply.
        question_id = uuid.uuid4().hex
        self._register_pending_question(
            question_id,
            {
                "kind": "approval",
                "session_key": session_key,
                "approval_request_id": request_id,
                "approval_entry": shown,
                "clarify_id": None,
                "future": None,
                "chat_id": chat_id,
                "created": time.monotonic(),
            },
        )
        outcome = await self._post_question(
            "approval",
            text,
            chat_id,
            request_id=question_id,
            # ttl aligned to the runner's gateway-side approval wait (+60 s
            # margin) instead of the server's much longer default.
            ttl_s=_question_ttl_s(_GATEWAY_QUESTION_WAIT_S),
        )
        if outcome != _QPOST_CREATED:
            if outcome == _QPOST_FAILED:
                # Definitive rejection — the question does NOT exist
                # server-side; the entry can never resolve. Pop it.
                self._pending_questions.pop(question_id, None)
            # _QPOST_UNKNOWN keeps the entry: the POST may have landed and
            # the owner may still /approve — resolve_gateway_approval would
            # then unblock the runner's wait. Registry TTL/cap cleans up.
            # v4.5.1 (review-d3 X15): question LOSS on the exec-approval
            # path is an ERROR — the operator's command silently dies.
            logger.error(
                "send_exec_approval: question POST %s for chat %s — the "
                "runner asks in that chat as text instead. Without an answer "
                "that reaches it, the approval times out to DENY (fail-closed)",
                "failed" if outcome == _QPOST_FAILED else "outcome unknown",
                log_id(chat_id),
            )
            return SendResult(
                success=False, error="chatlytics question POST failed"
            )
        logger.info(
            "send_exec_approval: approval question %s routed to owner DM "
            "(chat %s)",
            question_id,
            log_id(chat_id),
        )
        return SendResult(success=True, message_id=question_id)

    async def send_clarify(
        self,
        chat_id: str,
        question: str,
        choices: Optional[list],
        clarify_id: str,
        session_key: str,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> SendResult:  # type: ignore[name-defined]
        """Route a clarify prompt to the chatlytics owner-DM question flow.

        Success path: the answer arrives via the owner DM ``/answer`` →
        ``question_resolved`` control envelope → ``resolve_gateway_clarify``
        — NOT via the next message in the triggering chat, so this path
        deliberately does NOT call ``mark_awaiting_text`` (doing so would
        capture an unrelated next chat message as the answer).

        Failure path: delegate to ``super().send_clarify(...)`` — the base
        numbered-text fallback DOES ``mark_awaiting_text`` and resolves off
        the next chat message. Plain text is not slash-intercepted by
        chatlytics, so unlike the approval fallback this degradation
        actually works.
        """
        lines = [question]
        if choices:
            lines.append("")
            for i, choice in enumerate(choices, start=1):
                lines.append(f"  {i}. {choice}")
            lines.append("")
            lines.append("Answer with the option number or your own text.")
        text = "\n".join(lines)
        # v4.5.1 (review-d3 X15): register BEFORE the POST (orphan fix —
        # see send_exec_approval).
        request_id = uuid.uuid4().hex
        self._register_pending_question(
            request_id,
            {
                "kind": "clarify",
                "session_key": session_key,
                "clarify_id": clarify_id,
                "future": None,
                "chat_id": chat_id,
                "created": time.monotonic(),
            },
        )
        outcome = await self._post_question(
            "clarify",
            text,
            chat_id,
            request_id=request_id,
            ttl_s=_question_ttl_s(_GATEWAY_QUESTION_WAIT_S),
        )
        if outcome != _QPOST_CREATED:
            if outcome == _QPOST_FAILED:
                # Definitive rejection — no server-side question; pop.
                self._pending_questions.pop(request_id, None)
            # _QPOST_UNKNOWN keeps the entry: if the POST actually landed,
            # the owner's /answer still resolves via resolve_gateway_clarify
            # (first resolution wins; the loser is a logged no-op).
            logger.warning(
                "send_clarify: question POST %s for chat %s; falling "
                "back to the base in-chat numbered-text prompt",
                "failed" if outcome == _QPOST_FAILED else "outcome unknown",
                log_id(chat_id),
            )
            return await super().send_clarify(
                chat_id, question, choices, clarify_id, session_key, metadata
            )
        logger.info(
            "send_clarify: clarify question %s routed to owner DM (chat %s)",
            request_id,
            log_id(chat_id),
        )
        return SendResult(success=True, message_id=request_id)

    async def _ask_question(
        self, qtype: str, text: str, chat_id: str, timeout_s: float
    ) -> Optional[Tuple[Any, Any]]:
        """Shared core of :meth:`ask_approval` / :meth:`ask_clarify`.

        v4.5.1 (review-d3 X15 + X20): POSTs one ``qtype`` question and
        awaits the owner's resolution future. Returns ``(resolution,
        answer)`` or ``None`` on definitive POST failure / timeout.

        Robustness contract:

        - The future is registered BEFORE the POST (keyed by request_id) so
          a ``question_resolved`` envelope racing the POST response can
          never orphan the resolution.
        - On transport-error / unknown POST outcome the future is KEPT and
          awaited anyway — the question may have been delivered and the
          owner may still resolve it; the ``timeout_s`` wait cleans up.
        - Only a definitive server rejection (:data:`_QPOST_FAILED`)
          returns early.
        - The registry entry is popped in ``finally`` — resolved entries
          were already popped by ``_control_question_resolved`` (no-op),
          and timeout AND cancellation both clean up deterministically.
        """
        request_id = uuid.uuid4().hex
        fut: "asyncio.Future[Tuple[Any, Any]]" = (
            asyncio.get_running_loop().create_future()
        )
        self._register_pending_question(
            request_id,
            {
                "kind": "future",
                "session_key": None,
                "clarify_id": None,
                "future": fut,
                "chat_id": chat_id,
                "created": time.monotonic(),
            },
        )
        try:
            outcome = await self._post_question(
                qtype,
                text,
                chat_id,
                request_id=request_id,
                ttl_s=_question_ttl_s(timeout_s),
            )
            if outcome == _QPOST_FAILED:
                return None
            try:
                return await asyncio.wait_for(fut, timeout_s)
            except asyncio.TimeoutError:
                logger.info(
                    "ask_%s %s timed out after %.0fs",
                    qtype,
                    request_id,
                    timeout_s,
                )
                return None
        finally:
            # Cancellation-safe cleanup (review-d3 X15): whether resolved
            # (already popped — no-op), timed out, POST-failed, or the
            # awaiting task was cancelled, the entry never lingers.
            self._pending_questions.pop(request_id, None)

    async def ask_approval(
        self, text: str, chat_id: str, timeout_s: float = 300.0
    ) -> bool:
        """Awaitable adapter-level approval primitive (tooling / public API).

        POSTs an approval question and awaits the owner's resolution as an
        asyncio future. ``True`` ONLY on resolution ``"approved"``; denied,
        timeout, and POST failure all return ``False`` (default DENY,
        fail-closed).
        """
        result = await self._ask_question("approval", text, chat_id, timeout_s)
        if result is None:
            return False  # fail-closed DENY
        resolution, _answer = result
        return resolution == "approved"

    async def ask_clarify(
        self, text: str, chat_id: str, timeout_s: float = 300.0
    ) -> Optional[str]:
        """Awaitable adapter-level clarify primitive (tooling / public API).

        Returns the owner's answer string on resolution ``"answered"``;
        denied, timeout, and POST failure all return ``None``.
        """
        result = await self._ask_question("clarify", text, chat_id, timeout_s)
        if result is None:
            return None
        resolution, answer = result
        if resolution == "answered" and isinstance(answer, str):
            return answer
        return None

    def _shown_approval(self, session_key: str, command: str, description: str) -> Any:
        """The host's own request behind a prompt without an id (hermes-agent before 0.22.6), or None.

        The host queues the request just before it asks, so this is the newest one with this text that no other
        question stands for. hermes-agent 0.18 and later shows the command with its secrets hidden, but queues it as it
        is. Two commands that differ only in the secret look the same in the prompt, so then it is None.
        """
        try:
            queue = list(host_attr(APPROVAL, "_gateway_queues").get(session_key) or [])
        except Exception:  # noqa: BLE001 -- another host: the answer is refused then
            return None
        taken = [e.get("approval_entry") for e in self._pending_questions.values()]
        found = []
        for item in reversed(queue):
            data = getattr(item, "data", None) or {}
            if (
                command in (data.get("command"), self._secrets_hidden(data.get("command")))
                and data.get("description") in (description, None, "")  # the host shows a text of its own for none
                and not any(item is other for other in taken)
            ):
                found.append(item)
        return found[0] if len({item.data["command"] for item in found}) == 1 else None

    @staticmethod
    def _secrets_hidden(command: Any) -> Any:
        """As ``_redact_approval_command`` of hermes-agent 0.18 to 0.22.5 does. Later ones pass an id."""
        try:
            from agent.redact import redact_sensitive_text

            return redact_sensitive_text(str(command or ""), force=True)
        except Exception:  # noqa: BLE001 -- 0.14 hides nothing
            return command

    @staticmethod
    def _answer_shown_approval(session_key: str, item: Any, choice: str) -> int:
        """Answer exactly this request, if it still waits. Returns how many were answered, as the host's resolver does."""
        if item is None:
            return 0
        with host_attr(APPROVAL, "_lock"):
            queues = host_attr(APPROVAL, "_gateway_queues")
            queue = queues.get(session_key) or []
            if not any(item is other for other in queue):
                return 0
            queue[:] = [other for other in queue if other is not item]
            if not queue:
                queues.pop(session_key, None)
            item.result = choice
            item.event.set()
        return 1

    async def _say(self, chat_id: Any, text: str) -> None:
        """A notice of the plugin's own. Unlike :meth:`send`, it leaves the chat's progress bubble alone. Never raises."""
        try:
            body, problem = self._build_send_body(chat_id, text, None)
            if body is None:
                logger.warning("could not send a notice: %s", problem)
                return
            response = await asyncio.wait_for(post_send(self._client_for_turn(chat_id, None), body), _SAY_TIMEOUT_S)
            if response.status_code >= 300:
                logger.warning("could not send a notice (HTTP %s)", response.status_code)
        except Exception as exc:  # noqa: BLE001
            logger.warning("could not send a notice (%s)", type(exc).__name__)

    async def _control_question_resolved(self, env: Dict[str, Any]) -> None:
        """Handle a ``question_resolved`` control envelope from the owner DM.

        Pops the matching pending-question entry and unblocks whichever
        wait primitive registered it:

        - ``"future"``   — :meth:`ask_approval` / :meth:`ask_clarify`:
          resolve the asyncio future with ``(resolution, answer)``.
        - ``"approval"`` — the runner's exec-approval wait: map
          approved→"once" / anything-else→"deny" into
          ``tools.approval.resolve_gateway_approval(session_key, choice)``.
        - ``"clarify"``  — the runner's clarify wait: answered→answer via
          ``tools.clarify_gateway.resolve_gateway_clarify``; denied→resolve
          with ``""`` (see inline comment).

        Never raises — wrapped defensively like the other control handlers.
        """
        try:
            request_id = env.get("request_id")
            if not isinstance(request_id, str) or not request_id:
                self._warn_unknown_control(
                    "question_resolved:missing_request_id",
                    "control question_resolved without a valid request_id — "
                    "ignoring",
                )
                return
            left = _LEFT_QUESTIONS.pop(request_id, None)
            entry = self._pending_questions.pop(request_id, None) or left
            if entry is None:
                self._warn_unknown_control(
                    f"question_resolved:unknown:{request_id}",
                    "question_resolved for unknown/expired request_id %s — "
                    "ignoring (already resolved, timed out, evicted, or asked before a restart)",
                    request_id,
                )
                # The server has told the owner that it passed the answer on. After a denial nothing runs either way.
                notice = {"approved": _APPROVAL_TOO_LATE, "answered": _ANSWER_TOO_LATE}.get(env.get("resolution"))
                if notice and request_id not in self._answered_questions:  # not when its answer came twice
                    self._answered_questions[request_id] = None
                    await self._say(env.get("entity_jid"), notice)
                return
            self._answered_questions[request_id] = None
            while len(self._answered_questions) > _PENDING_QUESTIONS_MAX:
                self._answered_questions.popitem(last=False)
            resolution = env.get("resolution")
            answer = env.get("answer")
            kind = entry.get("kind")

            if kind == "future":
                fut = entry.get("future")
                if fut is not None and not fut.done():
                    fut.set_result((resolution, answer))
                return

            if kind == "approval":
                # Owner DM has no "session"/"always" verb surface — map the
                # binary approved/denied onto the one-shot choices.
                choice = "once" if resolution == "approved" else "deny"
                try:
                    # Lazy import: tolerate harness drift (an older/newer
                    # hermes-agent without this function must not break
                    # control routing for the other actions).
                    resolve_gateway_approval = host_attr(APPROVAL, "resolve_gateway_approval")
                except ImportError:
                    logger.warning(
                        "question_resolved %s: resolve_gateway_approval unavailable in "
                        "this hermes-agent — cannot resolve the pending "
                        "approval (it will time out to deny)",
                        request_id,
                    )
                    return
                # DO NOT call the resolver without the host's id: it then answers the session's oldest
                # request, which may be another command, one the person was never shown.
                session_key = entry.get("session_key") or ""
                host_request_id = entry.get("approval_request_id")
                if host_request_id:
                    resolved_count = resolve_gateway_approval(session_key, choice, request_id=host_request_id)
                else:
                    resolved_count = self._answer_shown_approval(session_key, entry.get("approval_entry"), choice)
                if resolved_count == 0:
                    logger.warning(
                        "question_resolved %s: resolution %r mapped to %r but "
                        "resolved_count=0 — the gateway-side approval already "
                        "timed out, or can't be told from another one; nothing was approved",
                        request_id,
                        resolution,
                        choice,
                    )
                    if choice == "once":  # the server has already told the owner "approved"
                        await self._say(env.get("entity_jid"), _APPROVAL_TOO_LATE)
                else:
                    logger.info(
                        "question_resolved %s: approval %s by owner "
                        "(choice=%s, resolved_count=%d)",
                        request_id,
                        resolution,
                        choice,
                        resolved_count,
                    )
                return

            if kind == "clarify":
                clarify_id = entry.get("clarify_id") or ""
                try:
                    resolve_gateway_clarify = host_attr(CLARIFY, "resolve_gateway_clarify")
                except ImportError:
                    logger.warning(
                        "question_resolved %s: resolve_gateway_clarify "
                        "unavailable in this hermes-agent — cannot resolve "
                        "the pending clarify (it will time out on its own)",
                        request_id,
                    )
                    return
                if resolution == "answered" and isinstance(answer, str) and answer:
                    ok = resolve_gateway_clarify(clarify_id, answer)
                    logger.info(
                        "question_resolved %s: clarify answered by owner "
                        "(clarify_id=%s, delivered=%s)",
                        request_id,
                        clarify_id,
                        ok,
                    )
                else:
                    # Denied (or answered with an empty answer): resolve with
                    # the empty string. This is the harness's OWN cancellation
                    # sentinel — tools/clarify_gateway.py clear_session() sets
                    # entry.response = "" with the documented contract "most
                    # callers just treat any falsy result as 'user did not
                    # respond'". Resolving (rather than letting it time out)
                    # unblocks the agent thread immediately instead of pinning
                    # it for the full clarify_timeout (default 600 s), and ""
                    # is NOT a fake answer — it is the established
                    # no-response signal.
                    ok = resolve_gateway_clarify(clarify_id, "")
                    logger.info(
                        "question_resolved %s: clarify denied by owner — "
                        "resolved clarify_id=%s with the empty-string "
                        "no-response sentinel (delivered=%s)",
                        request_id,
                        clarify_id,
                        ok,
                    )
                return

            logger.warning(
                "question_resolved %s: pending entry has unknown kind %r — "
                "dropped",
                request_id,
                kind,
            )
        except Exception:  # noqa: BLE001 -- control handling must never raise
            logger.exception(
                "question_resolved handling raised; envelope dropped"
            )

    @property
    def is_bot_token(self) -> bool:
        """True when the adapter authenticates as a chatlytics v4.0 bot.

        HERMES-V2 (Phase 336): operators inspecting an adapter instance
        in REPL / debugger / log lines need a fast predicate to confirm
        which auth path the plugin took. True iff EITHER:

        - ``self.bot_token`` is non-empty (explicit bot-token branch),
          OR
        - the resolved ``self._auth_token`` carries the canonical
          ``sk_bot_`` prefix (defensive — covers the case where an
          operator pasted a bot token into the legacy ``api_key`` slot
          and we still want to acknowledge it as a bot token).
        """
        if self.bot_token:
            return True
        return bool(self._auth_token) and self._auth_token.startswith(
            _BOT_TOKEN_PREFIX
        )

    # --- Lifecycle (HERMES-02) ---------------------------------------------

    async def connect(self, *, is_reconnect: bool = False, **_kwargs) -> bool:
        """Connect to the Chatlytics gateway.

        The Hermes gateway framework calls ``connect(*, is_reconnect=...)`` on
        every (re)connect. Accept and ignore that keyword (plus any future
        framework kwargs) so a reconnect never raises ``TypeError`` and dead-
        loops the consumer — the historic v4.5.6 crash where the signature was
        ``connect(self)`` and every reconnect threw, silently killing the
        inbound consumer until a full gateway restart. DO NOT narrow this
        signature back to ``connect(self)``.

        1. Construct ``self._client`` (httpx).
        2. Issue ``GET {base_url}/health`` against the Chatlytics gateway
           -- non-200 raises :class:`ChatlyticsConnectError`.
        3. Start the embedded aiohttp webhook server bound to
           ``(self.webhook_host, self.webhook_port)`` with routes
           ``POST {webhook_path}`` (default ``/webhook``) and
           ``GET /health`` -- a bind failure raises
           :class:`ChatlyticsConnectError` and tears down the httpx
           client so the next connect() retries from a clean slate.
        """
        # v4.1.5 (telegram-style onboarding): TOLERATE a missing auth token.
        # Previously (HERMES-V2 / Phase 336) connect() hard-raised
        # ChatlyticsConnectError when no token was set, which failed the whole
        # gateway boot. Now we load in a degraded "no-credential" state: the
        # platform registers and tools can run, but every data tool prompts the
        # user to provision a token on first use (see NO_TOKEN_PROMPT + the
        # tools.py per-tool guard + the send() guard below). When a token IS
        # present this branch is skipped and the existing connect() path runs
        # byte-for-byte unchanged.
        # Only a gateway connects. "plugin registered" comes from every hermes command too, into the same log.
        logger.info("chatlytics: this gateway runs the plugin %s", loaded.describe())
        loaded.write_down()  # for the doctor
        host_uses.report(self)
        # chatlytics#952 (#47 fix pass 3): an operator prompt line that imitates the prompt's tail locks every
        # non-owner turn down. Say so once per adapter, at boot, naming the line. Never raises.
        if not getattr(self, "_operator_prompts_checked", False):
            self._operator_prompts_checked = True
            memory_strip.check_operator_prompts(
                getattr(self, "_owner_profile", None), getattr(self.config, "channel_overrides", None),
            )
        if not self._auth_token:
            self._no_credential = True
            # Do NOT build/validate the authed client or start any inbound
            # transport — there is no credential to authenticate with. Mark the
            # adapter as "loaded" so is_connected reflects loaded-but-degraded
            # (it does NOT crash) and the platform stays registered.
            self._mark_connected()
            self._wire_plugins()
            logger.warning(
                "chatlytics loaded WITHOUT a bot token — agent tools will "
                "prompt the user for one on first use; set CHATLYTICS_BOT_TOKEN "
                "to enable sending"
            )
            # v4.2.0 (P3 survivability): missing token is a partial load —
            # the platform registers but cannot send/receive. Emit the
            # unmissable grep-target line so a silent bot is diagnosable
            # from the gateway log alone. (The WARNING above is the
            # onboarding-friendly wording; this ERROR is the loud one.)
            logger.error(
                "%s no auth token configured (degraded no-credential load). "
                "Fix: set CHATLYTICS_BOT_TOKEN (sk_bot_...) in the gateway "
                "profile config/.env and restart. Run "
                "`hermes chatlytics doctor` to verify.",
                _LOAD_FAIL_PREFIX,
            )
            # v4.5.2: registered even in the degraded state so health/login
            # tools can report the no-credential truth (they are exempt from
            # the no-token guard by design — see _NO_TOKEN_EXEMPT_TOOLS).
            _register_live_adapter(self)
            return True

        # A token IS present: clear any prior degraded flag (defensive against
        # a reconnect after the operator set the token) and proceed normally.
        self._no_credential = False

        if self._client is None:
            # ChatlyticsClient takes the resolved _auth_token regardless of
            # which branch (bot vs operator) populated it; the chatlytics
            # gateway distinguishes by token-shape on the receive side.
            self._client = ChatlyticsClient(
                base_url=self.base_url,
                api_key=self._auth_token,
            )

        # v4.6.0 (MULTIBOT): register the PRIMARY bot as connection #0 and
        # point it at the very same client object built above, so every
        # existing non-chat-scoped call site (health, boot identity, tools,
        # uploads, cron) keeps using it unchanged. Idempotent across
        # reconnects — the conn is reused, only its client reference refreshes.
        if not self._conns:
            self._conns.append(_BotConn(self._auth_token, index=0))
        self._conns[0].client = self._client

        # HERMES-V2 (Phase 336): log which auth identity the plugin uses
        # so operators can confirm bot vs legacy at gateway start. Token
        # plaintext NEVER appears — only the 8-char SHA256 fingerprint.
        if self.is_bot_token:
            logger.info(
                "chatlytics adapter authenticated as bot (fp=%s)",
                _token_fingerprint(self._auth_token, 8),
            )
        else:
            logger.info(
                "chatlytics adapter authenticated as operator (legacy api_key, fp=%s)",
                _token_fingerprint(self._auth_token, 8),
            )

        logger.info(
            "Connecting to Chatlytics gateway at %s",
            self._client.base_url,
        )
        try:
            response = await self._client.get("/health")
        except httpx.RequestError as exc:
            # Transport-level error -- close client so the next connect()
            # can retry from a clean slate.
            await self._client.aclose()
            self._client = None
            # v4.2.0 (P3): unmissable + actionable. map_connect_error turns
            # the symptom (timeout vs refused vs reset) into the known fix
            # (dead Tailscale-style IP → LAN/DNS URL, wrong host/port, ...).
            logger.error(
                "%s base_url %s unreachable (%s) — %s",
                _LOAD_FAIL_PREFIX,
                self.base_url,
                exc,
                map_connect_error(exc=exc),
            )
            raise ChatlyticsConnectError(
                f"Chatlytics health check failed: {exc}"
            ) from exc

        if response.status_code != 200:
            await self._client.aclose()
            self._client = None
            logger.error(
                "%s GET %s/health returned HTTP %d — %s",
                _LOAD_FAIL_PREFIX,
                self.base_url,
                response.status_code,
                map_connect_error(status_code=response.status_code),
            )
            raise ChatlyticsConnectError(
                f"Chatlytics health check returned status "
                f"{response.status_code}: {response.text[:200]}"
            )

        # v4.2.0 (P3 survivability): boot identity self-check. One INFO line
        # confirming WHO we are ("registered, authenticated as <bot>") or one
        # unmissable ERROR when the token is rejected. Best-effort — the probe
        # NEVER fails connect() (legacy servers without /api/v1/bot/me and
        # operator-api_key deployments must keep loading exactly as before).
        # DO NOT take it in webhook mode or for an operator key: several profiles can use those at the same time today.
        if self.inbound_mode == "longpoll" and self.is_bot_token and not self._acquire_platform_lock(
            "chatlytics-bot-token", self._auth_token, "Chatlytics bot token",
        ):
            # Another gateway on this machine receives with this token, or the old one is still ending. DO NOT leave the
            # host's own code: at the start it takes each that ends in "_lock" as final (0.14 every time), so a gateway
            # with only this platform would end, with its scheduled jobs. With this one it asks again and takes over.
            if str(self.fatal_error_code or "").endswith("_lock"):
                self._set_fatal_error("chatlytics_token_in_use", self.fatal_error_message, retryable=True)
            await self._client.aclose()
            self._client = self._conns[0].client = None
            return False

        await self._log_boot_identity()

        # --- Inbound transport selection (v4.1) -----------------------
        # pull mode (inbound_mode "longpoll", the old name): do NOT start the
        # aiohttp webhook server; receive over the bot stream instead.
        # webhook mode (default) keeps the existing PUSH server untouched.
        if self.inbound_mode == "longpoll":
            self._mark_connected()
            # Idempotency: don't spawn a second inbound task on re-connect.
            if self._poll_task is None or self._poll_task.done():
                self._poll_task = asyncio.create_task(
                    self._inbound_loop(self._conns[0])
                )
                # v4.5.1 (review-d3 X1): belt + suspenders for the loop's
                # never-exit contract — if the task ever completes without
                # being cancelled, that is a dead inbound transport and MUST
                # be unmissable in the log.
                self._poll_task.add_done_callback(self._on_poll_task_done)
                self._conns[0].task = self._poll_task
                self._start_session_watch(self._conns[0], self._poll_task)
            logger.info(
                "chatlytics inbound: pull mode (receiving over the bot stream)"
            )
            # v4.6.0 (MULTIBOT): fan out to any additional bots. Runs AFTER
            # the primary is fully up and never raises — an extra bot that
            # cannot start must not fail the platform for the primary.
            await self._start_extra_bots()
            self._wire_plugins()
            # v4.5.2: a live inbound task IS connected — register so
            # chatlytics_* tools resolve this adapter on pull-only
            # gateways (BotDaddy "adapter is not connected" fix).
            _register_live_adapter(self)
            return True

        # --- Inbound webhook server (HERMES-03) -----------------------
        # Idempotency guard: if a previous connect() already started the
        # aiohttp runner and a caller invokes connect() again without
        # disconnect() in between (e.g. plugin reload, retry shim), skip
        # the rebind to avoid leaking the existing runner under a fresh
        # ``self._runner`` reference (MED-01 from 03-REVIEW).
        if self._runner is not None:
            logger.debug(
                "connect(): webhook server already running on %s:%d; skipping startup",
                self.webhook_host,
                self.webhook_port,
            )
            self._mark_connected()
            self._wire_plugins()
            _register_live_adapter(self)  # v4.5.2
            return True

        try:
            app = web.Application()
            app.router.add_post(self.webhook_path, make_webhook_handler(self))
            app.router.add_get("/health", make_health_handler())

            self._runner = web.AppRunner(app)
            await self._runner.setup()
            self._site = web.TCPSite(
                self._runner, self.webhook_host, self.webhook_port
            )
            await self._site.start()
            logger.info(
                "Chatlytics webhook server listening on %s:%d%s",
                self.webhook_host,
                self.webhook_port,
                self.webhook_path,
            )
        except OSError as exc:
            # Bind error -- tear down everything cleanly so the next
            # connect() can retry from a known-good state.
            if self._runner is not None:
                try:
                    await self._runner.cleanup()
                except Exception:  # noqa: BLE001 -- never let teardown raise
                    logger.exception("aiohttp runner cleanup raised; continuing")
                self._runner = None
                self._site = None
            await self._client.aclose()
            self._client = None
            logger.error(
                "%s webhook server failed to bind %s:%d (%s) — pick a free "
                "port via CHATLYTICS_WEBHOOK_PORT or stop the conflicting "
                "process.",
                _LOAD_FAIL_PREFIX,
                self.webhook_host,
                self.webhook_port,
                exc,
            )
            raise ChatlyticsConnectError(
                f"Chatlytics webhook server failed to bind "
                f"{self.webhook_host}:{self.webhook_port}: {exc}"
            ) from exc

        self._mark_connected()
        self._wire_plugins()
        _register_live_adapter(self)  # v4.5.2
        return True

    def _wire_plugins(self) -> None:
        """Let other plugins' ``ctx.register_platform_handler("chatlytics", ...)`` in. hermes-agent 0.14 has none."""
        wire = getattr(self, "_wire_plugin_handlers", None)
        if callable(wire):
            wire(None)

    def _on_poll_task_done(self, task: "asyncio.Task") -> None:
        """Done-callback for an inbound task (v4.5.1 — review-d3 X1).

        ``_inbound_loop`` never returns or raises while running, so this
        callback firing for anything other than a cancellation means that
        contract was somehow violated — inbound is DEAD until reconnect, which
        is the exact "silent bot" failure mode X1 exists to make unmissable.
        """
        if task.cancelled():
            return  # disconnect() — clean shutdown.
        # v4.6.0 (MULTIBOT): name WHICH bot died. With N loops running, "the
        # inbound task exited" is not actionable on its own — the operator
        # needs to know which WhatsApp account just went silent.
        who = next(
            (
                f" [{c.label} fp={c.fp}]"
                for c in self._conns
                if c.task is task and not c.is_primary
            ),
            "",
        )
        exc = task.exception()
        if exc is not None:
            logger.error(
                "chatlytics inbound task%s EXITED with %r — inbound is DEAD "
                "until the gateway reconnects (this should be impossible)",
                who,
                exc,
                exc_info=exc,
            )
        elif self._running:
            # Completed normally while we were still supposed to be running
            # (the client-is-None teardown-race guard is the only normal
            # return, and disconnect() flips _running first).
            logger.error(
                "chatlytics inbound task%s EXITED (returned while running) — "
                "inbound is DEAD until the gateway reconnects",
                who,
            )

    async def _log_boot_identity(self) -> None:
        """Best-effort GET /api/v1/bot/me after a successful health check.

        v4.2.0 (P3 survivability): closes the "gateway boots with 2 platforms
        instead of 3 and nobody notices" gap from the LOG side — when the
        plugin DOES load, the gateway log carries exactly one INFO line
        confirming the platform is live and which bot it authenticated as,
        so its ABSENCE is diagnostic. A 401/403 (rotated/revoked token) logs
        the unmissable :data:`_LOAD_FAIL_PREFIX` ERROR with rotate guidance.

        NEVER raises and NEVER fails connect(): legacy chatlytics servers
        without /api/v1/bot/me, operator-api_key deployments (the endpoint is
        bot-token-scoped), and offline test harnesses must keep the exact
        pre-v4.2.0 connect() behavior. Any non-auth failure logs at DEBUG.
        """
        if self._client is None:
            return
        try:
            resp = await self._client.get("/api/v1/bot/me")
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — probe is strictly best-effort
            logger.debug("boot identity probe failed: %s", exc)
            return
        if resp.status_code == 200:
            try:
                payload: Any = resp.json()
            except Exception:  # noqa: BLE001
                payload = None
            _note_own_session(self._conns[0] if self._conns else None, payload)
            await self._note_home_channel(payload)
            bot_name = extract_bot_name(payload) or "<unnamed bot>"
            logger.info(
                "chatlytics platform registered, authenticated as %s (fp=%s)",
                bot_name,
                _token_fingerprint(self._auth_token, 8),
            )
            inbound = inbound_warning(self.inbound_mode, payload)
            if inbound:
                logger.warning("chatlytics: %s", inbound)
        elif resp.status_code in (401, 403):
            logger.error(
                "%s bot token rejected (HTTP %d on /api/v1/bot/me, fp=%s) — %s",
                _LOAD_FAIL_PREFIX,
                resp.status_code,
                _token_fingerprint(self._auth_token, 8),
                map_connect_error(status_code=401),
            )
        else:
            logger.debug(
                "boot identity probe returned HTTP %d; skipping", resp.status_code
            )

    async def _note_home_channel(self, me: Any) -> None:
        """Take over the home channel the owner set with ``/sethome``.

        hermes-agent asks for that command, but the chatlytics server answers it, so hermes-agent never sees it. The
        server then names the chat in ``GET /api/v1/bot/me``. DO NOT let it replace a home channel that somebody set
        here unless the server named another chat before: only a change is newer for certain. "None" counts as not known,
        because the server says the same when it couldn't look the chat up. The saved name tells one that was taken over
        before from one that was set here.
        """
        if not isinstance(me, dict) or "home_channel" not in me:
            return
        found = me["home_channel"]
        chat = found.get("entity_jid") if isinstance(found, dict) else None
        if not isinstance(chat, str) or not _SEND_TARGET_JID_RE.fullmatch(chat):
            return
        before, self._server_home = self._server_home, chat
        if chat in (before, self.home_channel):
            return
        if before is None and self._home_was_set_here():
            logger.info("chatlytics: the server has another home channel; keeping the one set in CHATLYTICS_HOME_CHANNEL")
            return
        try:
            from gateway.config import HomeChannel
            from hermes_cli.config import save_env_value

            # As the host's own /sethome does: scheduled jobs read the .env, the running gateway its config.
            name = _sethome_name(chat)
            for key, value in (("CHATLYTICS_HOME_CHANNEL", chat), ("CHATLYTICS_HOME_CHANNEL_NAME", name)):
                await asyncio.to_thread(save_env_value, key, value)
            self.config.home_channel = HomeChannel(platform=self.platform, chat_id=chat, name=name)
        except Exception as exc:  # noqa: BLE001 -- a read-only .env must not cost the connection
            logger.warning("chatlytics: could not save the home channel set with /sethome: %s", type(exc).__name__)
            return
        self.home_channel = chat
        logger.info("chatlytics: took over the home channel that was set with /sethome")

    def _home_was_set_here(self) -> bool:
        home = self.home_channel or getattr(getattr(self.config, "home_channel", None), "chat_id", None)
        return bool(home) and _host_secret("CHATLYTICS_HOME_CHANNEL_NAME") != _sethome_name(home)

    async def disconnect(self) -> None:
        """Stop the aiohttp webhook server and close the httpx client.  Idempotent.

        Order matters: shut down the aiohttp server first (so no
        in-flight request handlers can issue further outbound calls
        through ``self._client``), then close the shared httpx client.
        """
        # Stop accepting new inbound work before tearing down transports so
        # the stream loop sees ``_running == False`` and exits its while.
        self._mark_disconnected()

        # chatlytics#451: a media turn still waiting for its follow-up text
        # goes out now, while the clients are still open.
        await self._flush_held_media()

        _LEFT_QUESTIONS.update(self._pending_questions)
        while len(_LEFT_QUESTIONS) > _PENDING_QUESTIONS_MAX:
            _LEFT_QUESTIONS.popitem(last=False)

        # v4.5.2: drop the live-adapter registry entry (identity-guarded —
        # a newer adapter that already re-registered is left untouched).
        _unregister_live_adapter(self)

        # Cancel the inbound task first so no in-flight dispatch uses
        # ``self._client`` after we close it below.
        if self._poll_task is not None:
            logger.info("Stopping Chatlytics inbound stream")
            self._poll_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._poll_task
            self._poll_task = None

        waiting = sum(len(queue.files) for queue in self._file_queues.values())
        if waiting:
            logger.warning("%d files were still waiting for the burst cap and are lost", waiting)
        senders = [self._file_queues.pop(lane).sender for lane in list(self._file_queues)]
        for sender in senders:
            sender.cancel()
        await asyncio.gather(*senders, return_exceptions=True)

        # Their clients are about to close, and a later request would open new ones that nothing closes.
        for late in list(self._late_bubbles):
            late.cancel()

        # v4.6.0 (MULTIBOT): tear down every EXTRA bot (index >= 1). The
        # primary's task is self._poll_task, cancelled above, and its client
        # is self._client, closed below — so this loop deliberately skips
        # index 0 rather than double-closing it. Each teardown is isolated:
        # one bot that raises on cancel/close must not strand the rest.
        for conn in self._conns[1:]:
            if conn.task is not None:
                conn.task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await conn.task
                conn.task = None
            if conn.client is not None:
                logger.info(
                    "Stopping Chatlytics inbound stream for %s (fp=%s)",
                    conn.label,
                    conn.fp,
                )
                try:
                    await conn.client.aclose()
                except Exception:  # noqa: BLE001 -- teardown never raises
                    logger.exception(
                        "extra bot fp=%s client close raised; continuing",
                        conn.fp,
                    )
                conn.client = None
        # Bindings point at now-closed clients; drop them so a reconnect
        # re-learns them from live inbound instead of reusing dead handles.
        self._chat_bot.clear()

        if self._runner is not None:
            logger.info("Stopping Chatlytics webhook server")
            try:
                await self._runner.cleanup()
            except Exception:  # noqa: BLE001 -- never let teardown raise
                logger.exception("aiohttp runner cleanup raised; continuing")
            self._runner = None
            self._site = None

        if self._client is not None:
            logger.info("Disconnecting from Chatlytics gateway")
            await self._client.aclose()
            self._client = None
        # v4.6.0: the primary conn shares the client just closed — drop the
        # duplicate reference so nothing can send through a closed handle.
        # The _BotConn objects themselves survive so reconnect() reuses them
        # (and their resolved labels) instead of re-probing identity.
        if self._conns:
            self._conns[0].client = None
            self._conns[0].task = None
        # Last: until here this process may still receive with the token.
        self._release_platform_lock()

    # --- Outbound (HERMES-02) ---------------------------------------------

    async def send(
        self,
        chat_id: str,
        content: str,
        reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> SendResult:  # type: ignore[name-defined]
        """POST /api/v1/send with ``{chatId, text, [accountId], [replyTo], ...}``.

        Returns a ``SendResult`` with ``success=True`` and the gateway's
        reported ``messageId`` on 200, otherwise ``success=False`` with
        the error in ``error`` and the raw status + body in
        ``raw_response``.
        """
        # v4.1.5 (telegram-style onboarding): degraded no-credential state.
        # Surface the relayable get-a-token prompt instead of the generic
        # "Adapter not connected" message so the user learns HOW to fix it.
        if self._no_credential or not self._auth_token:
            return SendResult(
                success=False,
                error=NO_TOKEN_PROMPT,
            )
        if self._client is None:
            return SendResult(
                success=False,
                error="Adapter not connected: call connect() before send()",
            )

        summon_key = self._summon_key_of(metadata)
        if summon_key and self._is_host_setup_notice(content):
            logger.info("chatlytics#956: left the host's setup notice out of summon scope=%s", summon_key)
            return SendResult(success=True)
        if read_scope.route_closed(summon_key, chat_id):
            return await self._summon_reply_not_posted(
                summon_key, chat_id, content, metadata, {"code": _ROUTE_EXPIRED, "message": _ROUTE_CLOSED_ERROR}
            )

        # P-19 session resolution + chatId/text/accountId base body — shared
        # with the v4.4.0 progress-bubble path via _build_send_body. send()
        # keeps the fail-loud contract: no resolvable WAHA session is an
        # operator-actionable error instead of chatlytics's generic 400.
        body_opt, session_err = self._build_send_body(chat_id, content, metadata)
        if body_opt is None:
            return SendResult(
                success=False,
                error=session_err,
                raw_response=_summon_refusal_raw(session_err),
            )
        body: Dict[str, Any] = body_opt
        if reply_to:
            body["replyTo"] = reply_to
        if metadata:
            # Merge non-conflicting metadata keys into the request body so
            # the gateway can accept platform-specific extras (e.g.
            # quoted-message context, link previews) without the adapter
            # owning a schema for them.  Reserved keys cannot be
            # overridden by the caller.
            #
            # HERMES-09 (closes 02-LOW-01): dropped reserved keys now emit
            # a WARNING so the caller learns their intent was unrealized
            # instead of silently mismatching the body shape.
            # HERMES-18 (closes Phase 9 INFO-02): reserved set lifted to
            # the module-level ``_RESERVED_BODY_KEYS`` constant so the
            # set stays in lockstep with the body-field assignments above.
            for key, value in metadata.items():
                # chatlytics#956: the summon's key is ours. It names a Hermes session, and the hub
                # has no use for it. DO NOT send it.
                if key == "thread_id" and read_scope.is_scope_key(value):
                    continue
                if key in _RESERVED_BODY_KEYS:
                    logger.warning(
                        "send() ignoring reserved metadata key %r "
                        "(would shadow body field)",
                        key,
                    )
                    continue
                body[key] = value

        # v4.4.0 (P7): progress-bubble edit-in-place. When a fresh bubble is
        # pending for this chat, POP it (consume exactly once) and ask the
        # server to EDIT that bubble into this reply instead of stacking a
        # second message. Server-side the edit is ownership-enforced and
        # falls back to a normal send automatically — a 200 always means
        # the text was delivered.
        edit_message_id: Optional[str] = None
        bubble = self._progress_bubbles.get(chat_id)
        bubble_owner = self._progress_bubble_owner.get(chat_id)
        if self.status_edit_in_place:
            edit_message_id = self._pop_progress_bubble(chat_id)
            if edit_message_id:
                body["edit_message_id"] = edit_message_id
        took_bubble = edit_message_id is not None

        logger.debug("send -> /api/v1/send chatId=%s len=%d", chat_id, len(content))

        # v4.6.0 (MULTIBOT): resolve the bearer that matches THIS chat's
        # bot. The bot token IS the routing decision — chatlytics pins the
        # WhatsApp session server-side from the bearer, so replying with
        # the wrong bot's token egresses on the wrong account. Falls back
        # to the primary client for unbound chats (pre-v4.6.0 behavior).
        _client = self._client_for_turn(chat_id, summon_key)

        try:
            response = await post_send(_client, body)
        except httpx.RequestError as exc:
            if not edit_message_id or isinstance(exc, DeliveryUnknown):
                return _transport_failure(exc)
            # Never lose the reply over the edit decoration: one more try as a plain send, which is a new
            # request to the server. The bubble stays behind as an acceptable residual.
            logger.debug("edit-tagged send failed for chat %s (%s); retrying once as plain send", chat_id, exc)
            body.pop("edit_message_id", None)
            edit_message_id = None  # retried plain — no edit outcome to log
            try:
                response = await post_send(_client, body)
            except httpx.RequestError as exc2:
                return _transport_failure(exc2)

        # v4.5.1 (review-d3 X16/M1): edit-tagged send that came back NON-200
        # also retries once as a plain send — previously only the transport-
        # error path retried, so a server that 500s on the edit decoration
        # lost the reply entirely. Not after a 207: part of the reply is there.
        if edit_message_id and response.status_code not in (200, 207):
            logger.warning(
                "edit-tagged send returned HTTP %d for chat %s; retrying "
                "once as plain send",
                response.status_code,
                log_id(chat_id),
            )
            body.pop("edit_message_id", None)
            edit_message_id = None
            try:
                response = await post_send(_client, body)
            except httpx.RequestError as exc2:
                return _transport_failure(exc2)

        # v4.5.1 (review-d3 X16/M6): a 200 with a NON-JSON body is a broken
        # contract, not a success — /api/v1/send always answers JSON, so a
        # raw HTML error page (proxy, captive portal, crashed middleware)
        # must not be reported as "delivered".
        try:
            payload: Any = response.json()
        except Exception:  # noqa: BLE001 -- json.JSONDecodeError + httpx variants
            snippet = (response.text or "")[:120]
            logger.warning(
                "send() got HTTP %d with a non-JSON body of %d characters for chat %s — "
                "treating as failure",
                response.status_code,
                len(response.text or ""),
                log_id(chat_id),
            )
            logger.debug("that body starts with %r", snippet)
            return SendResult(
                success=False,
                error=f"non-JSON response (HTTP {response.status_code})",
                raw_response={"raw_text": response.text},
                retryable=response.status_code >= 500,
            )

        # v4.5.1 (review-d3 X20): success derivation + message-id extraction
        # now reuse the shared helpers (_coerce_success_payload /
        # _extract_message_id) so send(), the media handlers, and the tool
        # layer agree on the contract (and the messageId/message_id
        # fallback ORDER no longer drifts between send() and the P7 bubble
        # path).
        if response.status_code == 207 and isinstance(payload, dict) and payload.get("partial"):
            return await self._finish_partial_send(_client, body, payload)

        success, error_msg = _coerce_success_payload(response.status_code, payload)
        if response.status_code == 409 and read_scope.note_route_refused(summon_key, chat_id, payload):
            return await self._summon_reply_not_posted(summon_key, chat_id, content, metadata, payload)
        if success:
            # v4.4.0 (P7): surface the server's edit outcome at DEBUG. A 200
            # means the text was delivered either way (the server falls back
            # to a plain send internally on edit failure / unknown ownership).
            if took_bubble and bubble and isinstance(payload, dict) and payload.get("not_sent"):
                await self._put_back_progress_bubble(chat_id, bubble, bubble_owner)
            elif edit_message_id and isinstance(payload, dict):
                if payload.get("edited"):
                    logger.debug(
                        "send edited progress bubble %s in place for chat %s",
                        edit_message_id,
                        chat_id,
                    )
                elif payload.get("edit_fallback"):
                    logger.debug(
                        "send edit fell back to plain send for chat %s "
                        "(edit_fallback=%s)",
                        chat_id,
                        payload.get("edit_fallback"),
                    )
            return SendResult(
                success=True,
                message_id=self._extract_message_id(payload),
                raw_response=payload,
            )

        result = SendResult(
            success=False,
            error=error_msg,
            raw_response=payload,
            retryable=response.status_code >= 500,
        )
        wait = _burst_cap_wait(response.status_code, error_msg)
        if wait is not None and "retry_after" in getattr(SendResult, "__dataclass_fields__", {}):
            # Issue #41: without this the host resends at once as plain text, which the same cap
            # refuses, and the reply is lost. A refused send never left the server, so sending
            # it again can't duplicate it. Hosts before retry_after keep the old behaviour.
            result.retry_after = wait
        return result

    async def _finish_partial_send(
        self, client: ChatlyticsClient, body: Dict[str, Any], payload: Dict[str, Any]
    ) -> SendResult:  # type: ignore[name-defined]
        """Send the rest of a long reply that was cut off, never the part that arrived (issue #1).

        A part that timed out may have arrived too (``unconfirmed_chunk``, server 6.388.0). DO NOT send it again, also
        not joined with the later ones: the server's duplicate guard can then stop all of them (chatlytics#2415).
        """
        text = str(body.get("text") or "")
        first = self._extract_message_id(payload)
        ids = [str(i) for i in payload.get("message_ids") or [] if i] or ([first] if first else [])
        rest_body = {k: v for k, v in body.items() if k not in ("replyTo", "edit_message_id")}
        uncertain = False
        unconfirmed: List[str] = []
        for left in reversed(range(_PARTIAL_ROUNDS + 1)):
            chunks = payload.get("remaining_chunks")
            parts = [str(c) for c in chunks] if isinstance(chunks, list) else []
            if not parts:
                uncertain = True  # A repeated answer leaves the text out, so there is nothing to finish from.
                break
            if payload.get("unconfirmed_chunk"):
                unconfirmed.append(parts.pop(0))
                payload = {**payload, "remaining_chunks": parts, "unconfirmed_chunk": None}  # counted once
            rest = "".join(parts)
            if not rest or not left:
                break
            logger.warning(
                "only %s of %s parts of a reply were delivered; sending the rest",
                payload.get("chunks_sent"), payload.get("chunks"),
            )
            try:
                response = await post_send(client, {**rest_body, "text": rest})
                answer = response.json()
            except DeliveryUnknown as exc:
                return _transport_failure(exc)
            except Exception as exc:  # noqa: BLE001 -- the rest did not go out: report the part that did
                logger.warning("the rest of a reply was not sent: %s", type(exc).__name__)
                break
            sent, error = _coerce_success_payload(response.status_code, answer)
            more = answer.get("message_ids") if isinstance(answer, dict) else None
            last = self._extract_message_id(answer)
            ids += [str(i) for i in more or [] if i] or ([last] if last else [])
            if sent and unconfirmed:
                rest = ""
                break
            if sent:
                result = SendResult(success=True, message_id=first or last, raw_response=answer)
                if len(ids) > 1 and "continuation_message_ids" in getattr(SendResult, "__dataclass_fields__", {}):
                    # The host edits the newest part, so that one is the message id.
                    result.message_id, result.continuation_message_ids = ids[-1], tuple(ids[:-1])
                return result
            if response.status_code == 207 and isinstance(answer, dict) and answer.get("partial"):
                payload = answer
                continue
            wait = _burst_cap_wait(response.status_code, error)
            if wait is None or left == 1:
                logger.warning("the rest of a reply was refused: %s", error)
                break
            await asyncio.sleep(wait)
        error = _coerce_success_payload(207, payload)[1]
        if unconfirmed and not uncertain:
            error = (
                f"{len(unconfirmed)} part(s) of this message were not confirmed and may have arrived. "
                + ("The text after that was not sent" if rest else "Everything else was delivered")
                + ". Do not send the whole message again"
            )
            logger.warning("%s", error)
        if unconfirmed or not hasattr(BasePlatformAdapter, "_is_partial_delivery"):
            error = f"{error} (timed out)"  # What keeps an older host from sending the whole reply again.
        raw: Dict[str, Any] = {**payload, "partial_overflow": True}
        if uncertain or unconfirmed:
            raw["delivery_uncertain"] = True
        if unconfirmed:
            raw["unconfirmed_text"] = unconfirmed
        if not uncertain and text.endswith(rest) and text != rest:
            # With nothing left to send this is the whole text, so hermes-agent doesn't add a part that may be there.
            raw["delivered_prefix"] = text[: len(text) - len(rest)]
        if ids:
            raw["last_message_id"] = ids[-1]
        return SendResult(
            success=False, message_id=ids[-1] if ids else None, error=error, raw_response=raw, retryable=False
        )

    async def send_typing(
        self,
        chat_id: str,
        metadata: Optional[Dict[str, Any]] = None,
        duration: float = 3.0,
    ) -> None:
        """POST /api/v1/typing with ``{chatId, action, duration}``.

        Compatible with the base class signature (which uses ``metadata``)
        and the Chatlytics-specific ``duration`` knob (default 3.0 s).
        ``metadata`` is accepted for base-class signature parity; the
        Chatlytics typing endpoint does not currently consume it.
        Errors are logged at DEBUG and swallowed -- typing is a UX
        hint, not a critical path.

        Operator-actionable surface area for sustained failures is in
        :meth:`_keep_typing`'s first-fire WARNING (HERMES-08 06-LOW-02),
        which uses :meth:`_send_typing_once` internally so it can detect
        degraded sends without forcing :meth:`send_typing` to raise.
        """
        await self._send_typing_once(chat_id, duration, metadata=metadata)

    async def _send_typing_once(
        self,
        chat_id: str,
        duration: float = 3.0,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """POST one typing request; return True on success, False on degraded.

        Internal helper introduced in HERMES-09 (closes 02-LOW-02 +
        LO-11): :meth:`send_typing` must stay quiet (DEBUG) on transport
        and non-200 failures so a flapping gateway does not flood logs,
        but :meth:`_keep_typing` still needs to know whether the FIRST
        fire failed so it can emit a WARNING (06-LOW-02 fix).  Returning
        a status bool lets both call sites share one request path.

        ``metadata`` is accepted for signature parity with
        :meth:`send_typing` (HERMES-18 LOW-01); the Chatlytics typing
        endpoint does not currently consume it, so the kwarg is
        silently dropped at the request layer. Forwarding it here
        keeps the helper future-proof if upstream ever evolves a
        metadata-aware typing endpoint.

        Not-connected branch (HERMES-18 INFO-04 doc clarification):
        when ``self._client is None`` (adapter never connected, or
        already disconnected), the helper returns ``False`` without
        attempting a request and without logging. The False is
        deliberately indistinguishable from a "gateway returned non-200"
        degraded result so callers like :meth:`_keep_typing` can apply
        one uniform "degraded first-fire" code path. Production callers
        always invoke this after ``connect()`` populates ``_client``;
        the branch exists to keep defensive callers (and pre-connect
        unit tests) safe rather than crash on attribute access.
        """
        if self._client is None:
            return False

        # chatlytics#956: from the account the reply will leave from. Only in bot mode: the legacy
        # path has never named a session here.
        key = self._summon_key_of(metadata)
        # The server answers 400 without ``action`` (issue #30). It has no use for ``duration``.
        typing_body: Dict[str, Any] = {"chatId": chat_id, "action": "start", "duration": float(duration)}
        if read_scope.route_closed(key, chat_id):
            return False
        if self._is_bot_token_mode():
            try:
                session = self._outbound_session(chat_id, key)
                routed_chat = self._summon_route_chat(chat_id, key)
            except read_scope.SummonSendRefused:
                return False
            if session:
                typing_body["session"] = session
            if routed_chat:
                typing_body["chatId"] = routed_chat
        try:
            # v4.6.0 (MULTIBOT): presence is chat-scoped — the typing
            # indicator must appear from the same WhatsApp account that is
            # about to send the reply.
            response = await self._client_for_turn(chat_id, key).post(
                "/api/v1/typing",
                json=typing_body,
            )
        except httpx.RequestError as exc:
            # HERMES-09 (closes 02-LOW-02 + LO-11): UX-hint endpoint;
            # DEBUG prevents log flood on a flapping gateway.
            logger.debug("send_typing transport error: %s", exc)
            return False

        if response.status_code != 200:
            logger.debug(
                "send_typing returned %s for chat %s",
                response.status_code,
                chat_id,
            )
            return False

        return True

    async def get_chat_info(self, chat_id: str) -> Optional[Dict[str, Any]]:
        """GET /api/v1/chat?chatId={id} with v3.0 three-way return contract.

        HERMES-13 (v3.0 BREAKING — see CHANGELOG entry
        "BREAKING — get_chat_info return shape"): replaces the v2.1
        ambiguous bare-``{}`` return with explicit semantics.

        Returns:

        - ``dict`` — chat-found. Gateway responded 200 with a JSON
          object payload. Returned as-is; the adapter does NOT
          validate the schema beyond ``isinstance(payload, dict)``.
        - ``None`` — chat-not-found legitimate empty. Gateway
          responded 200 with a falsy / non-dict body (``None``,
          ``{}``, ``[]``). Currently unreachable for known gateway
          versions but the code path is defined for forward-compat.

        Raises:

        - :class:`ChatlyticsLookupError` — on transport / auth /
          server / validation errors. ``exc.code`` is one of:

          - ``transport_error``  (``httpx.RequestError``)
          - ``auth_error``       (HTTP 401 / 403)
          - ``server_error``     (HTTP 5xx)
          - ``validation_error`` (HTTP 4xx other than 401/403, incl.
            **404 — unknown JID, NOT a legitimate empty**)
          - ``unknown_error``    (non-JSON body on 2xx, non-dict
            2xx payload, or adapter not connected)

        The 404-disambiguation rule is the trickiest case: a 404
        from the gateway means the JID was malformed or unknown —
        ``validation_error``, not legitimate empty. The empty branch
        (``None``) is reserved for HTTP 200 with a falsy body.
        """
        if self._client is None:
            raise ChatlyticsLookupError(
                "unknown_error",
                "Adapter not connected: call connect() before get_chat_info()",
            )

        try:
            # v4.6.0 (MULTIBOT): read the chat through the bot that serves it
            # — a bot only sees chats on its own WhatsApp session, so the
            # primary bearer would 404 on a proxy-bot-only chat.
            response = await (self._client_for_chat(chat_id) or self._client).get(
                "/api/v1/chat",
                params={"chatId": chat_id},
            )
        except httpx.RequestError as exc:
            logger.warning("get_chat_info transport error: %s", exc)
            raise ChatlyticsLookupError(
                "transport_error", f"Transport error: {exc}"
            ) from exc

        status = response.status_code
        if status in (401, 403):
            logger.warning(
                "get_chat_info auth error %s for chat %s", status, log_id(chat_id)
            )
            raise ChatlyticsLookupError(
                "auth_error", f"Authentication error: HTTP {status}"
            )
        if 500 <= status < 600:
            logger.warning(
                "get_chat_info server error %s for chat %s", status, log_id(chat_id)
            )
            raise ChatlyticsLookupError(
                "server_error", f"Server error: HTTP {status}"
            )
        if 400 <= status < 500:
            # 404 from gateway for an unknown chatId is validation_error per
            # the v3.0 contract (NOT a legitimate empty).
            logger.warning(
                "get_chat_info validation error %s for chat %s",
                status,
                log_id(chat_id),
            )
            raise ChatlyticsLookupError(
                "validation_error", f"Validation error: HTTP {status}"
            )
        # 2xx path.
        try:
            payload = response.json()
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "get_chat_info JSON decode failed on 2xx response: %s", exc
            )
            raise ChatlyticsLookupError(
                "unknown_error", f"Malformed JSON in 2xx response: {exc}"
            ) from exc

        if not payload:
            # Legitimate empty: gateway 200 with falsy body (None, {}, []).
            return None
        if not isinstance(payload, dict):
            # 2xx with non-dict body — treat as malformed.
            raise ChatlyticsLookupError(
                "unknown_error",
                f"Expected dict payload, got {type(payload).__name__}",
            )
        return payload

    # --- Media handlers (HERMES-04 / HERMES-15) ---------------------------

    def _enforce_upload_allowlist(self, candidate: Path) -> Path:
        """Resolve + allowlist-check a local upload path. HI-01 fix preserved.

        Returns the resolved ``Path`` on success. Raises
        :class:`PermissionError` when ``CHATLYTICS_UPLOAD_ALLOWED_ROOTS`` is set
        and the path is outside every configured root.

        Used by :meth:`_resolve_media_file_field` from BOTH the explicit
        ``Path`` object branch and the implicit ``str`` + ``exists()``
        branch (HERMES-15). Pulled out so the security check has exactly
        one canonical implementation site — drift here would silently
        weaken HI-01.
        """
        try:
            resolved = candidate.expanduser().resolve()
        except (OSError, RuntimeError) as exc:
            raise PermissionError(
                f"Cannot resolve upload path {str(candidate)!r}: {exc}"
            ) from exc
        if not self.uploads_limited:
            return resolved
        if not self.upload_allowed_roots:
            raise PermissionError(
                "CHATLYTICS_UPLOAD_ALLOWED_ROOTS is set, but names no folder that can be used. "
                "Give absolute paths, or remove the setting to send files from any folder."
            )
        for root in self.upload_allowed_roots:
            # Path.is_relative_to landed in 3.9; we pin >=3.10 in
            # pyproject so this is safe. Equality also matches
            # uploading the root itself when it's a regular file.
            try:
                if resolved == root or resolved.is_relative_to(root):
                    return resolved
            except AttributeError:
                # Defensive fallback for 3.8 hosts if a downstream
                # consumer ever loosens the >=3.10 pin in pyproject.
                rs = str(resolved)
                rr = str(root)
                if rs == rr or rs.startswith(rr + os.sep):
                    return resolved
        raise PermissionError(
            f"Refusing upload outside CHATLYTICS_UPLOAD_ALLOWED_ROOTS: "
            f"{resolved}"
        )

    def _make_send_result(self, response: httpx.Response) -> "SendResult":
        """Convert a Chatlytics send-media response into a SendResult.

        Shared by all 6 media handlers so the success/error mapping
        matches :meth:`send` exactly.  Delegates success derivation to
        :func:`_coerce_success_payload` (MD-01 dedup — adapter,
        standalone-send, and tool layer all use the same predicate).
        """
        try:
            payload: Any = response.json()
        except Exception:  # noqa: BLE001
            payload = {"raw_text": response.text}

        success, error_msg = _coerce_success_payload(response.status_code, payload)
        if success:
            return SendResult(
                success=True,
                # v4.5.1 (review-d3 X20): shared extractor — same
                # message_id/messageId/waha-echo fallback order as send()
                # and the P7 bubble path.
                message_id=self._extract_message_id(payload),
                raw_response=payload,
            )

        return SendResult(
            success=False,
            error=error_msg,
            raw_response=payload,
            retryable=response.status_code >= 500,
        )

    async def _resolve_media_file_field(
        self,
        resource: Union[str, Path, bytes, bytearray],
        *,
        upload_filename: Optional[str] = None,
        content_type: Optional[str] = None,
    ) -> Union[Dict[str, str], str]:
        """Resolve a media resource to the WAHA ``file`` payload field.

        Media-send fix: ``POST /api/v1/send`` forwards the body verbatim to
        WAHA, which reads the media from a ``file`` field (see src/send.ts
        ``buildFilePayload``). A local file/bytes resource is inlined as base64
        here. One too large for that raises :class:`FileTooLarge`, and
        :meth:`_send_media_payload` uploads it.

        Returns:

        - ``{"url": <https-url>, ...}`` for a remote URL (passthrough — WAHA
          fetches it; mimetype/filename added when derivable so WAHA renders
          proper media instead of a generic attachment).
        - ``{"data": <base64>, "mimetype": ..., "filename": ...}`` for a
          local ``Path`` / existing string path / raw bytes (inlined).

        Blocking file reads run off the event loop via ``asyncio.to_thread``
        (preserves the 04-MED-02 fix).

        Raises ``PermissionError`` (path outside the upload allowlist),
        ``ValueError`` (unresolvable input), or ``OSError`` (read failure);
        all are caught and surfaced by :meth:`_send_media_payload`.
        """
        # Branch 1: raw bytes — inline as base64.
        if isinstance(resource, (bytes, bytearray)):
            if len(resource) > INLINE_FILE_MAX_BYTES:
                raise FileTooLarge(len(resource))
            name = upload_filename or "upload.bin"
            ctype = content_type or _guess_content_type(name)
            return {
                "data": base64.b64encode(bytes(resource)).decode("ascii"),
                "mimetype": ctype,
                "filename": name,
            }

        # Branch 2: explicit Path object — local file, allowlist-enforced.
        if isinstance(resource, Path):
            resolved = self._enforce_upload_allowlist(resource)
            content, basename = await asyncio.to_thread(
                _read_inline_file, str(resolved)
            )
            name = upload_filename or basename
            ctype = content_type or _guess_content_type(name)
            return {
                "data": base64.b64encode(content).decode("ascii"),
                "mimetype": ctype,
                "filename": name,
            }

        # Branch 3: URL string — passthrough (WAHA fetches it).
        if isinstance(resource, str) and resource.startswith(("http://", "https://")):
            return _url_file_field(resource, upload_filename, content_type)

        # Branch 4: string path that exists on disk — local file, inlined.
        if isinstance(resource, str) and Path(resource).expanduser().exists():
            resolved = self._enforce_upload_allowlist(Path(resource))
            content, basename = await asyncio.to_thread(
                _read_inline_file, str(resolved)
            )
            name = upload_filename or basename
            ctype = content_type or _guess_content_type(name)
            return {
                "data": base64.b64encode(content).decode("ascii"),
                "mimetype": ctype,
                "filename": name,
            }

        # Branch 5: unresolvable input — clean ValueError.
        raise ValueError(
            "resource must be a URL (http://, https://) or a local "
            f"file path that exists; got {type(resource).__name__}="
            f"{resource!r}"
        )

    async def _send_media_payload(
        self,
        chat_id: str,
        media_kind: str,
        resource: Union[str, bytes, bytearray],
        *,
        caption: Optional[str] = None,
        filename: Optional[str] = None,
        content_type: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        queue_as: Optional[_Shown] = None,
    ) -> "SendResult":
        """Resolve resource -> file field, build body, POST /api/v1/send.

        Shared body for the media handlers. Media-send fix: routes through
        the REAL endpoint ``POST /api/v1/send`` (NOT the non-existent
        ``/api/v1/send-media``) with a top-level ``type`` field — mirroring
        how :meth:`send` carries text. ``media_kind`` maps to the
        ``/api/v1/send`` ``type`` value via :data:`_MEDIA_KIND_TO_SEND_TYPE`;
        the media itself rides the WAHA ``file`` passthrough field built by
        :meth:`_resolve_media_file_field` (remote URL or base64-inlined local
        bytes), or :meth:`_upload_file` for a larger local file.

        With ``queue_as``, its name in the chat, a file that the burst cap refuses is sent later, and counts as sent.
        """
        if self._client is None:
            return SendResult(
                success=False,
                error="Adapter not connected: call connect() before sending media",
            )

        file_field: Any = {}
        too_large: Optional[FileTooLarge] = None  # for the send request itself
        try:
            file_field = await self._resolve_media_file_field(
                resource,
                upload_filename=filename,
                content_type=content_type,
            )
        except FileNotFoundError as exc:
            return SendResult(success=False, error=f"File not found: {exc}")
        except PermissionError as exc:
            # HI-01 surface: path is outside CHATLYTICS_UPLOAD_ALLOWED_ROOTS
            # (only when that is set). Distinct from a
            # generic OSError so the tool layer / operator can tell why.
            return SendResult(success=False, error=f"Permission denied: {exc}")
        except FileTooLarge as exc:
            too_large = exc.with_traceback(None)  # which would keep what was read in memory
        except ValueError as exc:
            # resource was neither a URL, a Path, nor an existing string path.
            return SendResult(success=False, error=f"Invalid resource: {exc}")
        except OSError as exc:
            return SendResult(success=False, error=f"File read error: {exc}")
        except RuntimeError as exc:
            return SendResult(success=False, error=str(exc))

        # Reuse the P-19 session/chatId/accountId resolution shared with
        # send() + the progress bubble. Fail loud when no WAHA session can be
        # resolved (same contract as send()).
        summon_key = self._summon_key_of(metadata)
        if read_scope.route_closed(summon_key, chat_id):
            return SendResult(success=False, error=_ROUTE_CLOSED_ERROR, raw_response={"code": _ROUTE_EXPIRED})
        body, session_err = self._build_send_body(chat_id, "", metadata)
        if body is None:
            return SendResult(
                success=False,
                error=session_err,
                raw_response=_summon_refusal_raw(session_err),
            )
        # Media has no text body; ``file`` + optional ``caption`` carry it.
        body.pop("text", None)
        send_type = _MEDIA_KIND_TO_SEND_TYPE[media_kind]
        body["type"] = send_type
        body["file"] = file_field
        if caption:
            body["caption"] = _rtl_align(caption)
        # A caller-supplied display filename overrides the file-field default
        # for documents (the recipient sees this name on the attachment).
        if filename and media_kind in {"document", "image_file"}:
            body["filename"] = filename
        # v4.6.0 (MULTIBOT): same bearer-is-routing rule as send() — media must
        # egress on the account bound to this chat, and an upload is only for the
        # bot that made it.
        client = self._client_for_turn(chat_id, summon_key)
        # Only a tool call has a time limit. A file in a reply gets all the time it needs.
        started, times = time.monotonic(), (None, None) if queue_as is not None else _tool_times()
        upload_end, end = (None if t is None else started + t for t in times)
        upload: Optional[_Upload] = None
        if too_large or ("data" in file_field and _json_size(body) > _BODY_MAX_BYTES):
            upload = _Upload(send_type, resource, filename, content_type, too_large)
            uploaded = await self._upload_file(client, upload, upload_end)
            if isinstance(uploaded, SendResult):
                return uploaded
            body["file"] = uploaded

        logger.debug(
            "send_media (%s -> type=%s) -> /api/v1/send chatId=%s",
            media_kind,
            body["type"],
            chat_id,
        )

        # Video/animation transcode is slow server-side — wait longer than the
        # ~30s client default (the root cause of send_animation/send_video
        # ReadTimeouts). Other media uses a moderate window for large uploads.
        media_timeout = (
            _MEDIA_VIDEO_TIMEOUT if send_type == "video" else _MEDIA_DEFAULT_TIMEOUT
        )
        lane = _Lane(chat_id, client, summon_key, send_type == "voice")
        later = queue_as is not None and _QueuedFile(
            body, queue_as, metadata, media_timeout, time.monotonic() + _QUEUED_FILE_MAX_S, upload)
        if later and upload and lane.voice:
            # hermes-agent deletes a spoken reply right after it was sent. Other files stay where they are.
            with contextlib.suppress(OSError):
                sound = await asyncio.to_thread(self._enforce_upload_allowlist(Path(resource)).read_bytes)
                later.upload = upload._replace(resource=sound, filename=body["file"]["filename"])
        # DO NOT try a file first when others wait: it would overtake them.
        if later and lane in self._file_queues and self._queue_file(lane, later):
            return SendResult(success=True, raw_response={"queued": True})
        try:
            result, capped = await self._post_media(lane, body, media_timeout, upload, upload_end, end)
        except asyncio.TimeoutError:
            return _transport_failure(DeliveryUnknown("still being sent"))
        except httpx.RequestError as exc:
            return _transport_failure(exc)
        # Issue #41: the host sends a refused text again after the burst cap's window, but not a file.
        # A refused send never left the server, so this can't send the file twice.
        if later and capped and self._queue_file(lane, later):
            return SendResult(success=True, raw_response={"queued": True})
        return result

    async def _post_media(
        self, lane: _Lane, body: Dict[str, Any], timeout: Any, upload: Optional[_Upload],
        upload_end: Optional[float] = None, end: Optional[float] = None,
    ) -> Tuple["SendResult", bool]:
        """Send a file: the result, and whether the burst cap refused it. ``asyncio.TimeoutError`` at ``end``."""
        request_id = uuid.uuid4().hex
        response = await _until(end, post_send(lane.client, body, timeout=timeout, request_id=request_id))
        if upload and response.status_code == 410 and _json_answer(response).get("code") == "upload_not_found":
            # A server update can remove an upload early. Nothing was sent. DO NOT use a new request id here.
            uploaded = await self._upload_file(lane.client, upload, upload_end)
            if isinstance(uploaded, SendResult):
                return uploaded, False
            body["file"] = uploaded
            response = await _until(end, post_send(lane.client, body, timeout=timeout, request_id=request_id))
        if lane.summon_key and response.status_code == 409:
            # A file can't move to the owner's DM here. The refusal goes to the host and the log.
            closed = read_scope.note_route_refused(lane.summon_key, lane.chat_id, _json_answer(response) or None)
            logger.error(
                "chatlytics#956: summon media not posted: HTTP 409 chat=%s scope=%s route_closed=%s",
                log_id(lane.chat_id), lane.summon_key, closed,
            )
        return self._make_send_result(response), _burst_cap_wait(response.status_code, response.text) is not None

    def _queue_file(self, lane: _Lane, file: _QueuedFile) -> bool:
        """Send ``file`` when the burst cap allows it, without holding up the chat. False if too many wait already."""
        queue = self._file_queues.get(lane)
        if (queue is not None and len(queue.files) >= _QUEUED_FILES_PER_CHAT
                or sum(len(q.files) for q in self._file_queues.values()) >= _QUEUED_FILES_MAX):
            logger.warning("too many files wait for the burst cap already; one is not sent")
            return False
        if queue is None:
            files: "Deque[_QueuedFile]" = deque()
            queue = self._file_queues[lane] = _Queue(files, asyncio.create_task(self._send_queued_files(lane, files)))
        queue.files.append(file)
        logger.info("a file waits for the burst cap; %d waiting in this chat", len(queue.files))
        return True

    def _drop_queued_files(self, env: Dict[str, Any], conn: Optional["_BotConn"]) -> None:
        """/stop and /new end the files that still wait in the chat, for the bot that got the command."""
        client = conn.client if conn is not None else self._client
        for lane in list(self._file_queues):
            if (lane.chat_id, lane.client) != (env.get("entity_jid"), client):
                continue
            turn = self._summon_turns.get(lane.summon_key) if lane.summon_key else None
            # The same rule as _stop_summon_of: a command on another session is not for the summon (chatlytics#951).
            if turn is not None and turn.session != env.get("session_id"):
                continue
            queue = self._file_queues.pop(lane)
            queue.sender.cancel()
            logger.info("%s: %d waiting files are not sent", env.get("action"), len(queue.files))

    async def _send_queued_files(self, lane: _Lane, files: "Deque[_QueuedFile]") -> None:
        for conn in self._conns:
            if conn.client is lane.client:
                _TURN_BOT.set((lane.chat_id, conn.fp))  # a notice about a file leaves with the same token
        pace = lane.client.pace
        try:
            while files:
                file = files[0]
                # In a chat that never goes quiet, the last try comes when the file's time is over.
                while (left := file.until - time.monotonic()) > 0:
                    wait = pace.message_wait() if lane.voice else pace.file_wait()
                    if wait <= 0:
                        break
                    await asyncio.sleep(min(wait, left))
                unclear = False
                try:
                    if read_scope.route_closed(lane.summon_key, lane.chat_id):
                        logger.warning("%d waiting files are not sent: %s", len(files), _ROUTE_CLOSED_ERROR)
                        return
                    result, capped = await self._post_media(lane, file.body, file.timeout, file.upload)
                    if capped and time.monotonic() < file.until:
                        continue  # the pace knows about it, so the next wait is long enough
                except httpx.RequestError as exc:
                    result, unclear = _transport_failure(exc), isinstance(exc, DeliveryUnknown)
                except Exception as exc:  # noqa: BLE001 -- the other files still have to go out
                    result = SendResult(success=False, error=type(exc).__name__)
                files.popleft()
                if not result.success:
                    logger.warning("a file that waited for the burst cap was not sent: %s", result.error)
                    await self._tell_queued_file_lost(lane.chat_id, file, unclear)
        finally:
            queue = self._file_queues.get(lane)
            if queue is not None and queue.files is files:
                del self._file_queues[lane]

    async def _tell_queued_file_lost(self, chat_id: str, file: _QueuedFile, unclear: bool) -> None:
        line = _unclear_line(file.shown) if unclear else _lost_line(file.shown)
        await self._tell_about_files(chat_id, [(file.shown.host_kind, line)], file.metadata, failed=not unclear)

    async def _upload_file(
        self, client: Any, upload: _Upload, end: Optional[float] = None
    ) -> Union[Dict[str, str], "SendResult"]:
        """Upload a file that doesn't fit in the send request: its ``file`` field, or why it can't be sent.

        ``end`` is when it must be done, by ``time.monotonic()``.
        """
        send_type, resource, filename, content_type, too_large = upload
        try:
            # Asked each time: larger files are rare, and a server update needs no restart here.
            me = await _until(end, self._ask_limits(client))
            if me.status_code == 429 or me.status_code >= 500:
                return self._make_send_result(me)
            limit = _upload_limit(me, send_type)
            if limit is None:
                return SendResult(success=False, error=str(too_large or _BODY_TOO_LARGE),
                                  raw_response=too_large.answer if too_large else None)
            if isinstance(resource, (bytes, bytearray)):
                source: Any = resource
                size, name = len(resource), filename or "upload.bin"
            else:
                source = self._enforce_upload_allowlist(Path(resource))
                size, name = (await asyncio.to_thread(source.stat)).st_size, filename or source.name
            if size > limit:
                over = FileTooLarge(size, limit)
                return SendResult(success=False, error=str(over), raw_response=over.answer)
            mimetype = content_type or _guess_content_type(name)

            response = await _until(end, self._try_upload(client, source, size, send_type))
        except asyncio.TimeoutError:  # DO NOT move this below OSError, which it is a kind of since Python 3.11
            return SendResult(success=False, error="The upload took too long. Nothing was sent.")
        except httpx.RequestError as exc:
            return _transport_failure(exc)
        except OSError as exc:
            return SendResult(success=False, error=f"File read error: {exc}. Nothing was sent.")
        answer = _json_answer(response)
        upload_id = answer.get("upload_id")
        if response.status_code not in (200, 201) or not isinstance(upload_id, str) or not upload_id:
            result = self._make_send_result(response)
            if result.success:
                return SendResult(success=False, error="The server gave no id for the uploaded file. Nothing was sent.")
            return result
        if answer.get("size", size) != size:
            return SendResult(success=False, error="The file changed or was cut off during the upload. Nothing was sent.")
        logger.info("uploaded a file of %s", _shown_size(size))
        stem, ending = os.path.splitext(name)
        return {"upload_id": upload_id, "mimetype": mimetype, "filename": stem[:_FILE_NAME_MAX - len(ending)] + ending}

    async def _ask_limits(self, client: Any) -> httpx.Response:
        """``GET /api/v1/bot/me``. A busy server or one in trouble says nothing about uploads, so it is asked again."""
        for tries_left in (2, 1, 0):
            me = await client.get("/api/v1/bot/me")
            wait = _busy_wait(me) if me.status_code == 429 or me.status_code >= 500 else None
            if wait is None or not tries_left:
                break
            await asyncio.sleep(wait)
        return me

    async def _try_upload(self, client: Any, source: Any, size: int, send_type: str) -> httpx.Response:
        """One upload, again when the server is busy or the answer got lost.

        Nothing is sent yet, so a second copy does no harm: the server deletes the unused one.
        """
        lost = False
        for tries_left in (2, 1, 0):
            wait: Optional[float] = 1.0
            try:
                # DO NOT put the file's name in the address: addresses end up in server logs.
                response = await client.upload("/api/v1/bot/media/uploads", source, size=size, params={"type": send_type})
            except httpx.RequestError as exc:
                if lost or not tries_left:
                    raise
                lost, why = True, type(exc).__name__
            else:
                why = f"HTTP {response.status_code}"
                if response.status_code in (429, 503) and _json_answer(response):
                    wait = _busy_wait(response)
                elif lost or not (response.status_code == 408 or response.status_code >= 500):
                    wait = None
                else:
                    lost = True
                if wait is None or not tries_left:
                    break
            logger.warning("uploading a file failed (%s); trying again in %.0f s", why, wait)
            await asyncio.sleep(wait)
        return response

    async def _send_file(
        self, chat_id: str, kind: str, from_host: Optional[_Resource], resource: Optional[_Resource], **options: Any
    ) -> "SendResult":
        """hermes-agent names the file by its own argument (``file_path``, ``image_url``, ...), the plugin's tools say
        ``resource``. DO NOT rename the host's: it passes them by name, and a wrong one lost every attached file.
        """
        from_tool = resource is not None
        result = await self._send_media_payload(
            chat_id, kind, resource if from_tool else from_host,
            queue_as=None if from_tool else _shown_file(kind, from_host), **options
        )
        if from_tool or result.success:
            return result  # A tool tells the agent.
        # For a file in a reply, hermes-agent only says that it couldn't be delivered, also when it may have arrived.
        file = _shown_file(kind, from_host)
        raw = result.raw_response if isinstance(result.raw_response, dict) else {}
        unclear = bool(raw.get("delivery_uncertain"))
        line = _unclear_line(file) if unclear else _too_big_line(file, raw)
        batch = _batch_lines.get()
        if line is None:
            if batch is not None:
                batch[None].append((file.host_kind, _lost_line(file)))
            return result
        if batch is not None:
            batch[unclear].append((file.host_kind, line))
        elif await self._tell_about_files(
            chat_id, [(file.host_kind, line)], options.get("metadata"), failed=not unclear
        ):
            result.raw_response = {**raw, "failure_notice_sent": True}
        return result

    async def _tell_about_files(
        self, chat_id: str, lines: List[Tuple[str, str]], metadata: Optional[Dict[str, Any]], failed: bool = True
    ) -> bool:
        """Say in the chat which files didn't arrive. False if it didn't go out, so hermes-agent sends its own notice."""
        # emit_warning keeps to the operator's setting for warnings, and gives None when they are off. 0.14 has none.
        say = getattr(self, "emit_warning", None) or self.send
        text = "\n".join(line for _, line in lines)
        host = "" if not failed or _host_speaks_english() else _host_text(
            "media_delivery_failed", kind=_host_text("media_kind." + lines[0][0]))
        try:
            told = await say(chat_id, f"{host}\n{text}" if host else "\u26a0\ufe0f " + text, metadata=metadata)
        except Exception as exc:  # noqa: BLE001 -- the other files still have to go out
            logger.warning("could not say that a file was not sent: %s", type(exc).__name__)
            return False
        return told is None or bool(told.success)

    async def send_multiple_images(
        self, chat_id: str, images: List[Tuple[str, str]], metadata: Optional[Dict[str, Any]] = None, *args: Any, **kwargs: Any
    ) -> Any:
        """hermes-agent's own loop, with one notice for all pictures that are too big, and one for those that
        may have arrived. It says nothing itself when
        only some are lost."""
        batch: Dict[Optional[bool], List[Tuple[str, str]]] = {False: [], True: [], None: []}
        token = _batch_lines.set(batch)
        try:
            result = await super().send_multiple_images(chat_id, images, metadata, *args, **kwargs)
        finally:
            _batch_lines.reset(token)
        others = batch.pop(None)
        if batch[True]:
            # hermes-agent's notice names no picture, so it would also call those lost that may have arrived.
            batch[False] += others
        told = 0
        for unclear, lines in batch.items():
            if lines and await self._tell_about_files(chat_id, lines, metadata, failed=not unclear):
                told += len(lines)
        if told and told == len(images) and result is not None:
            raw = result.raw_response if isinstance(result.raw_response, dict) else {}
            result.raw_response = {**raw, "failure_notice_sent": True}
        return result

    async def send_image(
        self,
        chat_id: str,
        image_url: Optional[_Resource] = None,
        caption: Optional[str] = None,
        reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        *,
        resource: Optional[_Resource] = None,
        **kwargs: Any,
    ) -> "SendResult":
        """Send an image as a native WhatsApp photo attachment.

        HERMES-15 (v3.0 BREAKING — library API): unified resource shape.
        Callers pass ``resource`` in any of four forms; the adapter auto-detects
        which branch applies in :meth:`_resolve_media_file_field`:

        - ``http(s)://...`` ``str`` — sent as a link.
        - ``Path`` object — local file, sent inline.
        - ``str`` whose ``Path(s).exists()`` is true — local file (the
          adapter resolves + sends it the same as the ``Path`` branch).
        - ``bytes`` / ``bytearray`` — sent inline too (preserved
          from HERMES-04).
        - Anything else — :class:`ValueError`, surfaced by
          :meth:`_send_media_payload` as
          ``SendResult(success=False, ...)``.

        ``caption`` is optional. ``reply_to`` / ``metadata`` are
        accepted for base-class signature parity but currently ignored
        — the Chatlytics send-media endpoint does not expose
        per-message reply context.

        ``**kwargs`` is swallowed for forward-compat with upstream base
        signature evolution (HI-03 fix from HERMES-08): future Hermes
        versions may add new kwargs (``priority``, ``force_native``,
        etc.) that this override should not trip on.

        See CHANGELOG entry "BREAKING — adapter send_* unified resource
        shape" for migration guidance from v2.x callers.
        """
        return await self._send_file(
            chat_id, "image", image_url, resource, caption=caption, metadata=metadata
        )

    async def send_animation(
        self,
        chat_id: str,
        animation_url: Optional[_Resource] = None,
        caption: Optional[str] = None,
        reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        *,
        resource: Optional[_Resource] = None,
        **kwargs: Any,
    ) -> "SendResult":
        """Send an animated GIF / short MP4 as inline video.

        Chatlytics's gateway delivers gif/mp4 animations under
        ``mediaType=video`` (the WhatsApp protocol has no native GIF
        primitive; clients render short MP4s in a loop instead).

        ``**kwargs`` is swallowed for forward-compat with upstream base
        signature evolution (HI-03 fix from HERMES-08).

        HERMES-15: ``resource`` accepts URL str, Path, string path, or
        bytes (auto-detected by :meth:`_resolve_media_file_field`).
        """
        return await self._send_file(
            chat_id, "animation", animation_url, resource, caption=caption, metadata=metadata
        )

    async def send_voice(
        self,
        chat_id: str,
        audio_path: Optional[_Resource] = None,
        caption: Optional[str] = None,
        reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        *,
        resource: Optional[_Resource] = None,
        **kwargs: Any,
    ) -> "SendResult":
        """Send speech as a voice message, and other audio from hermes-agent as a file.

        hermes-agent sends every audio file here, music too. ``resource`` comes from the plugin's voice tool,
        which was asked for a voice message, so that is always one.
        """
        kind = "voice" if resource is not None or _is_speech(audio_path, kwargs.get("is_voice")) else "document"
        return await self._send_file(
            chat_id, kind, audio_path, resource, caption=caption, metadata=metadata
        )

    async def send_video(
        self,
        chat_id: str,
        video_path: Optional[_Resource] = None,
        caption: Optional[str] = None,
        reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        *,
        resource: Optional[_Resource] = None,
        **kwargs: Any,
    ) -> "SendResult":
        """Send a video as inline playable media.

        HERMES-15: ``resource`` accepts URL str, Path, string path, or
        bytes (auto-detected by :meth:`_resolve_media_file_field`).
        """
        return await self._send_file(
            chat_id, "video", video_path, resource, caption=caption, metadata=metadata
        )

    async def send_document(
        self,
        chat_id: str,
        file_path: Optional[_Resource] = None,
        caption: Optional[str] = None,
        file_name: Optional[str] = None,
        reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        *,
        resource: Optional[_Resource] = None,
        **kwargs: Any,
    ) -> "SendResult":
        """Send a generic file as a downloadable WhatsApp document.

        ``file_name`` is the displayed attachment name in the recipient's
        chat -- it does NOT have to match the local path's basename.
        When omitted and ``resource`` is a local path or bytes, we fall
        back to the basename / a generic ``upload.bin``.

        HERMES-15: ``resource`` accepts URL str, Path, string path, or
        bytes (auto-detected by :meth:`_resolve_media_file_field`).
        """
        # base signature uses ``file_name``; we ALSO accept ``filename``
        # via kwargs because every other handler in this module uses the
        # shorter spelling.
        if file_name is None and "filename" in kwargs:
            file_name = kwargs.pop("filename")
        return await self._send_file(
            chat_id,
            "document",
            file_path,
            resource,
            caption=caption,
            filename=file_name,
            metadata=metadata,
        )

    async def send_image_file(self, chat_id: str, image_path: _Resource, *args: Any, **kwargs: Any) -> "SendResult":
        """hermes-agent sends a local picture with this one. DO NOT remove it again: without it the picture is lost."""
        return await self.send_image(chat_id, image_path, *args, **kwargs)

    # --- UX polish (HERMES-04 + HERMES-08 BL-01 fix) -----------------------

    async def _keep_typing(
        self,
        chat_id: str,
        interval: float = 30.0,
        metadata: Optional[Dict[str, Any]] = None,
        stop_event: Optional[asyncio.Event] = None,
    ) -> None:
        """Continuously refresh the typing bubble until cancelled.

        BL-01 fix (HERMES-08): this method is now a plain coroutine that
        matches the upstream ``BasePlatformAdapter._keep_typing`` call
        site signature.  The base class invokes::

            asyncio.create_task(
                self._keep_typing(chat_id, metadata=..., stop_event=...)
            )

        on every inbound message (see
        ``gateway/platforms/base.py:1787-1792``).  In v2.0 this method
        was decorated ``@asynccontextmanager`` and crashed with
        ``TypeError: a coroutine was expected, got
        _AsyncGeneratorContextManager`` AND ``unexpected keyword
        argument 'metadata'``.  The async-cm flavor has been moved to
        :meth:`_typing_scope` (preserved for in-plugin tool handlers).

        Behavior:

        - Fires ``send_typing(chat_id, duration=30.0)`` immediately so
          the bubble appears without waiting ``interval`` seconds.
        - Initial-fire failure logs at WARNING (operator-actionable;
          06-LOW-02 fix).  Subsequent heartbeat failures stay at DEBUG
          to prevent log flood on a flapping gateway.
        - Reissues the typing request every ``interval`` seconds.
        - Respects ``stop_event.is_set()`` between sleeps.
        - Respects ``asyncio.CancelledError`` at any point.
        - ``metadata`` is accepted for base-class signature parity;
          Chatlytics's typing endpoint does not consume it currently.

        ``interval`` defaults to 30 s to match the WhatsApp typing TTL;
        long-running handlers (multi-minute LLM calls, image generation
        pipelines) keep the bubble alive without flooding the gateway.
        Tests override ``interval`` to a small value to observe
        heartbeats without 30 s real-time sleeps.
        """
        # Initial fire so the bubble appears immediately.  04-LOW-03
        # fix: the initial fire now happens INSIDE the coroutine, so
        # any wrapper (e.g. _typing_scope) returns control to the body
        # immediately and does not block on the first round-trip.
        #
        # HERMES-09 (06-LOW-02 + LO-11): use the internal
        # ``_send_typing_once`` helper so degraded sends (non-200 or
        # transport error) surface as WARNING here even though
        # :meth:`send_typing` itself stays quiet (DEBUG).
        #
        # HERMES-09 WARNING-01 fix: use try/except/else so the exception
        # path emits exactly ONE WARNING (with traceback) and the
        # degraded-status path emits exactly ONE WARNING (without
        # traceback).  The previous flow logged twice on the exception
        # branch because the post-try `if not initial_ok` block re-fired.
        #
        # v4.4.0 (P7): _keep_typing is the only in-turn hook the adapter
        # has (the base class spawns it per inbound message and stops it
        # when the turn finishes), so it doubles as the progress-bubble
        # anchor: a sibling timer task waits ``status_bubble_after_s`` on
        # the SAME stop_event and posts the ONE "working…" bubble only if
        # the turn outlives the threshold. Fast turns ⇒ timer exits on
        # stop_event ⇒ zero new requests (byte-identical to v4.3.0).
        #
        # v4.7.3 fix: turn boundary (START) — a bubble still pending from
        # a PREVIOUS turn is a leftover (its own turn's send() already ran,
        # so it can never be consumed legitimately). Drop it now so the
        # one-per-turn guard cannot suppress THIS turn's bubble, and so
        # this turn's send() can never edit the stale bubble in place
        # (the live "reply appears BEFORE the user's message" bug).
        turn_token = uuid.uuid4().hex
        await self._drop_leftover_progress_bubble(chat_id, turn_token)
        self._live_typing_turns.setdefault(chat_id, set()).add(turn_token)
        progress_task: Optional[asyncio.Task] = None
        if self.status_edit_in_place and self.status_bubble_after_s > 0:
            progress_task = asyncio.create_task(
                self._progress_bubble_timer(chat_id, stop_event, turn_token, metadata)
            )
        try:
            try:
                initial_ok = await self._send_typing_once(chat_id, duration=30.0, metadata=metadata)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                logger.warning(
                    "send_typing initial fire raised for chat %s; continuing heartbeat",
                    log_id(chat_id),
                    exc_info=True,
                )
            else:
                if not initial_ok:
                    # 06-LOW-02: first-fire failure is operator-actionable --
                    # WARNING level so it surfaces in default logging configs.
                    # The DEBUG record from _send_typing_once carries the
                    # "why"; this WARNING carries the "who".
                    logger.warning(
                        "send_typing initial fire failed for chat %s; continuing heartbeat",
                        log_id(chat_id),
                    )

            while True:
                if stop_event is not None and stop_event.is_set():
                    return
                try:
                    await asyncio.sleep(interval)
                except asyncio.CancelledError:
                    return
                if stop_event is not None and stop_event.is_set():
                    return
                try:
                    await self.send_typing(chat_id, metadata=metadata, duration=30.0)
                except asyncio.CancelledError:
                    return
                except Exception:  # noqa: BLE001
                    logger.debug(
                        "send_typing heartbeat raised; continuing",
                        exc_info=True,
                    )
        finally:
            # v4.4.0 (P7): the timer normally exits on its own (stop_event
            # fired, or bubble already sent). The cancel covers the path
            # where _keep_typing is cancelled WITHOUT stop_event being set
            # so the timer can never outlive its turn.
            if progress_task is not None and not progress_task.done():
                progress_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await progress_task
            # v4.7.3 fix: turn boundary (END). AFTER the cancel/await above
            # (so no in-flight store can race this). The turn's send()
            # already ran before this finally, so a still-pending bubble is
            # a race leak — the timer fired in the send→teardown window and
            # nothing consumed it. Left behind, the NEXT turn within the
            # TTL would edit it in place and the reply would surface above
            # the user's triggering message.
            live = self._live_typing_turns.get(chat_id)
            if live is not None:
                live.discard(turn_token)
                if not live:
                    self._live_typing_turns.pop(chat_id, None)
            await self._drop_leftover_progress_bubble(chat_id, turn_token)

    @contextlib.asynccontextmanager
    async def _typing_scope(self, chat_id: str, interval: float = 30.0):
        """In-plugin convenience wrapper around :meth:`_keep_typing`.

        Usage::

            async with adapter._typing_scope(chat_id):
                result = await long_running_tool()

        Spawns a background task running :meth:`_keep_typing` with an
        internal ``stop_event``.  On context-manager exit, sets the
        stop event, cancels the task, and awaits cancellation.  Errors
        from the typing path never abort the wrapped body.

        Renamed from ``_keep_typing`` in HERMES-08 (BL-01 fix) so the
        public :meth:`_keep_typing` can honor the upstream coroutine
        contract.  Existing tool-handler call sites that used
        ``async with adapter._keep_typing(...)`` should switch to
        ``async with adapter._typing_scope(...)``.
        """
        stop = asyncio.Event()
        task = asyncio.create_task(
            self._keep_typing(chat_id, interval=interval, stop_event=stop)
        )
        try:
            yield
        finally:
            stop.set()
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:  # noqa: BLE001 -- never leak teardown errors
                logger.debug(
                    "_typing_scope teardown raised; continuing",
                    exc_info=True,
                )


# --- Cron support (HERMES-04) ----------------------------------------------


def _is_unscoped(exc: BaseException) -> bool:
    """The host's "no secret scope bound" error (default profile under multiplexing), matched by name so
    a host that renamed the module does not turn it into a crash."""
    return type(exc).__name__ == "UnscopedSecretError"


def _host_secret(name: str) -> Optional[str]:
    """A secret or a per-profile setting (chatlytics-hermes#63) by name, the host's answer when it gives one.

    ``gateway.platforms._shared.get_scoped_secret`` returns a value OR None; None is deliberate for a
    secondary profile's missing key (it must never read another profile's env, which under
    multiplexing is the default profile's), so that answer is FINAL: falling through to ``os.getenv``
    would hand the default profile's bot token and webhook secret to a secondary profile. The host
    already falls back to the environment for the unscoped default profile. Only an ImportError (host
    too old) or ``UnscopedSecretError`` moves on to ``agent.secret_scope.get_secret`` and then
    ``os.getenv``. Any other error propagates rather than quietly dropping a configured secret."""
    for module, attr in (("gateway.platforms._shared", "get_scoped_secret"), ("agent.secret_scope", "get_secret")):
        try:
            lookup = getattr(importlib.import_module(module), attr)
        except (ImportError, AttributeError):
            continue
        try:
            return lookup(name)
        except Exception as exc:  # noqa: BLE001 - only the unscoped error is expected here
            if not _is_unscoped(exc):
                raise
    return os.getenv(name)


def _env_enablement() -> Optional[Dict[str, Any]]:
    """Seed ``PlatformConfig.extra`` from env vars during gateway config load.

    Returns ``{"home_channel": {...}}`` when ``CHATLYTICS_HOME_CHANNEL``
    is set, so the gateway's ``get_connected_platforms()`` surfaces a
    Chatlytics entry without instantiating the adapter.  Returns
    ``None`` when no home channel is configured (the platform stays
    invisible to ``hermes gateway status`` until a config arrives).

    Mirrors the IRC pattern at
    ``/tmp/hermes-ref-v0.14.0/plugins/platforms/irc/adapter.py:651``.
    """
    home = (_host_secret("CHATLYTICS_HOME_CHANNEL") or "").strip()
    if not home:
        return None
    return {
        "home_channel": {
            "chat_id": home,
            "name": _host_secret("CHATLYTICS_HOME_CHANNEL_NAME") or home,
        }
    }


_SEND_TARGET_JID_RE = re.compile(r"[^\s@,]+@(?:c\.us|g\.us|lid|newsletter|s\.whatsapp\.net)", re.IGNORECASE)


def _parse_send_target(target_ref: str) -> Optional[Tuple[str, Optional[str]]]:
    """The host's ``target_ref_syntax_fn``: a WhatsApp id is a complete target as written.

    None (a name, a bare number) leaves the target to the host's own rules, unchanged. Do not
    register this as ``parse_target_ref_fn``: that one makes the host refuse every other target
    in a cron job, which it passes to the plugin today.
    """
    ref = target_ref.strip()
    return (ref, None) if _SEND_TARGET_JID_RE.fullmatch(ref) else None


def _target_syntax_hook() -> Dict[str, Any]:
    """``target_ref_syntax_fn`` for a host that has the field; an older one refuses unknown fields."""
    try:
        from gateway.platform_registry import PlatformEntry
    except Exception:  # noqa: BLE001 - no host, or one that can't load: register without the hook
        return {}
    fields = getattr(PlatformEntry, "__dataclass_fields__", {})
    return {"target_ref_syntax_fn": _parse_send_target} if "target_ref_syntax_fn" in fields else {}


def _file_sending_hook() -> Dict[str, Any]:
    """``standalone_send``: this platform takes files, also from a job that runs apart from the gateway.

    Without it hermes-agent refuses a file that comes without a text, and never asks the plugin. An older one refuses
    unknown fields, and one without ``media_via_adapter`` could only send past the running gateway.
    """
    try:
        from gateway.platforms.send_targets import StandaloneSendPolicy

        return {"standalone_send": StandaloneSendPolicy(label="Chatlytics", media_via_adapter=True)}
    except Exception:  # noqa: BLE001 - no host, or an older one
        return {}


# As hermes-agent sorts them. It has these lists only in modules that a plugin shouldn't import.
_AUDIO_ENDINGS = frozenset({".ogg", ".opus", ".mp3", ".wav", ".m4a", ".flac"})
_VIDEO_ENDINGS = frozenset({".mp4", ".mov", ".avi", ".mkv", ".webm", ".3gp"})
_IMAGE_ENDINGS = frozenset({".jpg", ".jpeg", ".png", ".webp", ".gif"})


def _file_kind(path: str, is_voice: Optional[bool], force_document: bool) -> str:
    """The kind of message for a job's file, the same as from the running gateway."""
    ending = os.path.splitext(path)[1].lower()
    if force_document:
        return "document"
    if is_voice or ending in _AUDIO_ENDINGS:
        return "voice" if _is_speech(path, is_voice) else "document"
    return "video" if ending in _VIDEO_ENDINGS else "image_file" if ending in _IMAGE_ENDINGS else "document"


def _delivery_mark(status_code: Optional[int], error: Optional[str], raw: Any, retryable: bool = False) -> Dict[str, Any]:
    """What hermes-agent asks a sender to say about a failure, so that it neither loses a message nor sends it twice.

    ``retryable`` only when nothing left: a scheduled job then goes out once the gateway is connected.
    """
    if isinstance(raw, dict) and raw.get("delivery_uncertain"):
        return {"delivery": "uncertain"}
    if status_code == 207:
        return {"delivery": "partial"}
    if retryable or _burst_cap_wait(status_code or 403, error) is not None:
        return {"retryable": True}
    return {}


async def _send_job_files(
    extra: Dict[str, Any], base_url: str, auth_token: str, target: str, files: List[Any], force_document: bool
) -> Tuple[Dict[str, Any], List[str]]:
    """Send a job's files from a process without a gateway: the result, and a line for each file that didn't arrive.

    They go the gateway's way, through an adapter that never connects, so the size limits, the upload of large files
    and ``CHATLYTICS_UPLOAD_ALLOWED_ROOTS`` are the same. Nothing waits in a queue here: the process may end at once.
    """
    arrived: Optional[SendResult] = None
    lines: List[str] = []
    marks: List[Dict[str, Any]] = []
    try:
        adapter = ChatlyticsAdapter(PlatformConfig(enabled=True, extra=extra))
        async with ChatlyticsClient(base_url=base_url, api_key=auth_token) as client:
            adapter._client = client
            for item in files:
                path, is_voice = (item[0], item[1]) if isinstance(item, (tuple, list)) else (item, None)
                path = str(path)
                kind = _file_kind(path, is_voice, force_document)
                sent = await adapter._send_media_payload(target, kind, path)
                if sent.success:
                    arrived = sent
                    continue
                # A refusal has an answer. Without one the request never left, or nobody knows.
                mark = _delivery_mark(None, sent.error, sent.raw_response, sent.retryable and sent.raw_response is None)
                unclear = mark.get("delivery") == "uncertain"
                lines.append(f"{os.path.basename(path)} {'may not have arrived' if unclear else 'was not sent'}: {sent.error}")
                marks.append(mark)
    except Exception as exc:  # noqa: BLE001 -- the text may have arrived, and the job has to know that
        logger.warning("could not send a job's files: %s", type(exc).__name__, exc_info=True)
        lines.append(f"attachments were not sent: {type(exc).__name__}: {exc}")
        marks.append({})
    if arrived is not None:
        result: Dict[str, Any] = {"success": True, "media_delivered": True}
        if arrived.message_id:
            result["message_id"] = arrived.message_id
        return result, lines
    # DO NOT say "retryable" unless it is true for all of them.
    unclear = {"delivery": "uncertain"}
    mark = unclear if unclear in marks else {"retryable": True} if all(m.get("retryable") for m in marks) else {}
    return {"success": False, "error": "; ".join(lines), **mark}, lines


async def _standalone_send(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """Out-of-process cron delivery for ``deliver=chatlytics`` jobs.

    Called by Hermes when ``hermes cron`` runs in a separate process
    from ``hermes gateway`` -- without this hook, scheduled deliveries
    fail with "No live adapter for platform chatlytics".

    Opens a fresh ``httpx.AsyncClient`` (no shared state with any live
    adapter), POSTs to ``/api/v1/send``, closes the client.

    Two call styles (issue #67):

    - ``(pconfig, chat_id, text, *, thread_id, media_files, force_document)``: every
      hermes-agent since 0.14. ``chat_id`` is where the message goes.
    - ``(text, **kwargs)``: the plugin's own earlier contract. ``chat_id`` may be a keyword.

    ``CHATLYTICS_HOME_CHANNEL`` is used only when the call names no chat. Credentials and the
    base URL resolve as the adapter's do: environment first, then the platform's ``extra`` block.

    Returns a dict in the shape Hermes's cron pipeline expects:

    - ``{"success": True, "messageId": "...", ...}`` on 200
    - ``{"success": False, "error": "...", "raw_response": ...}`` otherwise
    - ``{"error": "..."}`` when env config is missing (no ``success`` key)

    The text goes first, then each of ``media_files``. A file that isn't sent is named in ``warnings``. When nothing
    was sent at all, the result is an error, so a lost file is never reported as delivered. A summoned turn's ``thread_id`` is refused (see below); other ``**kwargs`` mean nothing here.
    """
    if len(args) >= 3:
        pconfig, chat_id, text = args[:3]
    elif len(args) == 1:
        pconfig, chat_id, text = kwargs.get("pconfig"), kwargs.get("chat_id"), args[0]
    elif not args:
        pconfig, chat_id = kwargs.get("pconfig"), kwargs.get("chat_id")
        text = kwargs.get("text", kwargs.get("message"))
    else:
        return {"error": "Chatlytics standalone send: expected (pconfig, chat_id, text) or (text)"}
    text = "" if text is None else str(text)
    target = str(chat_id or "").strip()
    extra = getattr(pconfig, "extra", None)
    if not isinstance(extra, dict):
        extra = {}
    # chatlytics#956: a summon's route and number live in the running gateway. Sent from here, its
    # reply would leave from the bot's own number, past the summon's limits. DO NOT send it.
    if read_scope.is_scope_key(kwargs.get("thread_id")) or read_scope.current_turn_key():
        return {
            "error": (
                "Chatlytics standalone send: this target belongs to a summoned turn, which only the "
                "running gateway can answer. Nothing was sent."
            ),
        }
    media_files = list(kwargs.get("media_files") or [])

    # v4.1.0: base_url defaults to the public DNS name (token-only onboarding).
    base_url = (
        str(_host_secret("CHATLYTICS_BASE_URL") or extra.get("base_url") or "").strip()
        or "https://node.chatlytics.ai"
    )
    # v4.1.3 (MD-01 close): prefer the per-bot CHATLYTICS_BOT_TOKEN (sk_bot_*)
    # over the legacy operator CHATLYTICS_API_KEY — mirrors ChatlyticsAdapter's
    # _auth_token precedence (HERMES-V2 / Phase 336). Without this, token-only
    # cron deployments silently no-sent: the gateway's /api/v1/send rejects an
    # absent/empty Bearer, and the env-config guard below tripped on a missing
    # api_key even when a valid bot token was present.
    auth_token = (
        str(_host_secret("CHATLYTICS_BOT_TOKEN") or extra.get("bot_token") or "").strip()
        or str(_host_secret("CHATLYTICS_API_KEY") or extra.get("api_key") or "").strip()
    )
    if not target:
        # As the adapter does. Only a plain id is a target.
        own_home = extra.get("home_channel")
        target = str(_host_secret("CHATLYTICS_HOME_CHANNEL") or (own_home if isinstance(own_home, str) else "")).strip()

    if not (auth_token and target):
        return {
            "error": (
                "Chatlytics standalone send: a credential "
                "(CHATLYTICS_BOT_TOKEN preferred, or legacy CHATLYTICS_API_KEY) "
                "and a target chat (or CHATLYTICS_HOME_CHANNEL) must both be set"
            ),
        }

    async def send_files() -> Tuple[Dict[str, Any], List[str]]:
        return await _send_job_files(
            extra, base_url.rstrip("/"), auth_token, target, media_files, bool(kwargs.get("force_document")))

    if media_files and not text.strip():
        result, lines = await send_files()
        if result["success"] and lines:
            result["warnings"] = lines
        return result

    body: Dict[str, Any] = {"chatId": target, "text": _rtl_align(text)}
    # P-19: /api/v1/send refuses an operator key that names no session. A bot token is pinned to one.
    session = None if auth_token.startswith("sk_bot_") else _host_secret("CHATLYTICS_SESSION") or extra.get("session")
    if session:
        body["session"] = session
    account_id = _host_secret("CHATLYTICS_ACCOUNT_ID") or extra.get("account_id")
    if account_id:
        body["accountId"] = account_id

    headers = {
        "Authorization": f"Bearer {auth_token}",
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
    }
    try:
        async with httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            headers=headers,
        ) as client:
            response = await post_send(client, body)
    except httpx.RequestError as exc:
        failed = _transport_failure(exc)
        return {"success": False, "error": failed.error,
                **_delivery_mark(None, failed.error, failed.raw_response, failed.retryable)}

    try:
        payload = response.json()
    except Exception:  # noqa: BLE001
        # HERMES-09 (closes 02-LOW-01): cron deliveries blind-spot --
        # operators tracing a failed scheduled send can now see why
        # raw_text was used.
        logger.debug(
            "_standalone_send response was not JSON; using raw_text fallback"
        )
        payload = {"raw_text": response.text}

    # MD-01 fix (HERMES-08): use the canonical success-shape helper so
    # _standalone_send, _make_send_result, and tools._post/_get agree on
    # the predicate.  Eliminates the v2.0 divergence where a gateway
    # response of ``200 {"success": false}`` would be coerced to truthy
    # at one site and falsy at another.
    success, error_msg = _coerce_success_payload(response.status_code, payload)
    if success:
        # Spread payload AFTER success=True so a payload-side ``success``
        # value (some endpoints echo) does not override our derived flag.
        result: Dict[str, Any] = {"success": True}
        if isinstance(payload, dict):
            result.update(payload)
            result["success"] = True
        # The host reads ``message_id``; the gateway may answer ``messageId``.
        message_id = ChatlyticsAdapter._extract_message_id(payload)
        if message_id:
            result["message_id"] = message_id
        if media_files:
            files_result, lines = await send_files()
            if files_result["success"]:
                result["media_delivered"] = True  # else hermes-agent says that this platform can't take files
            if lines:
                warnings = result.get("warnings")
                result["warnings"] = (list(warnings) if isinstance(warnings, list) else []) + lines
        return result

    return {
        "success": False,
        "error": error_msg,
        "raw_response": payload,
        **_delivery_mark(response.status_code, response.text, payload),
    }


# --- Live-adapter registry (v4.5.2) -----------------------------------------
#
# hermes-agent's REAL ``hermes_cli.plugins.PluginContext`` (verified against
# 0.16.0) exposes NEITHER ``get_platform`` NOR a ``platforms`` mapping — those
# accessors only ever existed on older/runtime contexts and test harnesses.
# In production every ``_make_tool_handler._lookup_adapter()`` ctx probe
# therefore returned ``None`` and EVERY chatlytics_* tool failed with
# "adapter is not connected" even while the inbound loop was alive and
# healthy (observed on the BotDaddy pull-only gateway — see
# profiles/botdaddy/logs/errors.log).
#
# Fix: the adapter registers ITSELF here on every successful ``connect()``
# (including the degraded no-credential load) and unregisters in
# ``disconnect()``. ``_lookup_adapter`` falls back to this registry after the
# ctx probes, so tools work whenever the adapter is connected — webhook OR
# pull mode — regardless of which accessor surface the host gateway provides.
# Keyed by platform name for forward-compat; identity-guarded unregistration
# prevents an overlapping reconnect from clobbering the live entry.
_LIVE_ADAPTERS: Dict[str, "ChatlyticsAdapter"] = {}

# chatlytics#956: DO NOT resolve a tool's adapter from the slot alone. With ``multiplex_profiles`` each
# profile has its own adapter and the last to connect holds the slot, so every profile's tools ran on
# that one bot's bearer. A summon's send named the right session, the hub re-pinned it to the bearer's
# bot, and only a missing pairing stopped it leaving from the wrong number. So a tool takes the adapter
# of its own turn: a summon by its scope key, any other turn by its profile.
_LIVE_BY_PROFILE: Dict[str, "ChatlyticsAdapter"] = {}
_SUMMON_ADAPTERS: "OrderedDict[str, ChatlyticsAdapter]" = OrderedDict()


def _register_live_adapter(adapter: "ChatlyticsAdapter") -> None:
    """Record ``adapter`` as the process-wide live chatlytics adapter, and as its profile's."""
    _LIVE_ADAPTERS["chatlytics"] = adapter
    for profile in [p for p, live in _LIVE_BY_PROFILE.items() if live is adapter]:
        _LIVE_BY_PROFILE.pop(profile, None)
    _LIVE_BY_PROFILE[read_scope.profile_key(getattr(adapter, "_owner_profile", None))] = adapter


def _unregister_live_adapter(adapter: "ChatlyticsAdapter") -> None:
    """Drop ``adapter`` from the registry — only if it is still the live one.

    The summons it owns go with it. The same keys after a reconnect are refused, which costs a tool call;
    a closed client or another bot's bearer would cost more. A newer adapter of the profile keeps its entry.
    """
    if _LIVE_ADAPTERS.get("chatlytics") is adapter:
        _LIVE_ADAPTERS.pop("chatlytics", None)
    for profile in [p for p, live in _LIVE_BY_PROFILE.items() if live is adapter]:
        _LIVE_BY_PROFILE.pop(profile, None)
    for key in [k for k, owner in _SUMMON_ADAPTERS.items() if owner is adapter]:
        _SUMMON_ADAPTERS.pop(key, None)


def _note_summon_adapter(key: str, adapter: "ChatlyticsAdapter") -> None:
    """Record which adapter owns this summon. Process-wide, unlike ``_summon_turns``, which ``/stop`` and
    ``/retry`` read as this adapter's own.

    DO NOT shorten below the scopes': a summon with a scope and no entry here is refused its tools.
    """
    _SUMMON_ADAPTERS[key] = adapter
    while len(_SUMMON_ADAPTERS) > read_scope._SCOPES_MAX:
        _SUMMON_ADAPTERS.popitem(last=False)


def _live_adapter_of_turn(tool: str) -> Optional["ChatlyticsAdapter"]:
    """The adapter of the running turn's profile, or None (the tool's not-connected error).

    chatlytics#956: DO NOT use the slot while several adapters are live. It holds whichever connected
    last, so a turn with no adapter of its own would run on another bot's bearer and the hub would move
    its send to that bot's number. DO NOT use the default profile's for a turn whose profile isn't known
    either: that is another bot, and other upload folders (#85). The slot stays for the one-adapter
    gateway, whose adapter may serve a turn of a profile it isn't keyed under.
    """
    profile = read_scope.tool_turn_profile()
    if profile is not None and profile in _LIVE_BY_PROFILE:
        return _LIVE_BY_PROFILE[profile]
    if len(_LIVE_BY_PROFILE) <= 1:
        return _LIVE_ADAPTERS.get("chatlytics")
    if profile is None:
        # A thread that lost the context, or a host that doesn't say whose secrets are bound. It has to
        # show. DO NOT add the tool's arguments.
        logger.warning(
            "chatlytics#956: tool %s has no profile on its turn with %d adapters live, refused (not connected)",
            tool, len(_LIVE_BY_PROFILE),
        )
    return None


def _make_tool_handler(ctx: Any, name: str, handler: Any) -> Any:
    """Build a register-time wrapper that resolves the live adapter at call time.

    ``ctx.register_tool`` runs at plugin-load time -- before the gateway
    calls ``adapter_factory(config)``.  Tool handlers therefore cannot
    capture an adapter instance at registration: they must look one up
    via ``ctx.get_platform("chatlytics")`` (or its equivalent on the
    runtime ``PluginContext``) on each invocation.

    The wrapper:

    - Resolves the adapter through any of the well-known accessor names
      gateways have exposed historically (``get_platform``,
      ``platform`` mapping, ``platforms`` dict).
    - Returns a structured ``{"success": False, "error": ...}`` payload
      when no live adapter / client is available, instead of raising --
      tool callers expect every code path to honor the contract.
    - Forwards the live ``ChatlyticsClient`` (plus, for media handlers,
      the adapter instance) into the bare async handler.
    """
    # Imported lazily so registration order matches HERMES-01: importing
    # ``tools`` triggers schema construction; we keep that out of import
    # path until ``register()`` is actually called.
    from .tools import (
        _NO_TOKEN_EXEMPT_TOOLS,
        _adapter_lacks_credential,
        _no_token_failure,
        handler_takes_adapter,
    )

    needs_adapter = handler_takes_adapter(handler)
    # v4.1.5 (telegram-style onboarding): data tools get the no-token guard;
    # status/health tools (chatlytics_health / chatlytics_login) are exempt so
    # they still report the degraded state rather than the get-a-token prompt.
    no_token_guarded = name not in _NO_TOKEN_EXEMPT_TOOLS

    # v4.5.3 — host-injected kwarg filtering (computed ONCE at bind time).
    #
    # Hermes' tools.registry.dispatch (registry.py:403) calls
    # ``entry.handler(args, **kwargs)`` where kwargs carries HOST-injected
    # bookkeeping keys (observed: ``task_id``; future hermes versions may add
    # more). Bare tool handlers like ``chatlytics_health(client)`` do not
    # accept them, so forwarding kwargs raw raised
    # ``TypeError: chatlytics_health() got an unexpected keyword argument
    # 'task_id'`` on EVERY tool call. (Masked before v4.5.2: the
    # adapter-not-connected failure returned first; the _LIVE_ADAPTERS fix
    # unmasked it on all 5 gateways — botdaddy errors.log 2026-06-11 19:25+.)
    #
    # Filter rule: pass only kwargs the wrapped handler's signature accepts,
    # UNLESS the handler declares **kwargs (then pass everything — it opted
    # in). Robust to ANY future host-injected key, not just task_id.
    # ``client`` / ``adapter`` are excluded from the accepted set: _bound
    # supplies those itself, so a colliding inbound key must be dropped, not
    # forwarded twice. Signature introspection failure fails OPEN to the
    # pre-v4.5.3 pass-everything behavior (never break a callable handler).
    try:
        _params = inspect.signature(handler).parameters.values()
        _accepts_var_kw = any(
            p.kind is inspect.Parameter.VAR_KEYWORD for p in _params
        )
        _accepted_kwargs = frozenset(
            p.name
            for p in _params
            if p.kind
            in (
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                inspect.Parameter.KEYWORD_ONLY,
            )
            and p.name not in ("client", "adapter")
        )
    except (TypeError, ValueError):  # pragma: no cover — exotic callables
        _accepts_var_kw = True
        _accepted_kwargs = frozenset()

    def _lookup_adapter() -> Optional["ChatlyticsAdapter"]:
        # ``ctx.get_platform("chatlytics")`` is the v0.14 public accessor;
        # some test harnesses (and older PluginContexts) expose the
        # adapter via ``ctx.platforms[name].adapter`` instead.  Try both.
        entry = None
        get_platform = getattr(ctx, "get_platform", None)
        if callable(get_platform):
            try:
                entry = get_platform("chatlytics")
            except Exception as exc:  # noqa: BLE001
                # HERMES-09 (closes 05-LOW-01): the fallback chain is
                # by design (older PluginContexts expose ``platforms``
                # dict instead), but operators deep-debugging a missing
                # adapter should see why we did not use get_platform.
                logger.debug(
                    "_make_tool_handler ctx.get_platform raised: %s; "
                    "falling back to ctx.platforms",
                    exc,
                )
                entry = None
        if entry is None:
            platforms_attr = getattr(ctx, "platforms", None)
            if isinstance(platforms_attr, dict):
                entry = platforms_attr.get("chatlytics")
        if entry is None:
            # v4.5.2: real hermes PluginContexts (>=0.16) have neither
            # accessor — fall back to the registry connect() populates.
            return _live_adapter_of_turn(name)
        # Both attribute and dict accessors used by various harnesses.
        adapter_inst = getattr(entry, "adapter", None)
        if adapter_inst is None and isinstance(entry, dict):
            adapter_inst = entry.get("adapter")
        if adapter_inst is None:
            adapter_inst = _live_adapter_of_turn(name)
        return adapter_inst

    async def _bound(args: Optional[Dict[str, Any]] = None, **kwargs: Any) -> str:
        # chatlytics#956: before the filter below drops it, the host's task id finds a summon whose
        # context variable didn't reach this thread.
        _turn_key = read_scope.turn_key_for_tool(kwargs.get("task_id"))
        # HERMES-compat fix #2 (carried forward from the production host's running tree):
        # Hermes' tools.registry.dispatch calls ``entry.handler(args, **kwargs)``
        # where ``args`` is the JSON args dict from the tool call. Merge it
        # into kwargs so bare async handlers see the named params they
        # expect. Fixes TypeError: _bound_chatlytics_*() takes 0
        # positional arguments but 1 was given.
        if args:
            for _k, _v in args.items():
                kwargs.setdefault(_k, _v)
        # v4.5.3 — drop host-injected kwargs the handler cannot accept (see
        # bind-time filter above). Applied AFTER the args merge so legit JSON
        # tool params and host bookkeeping keys get the same treatment.
        if not _accepts_var_kw:
            _dropped = [k for k in kwargs if k not in _accepted_kwargs]
            if _dropped:
                logger.debug(
                    "tool %s: dropping kwargs not in handler signature: %s",
                    name,
                    _dropped,
                )
                for _k in _dropped:
                    kwargs.pop(_k)
        # chatlytics#956: DO NOT let a summon fall back to the profile or the slot. Any other adapter's
        # bearer moves its send to that bot's number, whichever session it names, so with no owner it stops.
        if _turn_key:
            adapter_inst = _SUMMON_ADAPTERS.get(_turn_key)
            if adapter_inst is None:
                _lost = read_scope.SummonScopeLost(_turn_key)
                read_scope.log_send_refused(_lost, kwargs.get("chatId"), _turn_key)
                return json.dumps({"success": False, "error": _lost.error}, ensure_ascii=False)
        else:
            adapter_inst = _lookup_adapter()
        # v4.1.5 (telegram-style onboarding): if the adapter loaded WITHOUT a
        # bot token (degraded no-credential state), every DATA tool returns the
        # relayable get-a-token prompt instead of a generic "not connected"
        # error. Status tools (health/login) are exempt and fall through to the
        # normal not-connected handling so they still report the degraded state.
        if no_token_guarded and _adapter_lacks_credential(adapter_inst):
            result: Any = _no_token_failure()
            return json.dumps(result, ensure_ascii=False, default=str)
        client = getattr(adapter_inst, "client", None) if adapter_inst else None
        # chatlytics#956: a summon's tools use the bearer the summon arrived on.
        _for_turn = getattr(adapter_inst, "tool_client_for_turn", None) if _turn_key else None
        if client is not None and callable(_for_turn):
            client = _for_turn(_turn_key)
        if client is None:
            result = {
                "success": False,
                "error": (
                    f"Chatlytics tool '{name}' invoked but the adapter is "
                    "not connected; ensure 'hermes gateway start' has run."
                ),
            }
        else:
            # chatlytics#956: so a send by this tool names the right account. See tools._post.
            _key_token = read_scope.TOOL_TURN_KEY.set(_turn_key)
            _resolver = getattr(adapter_inst, "tool_send_route", None)
            _resolver_token = read_scope.OUTBOUND_RESOLVER.set(_resolver if callable(_resolver) else None)
            try:
                if needs_adapter:
                    result = await handler(client, adapter=adapter_inst, **kwargs)
                else:
                    result = await handler(client, **kwargs)
            finally:
                read_scope.OUTBOUND_RESOLVER.reset(_resolver_token)
                read_scope.TOOL_TURN_KEY.reset(_key_token)

        # DeepSeek (and other strict OpenAI-compatible providers) reject a
        # role:tool message whose ``content`` is a raw object, erroring
        # ``messages[N]: content should be a string or a list``. OpenAI
        # tolerates a dict; DeepSeek does not. Hermes' tool_executor passes
        # our return value straight into the tool-result message content
        # (and its own _detect_tool_failure does safe_json_loads() on it,
        # i.e. it already EXPECTS a JSON string), so serialize the canonical
        # dict here. Strings pass through untouched; dict/list/other get
        # json.dumps'd so content is always a valid type.
        if isinstance(result, str):
            return result
        try:
            return json.dumps(result, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            # Never hand back a non-string and re-trigger the 400.
            return str(result)

    _bound.__name__ = f"_bound_{name}"
    _bound.__qualname__ = f"_bound_{name}"
    return _bound


# Has to survive the reload it guards, or two threads could hold different locks.
_REIMPORT_LOCK = globals().get("_REIMPORT_LOCK") or threading.Lock()


def _retry_host_imports() -> None:
    """Re-run whichever guard tripped, inbound first. Caller holds the lock.

    ``importlib.reload`` executes in the same module dict, so what the host
    already holds (tool handlers, ``standalone_sender_fn``, the factory itself)
    sees the new bindings. Nothing here can lose a live adapter: this module only
    reloads while degraded, when none can have been built.
    """
    global _HERMES_AVAILABLE, _HERMES_IMPORT_ERROR
    try:
        if not _inbound_module._HERMES_AVAILABLE:
            importlib.reload(_inbound_module)
        if not _inbound_module._HERMES_AVAILABLE:
            # An adapter built now would refuse every inbound message.
            _HERMES_AVAILABLE = False
            _HERMES_IMPORT_ERROR = _inbound_module._HERMES_IMPORT_ERROR
        elif not _HERMES_AVAILABLE:
            importlib.reload(sys.modules[__name__])
    except Exception as exc:  # noqa: BLE001
        # A reload that stopped halfway can leave the flag True above the old
        # class, so force the degraded state and let __init__ report the cause.
        _HERMES_AVAILABLE = False
        _HERMES_IMPORT_ERROR = exc
    _log_host_import()


def _create_adapter(cfg: Any) -> "ChatlyticsAdapter":
    """The ``adapter_factory``: heal a tripped import guard, then build the adapter.

    Always takes the lock, because a reload flips ``_HERMES_AVAILABLE`` True
    before it redefines ``ChatlyticsAdapter``.
    """
    with _REIMPORT_LOCK:
        _retry_host_imports()
        adapter_cls = ChatlyticsAdapter
    return adapter_cls(cfg)


def _interactive_setup() -> None:
    from .setup import setup

    setup()


def _register_impl(ctx: Any) -> None:
    """Actual registration body — see :func:`register` (the public entry
    point, which wraps this in the v4.2.0 P3 loud-failure guard).

    HERMES-01 registers the minimum platform surface required to load
    the plugin.  Subsequent phases extend the ``register_platform`` call
    with additional hooks:

    - HERMES-03 adds ``env_enablement_fn`` and the webhook config bridge
    - HERMES-04 adds ``cron_deliver_env_var`` + ``standalone_sender_fn``
    - HERMES-05 calls ``ctx.register_tool`` for each Chatlytics action
    """
    ctx.register_platform(
        name="chatlytics",
        label="Chatlytics WhatsApp",
        adapter_factory=_create_adapter,
        # HERMES-04 forward-fix for 02-REVIEW MED-01: real PluginContext
        # requires check_fn. Adapter deps (httpx, aiohttp, PyYAML) are
        # all declared in pyproject; by the time register() runs, the
        # import path has succeeded so returning True is honest.
        check_fn=lambda: True,
        # v4.1.0: base_url is optional (defaults to https://node.chatlytics.ai),
        # so it is no longer in required_env. An auth token IS still required,
        # but it can be CHATLYTICS_BOT_TOKEN (preferred) OR CHATLYTICS_API_KEY
        # (legacy) -- a "one-of" that required_env can't express -- so the
        # token check is enforced at connect() time (see _auth_token guard).
        required_env=[],
        install_hint=(
            "hermes plugins install omernesh/chatlytics-hermes, then "
            "hermes plugins enable chatlytics"
        ),
        emoji="\U0001f4ac",  # speech bubble -- escape form keeps source ASCII-safe
        platform_hint=(
            "You are chatting via Chatlytics, a WhatsApp gateway. Messages "
            "support WhatsApp-flavored markdown (bold *text*, italic _text_, "
            "strikethrough ~text~, monospace ```text```). Keep responses "
            "conversational and concise; long messages are split by the gateway."
        ),
        # HERMES-04: env-driven enablement so `hermes gateway status`
        # surfaces a Chatlytics entry when CHATLYTICS_HOME_CHANNEL is
        # set, without instantiating the adapter.
        env_enablement_fn=_env_enablement,
        # HERMES-04: cron home-channel routing. ``deliver=chatlytics``
        # cron jobs use this env var to find the target chat.
        cron_deliver_env_var="CHATLYTICS_HOME_CHANNEL",
        # hermes-agent's own "answer everyone", for this platform only. Off unless the setup or somebody sets it (#137).
        allow_all_env=doctor.ANSWER_EVERYONE,
        # HERMES-04: out-of-process cron delivery hook so ``hermes
        # cron`` running in a separate process from ``hermes gateway``
        # can fire deliveries without an active adapter.
        standalone_sender_fn=_standalone_send,
        setup_fn=_interactive_setup,  # Chatlytics in `hermes gateway setup`
        # Issue #67: `hermes send -t chatlytics:<WhatsApp id>` was refused without it.
        **_target_syntax_hook(),
        **_file_sending_hook(),
    )

    # `hermes chatlytics doctor` (issue #108): the only start that works from a directory install.
    register_cli = getattr(ctx, "register_cli_command", None)
    if callable(register_cli):
        register_cli("chatlytics", "Set up and check the Chatlytics WhatsApp plugin", doctor.setup_cli, doctor.run_cli)

    # --- HERMES-05: tool surface -------------------------------------
    # Iterate the locked-24 TOOLS registry (v4.7.0 added
    # chatlytics_resolve_entity for issue #35, v5.1.0 access/gates for #17) and register each as a Hermes
    # tool under the ``chatlytics`` toolset.  ``ctx`` from the v0.14
    # PluginContext exposes ``register_tool(name=, toolset=, schema=,
    # handler=, ...)`` (see ``plugins/spotify/__init__.py`` for the
    # canonical signature).  We feature-detect via ``hasattr`` so the
    # HERMES-01 MockCtx (platform-only) still works for the existing
    # ``test_register_*`` suite.
    register_tool = getattr(ctx, "register_tool", None)
    if callable(register_tool):
        from .tools import TOOLS

        for tool_name, tool_schema, tool_handler in TOOLS:
            register_tool(
                name=tool_name,
                toolset="chatlytics",
                schema=tool_schema,
                handler=_make_tool_handler(ctx, tool_name, tool_handler),
                # Every TOOLS handler (and the _bound closure wrapping it) is
                # `async def`. Without is_async=True the Hermes tools.registry
                # treats the handler as sync, never awaits it, and
                # tool_executor.py does len(coroutine) -> "TypeError: object
                # of type coroutine has no len()" on the first tool call.
                is_async=True,
            )

    # chatlytics#952: owner memory stays out of a turn summoned from the owner's number.
    memory_strip.register_strip(ctx)
    # chatlytics#956: and its reads stay inside the chat it was summoned in.
    read_scope.register_scope(ctx)


def register(ctx: Any) -> None:
    """Plugin entry point: discovered by Hermes via the ``hermes_agent.plugins``
    entry point group in ``pyproject.toml`` AND via the directory-plugin shim
    (repo-root ``__init__.py`` → ``hermes_plugins.chatlytics``).

    v4.2.0 (P3 survivability) wraps :func:`_register_impl` with:

    1. **No-downgrade guard** — if the installed hermes-agent is OLDER than
       the plugin floor (>=0.14), log a clear ERROR telling the operator the
       environment was downgraded (the v4.1.1 ``==0.14.0`` pin once dragged
       production 0.15.1 → 0.14.0 via a plain pip install) and how to fix it
       (reinstall + ``--no-deps``). The guard never blocks an
       otherwise-working load — it only makes the downgrade visible.
    2. **Loud failure** — if registration raises for ANY reason, log one
       unmissable :data:`_LOAD_FAIL_PREFIX` ERROR (the "gateway boots with 2
       platforms instead of 3" symptom now has a grep-able cause + fix in
       the log) and re-raise so Hermes' PluginManager sees the real error.
    3. **Boot confirmation** — one INFO line on success, so the line's
       ABSENCE in a gateway boot log is itself diagnostic. The
       "authenticated as <bot>" identity line follows at connect() time
       (:meth:`ChatlyticsAdapter._log_boot_identity`).
    """
    downgrade_msg = check_hermes_agent_version()
    if downgrade_msg:
        # ERROR, not raise: a floor-violating hermes-agent USUALLY still
        # imports this plugin fine (the API the plugin needs may predate the
        # floor bump) — breaking the load would turn a visible degradation
        # into the silent "2 platforms" outage we are trying to kill.
        logger.error("chatlytics plugin environment problem: %s", downgrade_msg)

    try:
        _register_impl(ctx)
    except Exception as exc:
        logger.error(
            "%s register(ctx) raised %s: %s — the gateway will boot WITHOUT "
            "the chatlytics platform (\"2 platforms\" symptom; bot goes "
            "silent). `hermes chatlytics doctor` needs a loaded plugin, so diagnose "
            "with the command for this case in docs/troubleshooting.md.",
            _LOAD_FAIL_PREFIX,
            type(exc).__name__,
            exc,
        )
        raise

    logger.info(
        "chatlytics plugin registered (chatlytics-hermes %s): platform + "
        "tool surface loaded",
        loaded.describe(),
    )
