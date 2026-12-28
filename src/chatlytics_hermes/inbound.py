"""Inbound webhook normalization + aiohttp handler factory for chatlytics-hermes.

HERMES-03 moves the v1.x Flask-in-a-thread inbound transport onto an
aiohttp ``web.Application`` started inside ``ChatlyticsAdapter.connect()``.
This module owns two pieces:

1. ``normalize_payload(body: dict, platform) -> MessageEvent`` --
   translate a Chatlytics webhook JSON body into a Hermes v0.14
   ``MessageEvent`` (including ``SessionSource`` construction and
   ``MessageType`` derivation from the ``mediaType`` field).
2. ``make_webhook_handler(adapter) -> async def`` -- aiohttp request
   handler that reads the body, optionally verifies HMAC against
   ``adapter.webhook_secret``, normalizes via (1), and dispatches via
   ``await adapter.handle_message(event)``.

``make_health_handler()`` returns a trivial GET handler that responds
with ``{"status": "ok"}`` (Chatlytics polls this to confirm the
webhook is reachable).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import logging
import re
import time
from typing import Any, Callable, Dict, List, Mapping, Optional

from aiohttp import web

from . import read_scope
from .group_context import TAKES_CONTEXT_KEY, is_context, mark_takes
from .log_ids import log_id
from .owner import canonical_identity as _canonical_identity
from .memory_strip import chat_refusal, log_chat_refused, summon_refusal
from .rendezvous import add_note, note as rendezvous_note
from .trigger_context import FROM_ME, with_trigger_context
from .owner import (
    apply_owner_access,
    apply_owner_tagging,
    apply_typed_answer,
    report_gateway_refusal,
    tagging_enabled,
)

# Read by adapter.py, which warns about a failed import and retries it when the
# adapter is created. See the guard there.
_HERMES_IMPORT_ERROR: Optional[Exception] = None
try:
    from gateway.platforms.base import MessageEvent, MessageType
    from gateway.session import SessionSource

    _HERMES_AVAILABLE = True
except ImportError as _import_exc:  # hermes-agent missing -- module still imports cleanly
    _HERMES_IMPORT_ERROR = _import_exc
    MessageEvent = None  # type: ignore[assignment]
    MessageType = None  # type: ignore[assignment]
    SessionSource = None  # type: ignore[assignment]
    _HERMES_AVAILABLE = False


logger = logging.getLogger("chatlytics_hermes.inbound")

# v4.5.1 (review-d3 H7): warn-once dedup keys for harness-version-drift
# fallbacks (module-level — the drift is per-process, not per-adapter).
# Bounded by construction: only fixed literal keys are ever added.
_WARNED_ONCE: set = set()


def _warn_once(key: str, msg: str, *args: Any) -> None:
    """WARNING the first time ``key`` is seen; DEBUG thereafter."""
    if key in _WARNED_ONCE:
        logger.debug(msg, *args)
        return
    _WARNED_ONCE.add(key)
    logger.warning(msg, *args)

# Map Chatlytics-side ``mediaType`` strings -> Hermes ``MessageType``
# members.  ``"image"`` is an alias for ``PHOTO`` because the Chatlytics
# gateway speaks WhatsApp-flavored payloads ("image") while Hermes calls
# the canonical message type ``PHOTO``.
_MEDIA_TYPE_MAP: Dict[str, str] = {
    "image": "PHOTO",
    "photo": "PHOTO",
    "audio": "AUDIO",
    "voice": "VOICE",
    "video": "VIDEO",
    "document": "DOCUMENT",
    "sticker": "STICKER",
}


def _derive_message_type(payload: Dict[str, Any]) -> "MessageType":
    """Map the payload's ``mediaType`` to the Hermes ``MessageType`` enum.

    Falls back to ``MessageType.TEXT`` for missing / unknown values --
    the Hermes runtime can still process the event as plain text and
    any text content remains accessible via ``event.text``.
    """
    if MessageType is None:
        raise RuntimeError(
            "hermes-agent>=0.14,<1.0 is required for inbound normalization"
        )
    media_type = (payload.get("mediaType") or "").strip().lower()
    member_name = _MEDIA_TYPE_MAP.get(media_type)
    if member_name and hasattr(MessageType, member_name):
        return getattr(MessageType, member_name)
    return MessageType.TEXT


def derive_chat_type(chat_id: Any, declared: Any, is_group: Any = None) -> str:
    """Chat type for a SessionSource — the chat JID and ``isGroup`` win.

    #5 review: the chatlytics "hermes" webhook transform
    (chatlytics.ai src/webhook-forwarder.ts) sends ``isGroup: true`` and NO
    ``chatType``, so the old ``chatType or "dm"`` default labelled every group
    message a DM — and a DM admin got owner rights in groups. A ``@g.us``
    chat or ``isGroup is True`` is ALWAYS a group, whatever was declared.
    DO NOT reintroduce a bare "dm" default ahead of these checks.
    """
    cid = str(chat_id or "").strip().lower()
    if cid.endswith("@g.us") or is_group is True:
        return "group"
    if cid.endswith("@newsletter"):
        return "channel"
    d = str(declared or "").strip()
    return d if d else "dm"


def envelope_to_body(
    env: Dict[str, Any], *, text: Optional[str] = None
) -> Dict[str, Any]:
    """Translate one InboundEnvelope into a webhook-shaped body.

    v4.5.1 (review-d3 X20): single implementation shared by
    ``_dispatch_envelope`` (message dispatch) and ``_control_event``
    (control-envelope SessionSource derivation) — previously two hand-kept
    copies with a "keep in sync!" comment. The shape feeds
    :func:`normalize_payload`, so the SessionSource (and therefore
    the hermes session key) is identical on both paths by construction.

    ``text`` overrides the envelope's text (control events pass a cosmetic
    "/new" / "/stop" label; message dispatch uses the envelope's own text).
    """
    return {
        "chatId": env["entity_jid"],          # required by normalize_payload
        # Prefer the server's agent-facing copy (`agent_text`) — it carries the
        # data-framing directive + the media fold (`[media] mime=.. url=<bot
        # media proxy>` for file messages). `text` is the raw ROUTING body
        # (may be empty for captionless media); the server intends agent_text
        # as "the copy the agent receives" (v4.2 INJ-08 / CR-01).
        "text": (env.get("agent_text") or env.get("text", "")) if text is None else text,
        "senderId": env.get("sender_jid"),
        # #5 review: no bare "dm" default here — normalize_payload's
        # derive_chat_type decides from the chat JID first (a @g.us chat is a
        # group whatever chat_type says), then this declared value.
        "chatType": (
            "channel"
            if env.get("chat_type") == "newsletter"
            else env.get("chat_type")
        ),
        "session": env.get("session_id"),
    }


def webhook_body(payload: Dict[str, Any]) -> Dict[str, Any]:
    """``payload`` with the camelCase fields added when it is a bot's own envelope (chatlytics-hermes#59).

    A bot with a ``webhook_url`` gets the same snake_case envelope the bot stream carries, without
    ``chatId``. Three other deliveries look like it and must never become a turn, so they are left
    alone and refused for the missing ``chatId``: a webhook rule's copy (``rule_id``), which also covers
    messages the bot was not asked to answer, the bot's own sends (``direction``), which would make it
    answer itself, and any event that is not a message.
    """
    dispatch = payload.get("dispatch")
    if (
        payload.get("chatId")
        or not payload.get("entity_jid")
        or not isinstance(dispatch, dict)
        or dispatch.get("reason") in ("webhook-rule", "bot-send")
        or "rule_id" in payload
        or "direction" in payload
        or payload.get("event", "message") != "message"
        or payload.get("kind") not in (None, "message")
    ):
        return payload
    return {**payload, **envelope_to_body(payload), "messageId": payload.get("message_id")}


# WhatsApp's address forms: a number (a group's or a device's can have a second part), or "status" for the
# status feed, then a known domain. A bare number is accepted too. ``\Z``, not ``$``, which lets a final
# newline through.
_JID = re.compile(
    r"(?:\+?[0-9]{1,32}(?:[-._:][0-9]{1,32}){0,3}"
    r"(?:@(?:c\.us|s\.whatsapp\.net|lid|hosted|hosted\.lid|g\.us|newsletter|broadcast))?"
    r"|status@broadcast)\Z",
    re.IGNORECASE,
)


# "newsletter" and "broadcast" are the server's words, the others the host's.
_CHAT_TYPES = frozenset({"dm", "group", "channel", "thread", "newsletter", "broadcast"})
_HTTP_URL = re.compile(r"https?://[^\s/\x00-\x1f\x7f][^\s\x00-\x1f\x7f]*\Z", re.IGNORECASE)


def bad_unsigned_field(body: Dict[str, Any]) -> Optional[str]:
    """What is wrong with a field of an unsigned webhook, or None (chatlytics-hermes#60, #7).

    The host writes the raw chat and sender ids into the system prompt and the chat type into the
    session key, and it opens a media address that is a path as a file of this machine. Whoever can
    reach the port could use any of them. The answer names the field, never the value.
    """
    for field in ("chatId", "senderId"):
        value = body.get(field)
        if value in (None, ""):  # normalize_payload answers a missing chatId
            continue
        if not isinstance(value, str) or not _JID.match(value):
            return f"'{field}' is not a WhatsApp id"
    value = body.get("chatType")
    if value not in (None, "") and not (isinstance(value, str) and value in _CHAT_TYPES):
        return "'chatType' is not a known chat type"
    value = body.get("mediaUrl")
    if value not in (None, "") and not (isinstance(value, str) and _HTTP_URL.match(value)):
        return "'mediaUrl' is not an http(s) address"
    return None


# chatlytics-hermes#21: the fingerprint of the bot a message arrived on, in ``raw_message``.
TURN_BOT_KEY = "_chatlytics_bot"


def normalize_payload(
    body: Dict[str, Any],
    platform: Any,
    *,
    build_source: Optional[Callable[..., Any]] = None,
) -> "MessageEvent":
    """Translate a Chatlytics webhook JSON body into a ``MessageEvent``.

    Schema (subset of the Chatlytics gateway documented contract)::

        {
          "chatId":     str,           # required -- destination/origin chat
          "text":       str,           # optional -- caption or message body
          "senderId":   str,           # optional -- chat-relative user id
          "messageId":  str,           # optional -- platform message id
          "timestamp":  int|float|str, # optional -- ignored (Hermes stamps locally)
          "replyTo":    str,           # optional -- in-reply-to message id
          "mediaType":  str,           # optional -- "image"/"audio"/"video"/...
          "mediaUrl":   str,           # optional -- direct URL when media is attached
          "chatType":   str,           # optional -- "dm"/"group"/"channel"/"thread"
        }

    Anything else in the body is preserved on ``event.raw_message`` for
    downstream consumers.

    ``build_source`` is the adapter's ``BasePlatformAdapter.build_source``
    (chatlytics-hermes#55); without it the ``SessionSource`` is constructed directly.
    """
    if not _HERMES_AVAILABLE:
        raise RuntimeError(
            "hermes-agent>=0.14,<1.0 is required for inbound normalization"
        )

    body.pop(TURN_BOT_KEY, None)  # only adapter._dispatch_envelope may say which bot it was
    body.pop(TAKES_CONTEXT_KEY, None)
    chat_id = str(body.get("chatId") or "")
    if not chat_id:
        raise ValueError("webhook payload missing required 'chatId'")

    sender_id = body.get("senderId")
    message_id = body.get("messageId")
    reply_to = body.get("replyTo")
    text = body.get("text") or ""

    message_type = _derive_message_type(body)

    media_urls: list[str] = []
    media_types: list[str] = []
    media_url = body.get("mediaUrl")
    if media_url:
        media_urls.append(str(media_url))
        media_types.append((body.get("mediaType") or "").lower() or "unknown")

    chat_type = derive_chat_type(chat_id, body.get("chatType"), body.get("isGroup"))
    if build_source is not None:
        # chatlytics-hermes#55: the adapter's own helper, so a SessionSource field the
        # host adds or renames is filled by the host, not by a hand-kept copy here.
        # chat_name / user_name are deliberately NOT passed: the host puts them verbatim into
        # the system prompt and the "[<user_name>] " prefix, ahead of our owner markers, and a
        # webhook sender controls them. They stay None, as before this helper was used.
        source = build_source(
            chat_id=chat_id,
            chat_type=chat_type,
            user_id=str(sender_id) if sender_id is not None else None,
            message_id=str(message_id) if message_id is not None else None,
        )
    else:  # no adapter at hand (standalone callers, tests)
        source = SessionSource(
            platform=platform,
            chat_id=chat_id,
            user_id=str(sender_id) if sender_id is not None else None,
            chat_type=chat_type,
            message_id=str(message_id) if message_id is not None else None,
        )

    return MessageEvent(
        text=text,
        message_type=message_type,
        source=source,
        raw_message=body,
        message_id=str(message_id) if message_id is not None else None,
        media_urls=media_urls,
        media_types=media_types,
        reply_to_message_id=str(reply_to) if reply_to is not None else None,
    )


#: How far a signed webhook's timestamp may be from this host's clock. The server's retries end within
#: about half a minute and carry the first attempt's timestamp.
SIGNATURE_MAX_AGE_S = 300


def verify_hmac(
    secret: str,
    body: bytes,
    provided_signature: Optional[str],
) -> bool:
    """Whether ``provided_signature`` is the HMAC-SHA256 of ``body``.

    ``hmac.compare_digest`` makes the comparison constant-time, so a
    mismatched signature does not leak per-byte timing information.
    Returns False on any malformed input (missing signature, wrong
    length, non-hex characters).

    chatlytics sends ``sha256=<hex>`` (#7); bare hex is accepted too, as before.
    """
    if not provided_signature:
        return False
    expected = hmac.new(
        secret.encode("utf-8"), body, hashlib.sha256
    ).hexdigest()
    try:
        return hmac.compare_digest(expected, provided_signature.strip().lower().removeprefix("sha256="))
    except (TypeError, ValueError):
        return False


def signature_problem(secret: str, body: bytes, headers: Mapping[str, str]) -> Optional[str]:
    """Why a webhook's signature is refused, or None when it is good (chatlytics-hermes#6).

    ``X-Chatlytics-Signature-V2`` covers ``<X-Chatlytics-Timestamp>.<body>``, so a captured post is
    good for a few minutes only. The server sends the body-only ``X-Chatlytics-Signature`` as well.
    DO NOT accept that one alone: whoever captured a post could drop the V2 headers and replay it.
    """
    stamp = (headers.get("X-Chatlytics-Timestamp") or "").strip()
    signature = headers.get("X-Chatlytics-Signature-V2")
    if not signature or not re.fullmatch(r"[0-9]{1,12}", stamp):
        return "no timestamped signature (X-Chatlytics-Signature-V2 and X-Chatlytics-Timestamp)"
    if not verify_hmac(secret, stamp.encode("ascii") + b"." + body, signature):
        return "HMAC signature mismatch"
    age = time.time() - int(stamp)
    if abs(age) > SIGNATURE_MAX_AGE_S:
        return f"signed {age:.0f} s ago: an old post sent again, or this host's clock is wrong"
    return None


class _FallbackDeduplicator:
    """``MessageDeduplicator`` stand-in for a host that predates ``gateway.platforms.helpers``."""

    def __init__(self, max_size: int = 2000, ttl_seconds: float = 600) -> None:
        self._seen: Dict[str, float] = {}
        self._max = max_size
        self._ttl = ttl_seconds

    def is_duplicate(self, msg_id: str) -> bool:
        if not msg_id:
            return False
        now = time.monotonic()
        at = self._seen.get(msg_id)
        if at is not None:
            if now - at < self._ttl:
                return True
            del self._seen[msg_id]  # expired: re-added at the end, like the host class
        self._seen[msg_id] = now
        if len(self._seen) > self._max:
            cutoff = now - self._ttl
            self._seen = {k: v for k, v in self._seen.items() if v > cutoff}
            while len(self._seen) > self._max:
                self._seen.pop(next(iter(self._seen)))
        return False

    def clear(self) -> None:
        self._seen.clear()


def make_deduplicator() -> Any:
    """The host's ``MessageDeduplicator`` (chatlytics-hermes#51), else a local equivalent.

    The official adapter guide names this class and says a host version that hands
    ``MessageDeduplicator`` attributes over on reconnect does so for this attribute; nothing
    here does that itself, and an older host starts empty. 10 minutes outlasts the
    forwarder's retry schedule.
    """
    try:
        from gateway.platforms.helpers import MessageDeduplicator

        return MessageDeduplicator(ttl_seconds=600)
    except Exception:  # noqa: BLE001 -- older host: same contract, no id hand-over
        return _FallbackDeduplicator()


def delivery_key(
    chat_id: Any,
    message_id: Any,
    trigger_source: Any = None,
    conn_index: int = 0,
    edited: Any = False,
    session: Any = None,
    ts: Any = None,
) -> Optional[str]:
    """Dedup key of one inbound message, or None when it must not be deduped here.

    None for a message with no platform id, and for a summon (``trigger_source`` is
    ``FROM_ME``): a summon has its own persisted ledger (``read_scope.first_delivery``,
    which also survives a restart) and must keep exactly that behaviour. One WhatsApp
    message can reach two bots of the same adapter, or two WhatsApp sessions in one group,
    and each is its own turn, so the connection index and the WAHA session are part of the
    key (a webhook is the primary bot, index 0). A retry repeats both.
    """
    if trigger_source == FROM_ME:
        return None
    if edited:
        # An edit carries the id of the message it edits and is a new turn. ``ts`` is the server's routing
        # time in ms: a re-sent copy repeats it and the next edit has another (chatlytics-hermes#57).
        # Without one, a retry can't be told from a second edit, so it is never dropped.
        if isinstance(ts, bool) or not isinstance(ts, (int, float)):
            return None
    if not (isinstance(message_id, str) and message_id and isinstance(chat_id, str) and chat_id):
        return None
    edit = f"|edit:{ts}" if edited else ""
    return f"{conn_index}|{session if isinstance(session, str) else ''}|{chat_id}|{message_id}{edit}"


def is_duplicate_delivery(adapter: Any, key: Optional[str]) -> bool:
    """True when ``key`` was already delivered to ``adapter`` (and records it if not)."""
    if key is None:
        return False
    dedup = getattr(adapter, "_dedup", None)
    if dedup is None:
        return False
    try:
        return bool(dedup.is_duplicate(key))
    except Exception:  # noqa: BLE001 -- dedup must never drop or break a turn
        logger.debug("message dedup raised; treating as first delivery", exc_info=True)
        return False


def forget_delivery(adapter: Any, key: str) -> None:
    """Take ``key`` back out of the dedup cache (best effort: both classes keep ``_seen``)."""
    seen = getattr(getattr(adapter, "_dedup", None), "_seen", None)
    if isinstance(seen, dict):
        seen.pop(key, None)


def _gate_key(chat_id: Any) -> Optional[str]:
    """The ordering-gate key of a chat: one key for every spelling of the same phone chat.

    ``canonical_identity`` folds ``@c.us`` / ``@s.whatsapp.net`` / ``:N`` device suffixes.
    ``@lid`` is a different namespace and cannot be mapped to a phone here, and a group
    JID is its own key.
    """
    raw = str(chat_id or "")
    if not raw:
        return None
    ident = _canonical_identity(raw)
    return f"{ident[0]}:{ident[1]}" if ident else raw


class ChatOrder:
    """Per-chat FIFO gate (chatlytics-hermes#52).

    ``BasePlatformAdapter.handle_message`` already runs ONE turn per session key and folds
    a message that arrives mid-turn into the pending one, so what is left to guarantee is
    the ORDER it is called in. aiohttp serves concurrent POSTs concurrently, and the work
    before ``handle_message`` (the summon call, read-scope) takes a different time per
    request, so a later message could overtake an earlier one. ``asyncio.Lock`` wakes its
    waiters first-in-first-out, and an uncontended acquire does not yield, so the order
    in which requests reach the gate is the order they reach core. A gate is dropped when
    nobody holds or waits for it.
    """

    def __init__(self) -> None:
        self._gates: Dict[str, List[Any]] = {}  # chat -> [lock, holders + waiters]

    @contextlib.asynccontextmanager
    async def turn(self, chat_id: str) -> Any:
        gate = self._gates.get(chat_id)
        if gate is None:
            gate = self._gates[chat_id] = [asyncio.Lock(), 0]
        gate[1] += 1
        try:
            async with gate[0]:
                yield
        finally:
            gate[1] -= 1
            if gate[1] == 0 and self._gates.get(chat_id) is gate:
                del self._gates[chat_id]


def make_webhook_handler(adapter: Any) -> Callable[[web.Request], Any]:
    """Return an aiohttp request handler bound to ``adapter``.

    The closure pattern keeps ``adapter`` out of the module's global
    state so the same module can serve multiple adapter instances
    (e.g. multi-tenant runtimes).
    """

    async def _process(request: web.Request, state: Dict[str, Any]) -> web.Response:
        body_bytes = await request.read()

        # Optional HMAC verification.
        secret = getattr(adapter, "webhook_secret", None)
        if secret:
            problem = signature_problem(secret, body_bytes, request.headers)
            if problem:
                logger.warning("Rejecting webhook from %s: %s", request.remote, problem)
                return web.json_response(
                    {"error": "invalid signature"}, status=401
                )

        try:
            payload = await request.json()
        except Exception as exc:  # noqa: BLE001 -- JSONDecodeError + aiohttp variants
            logger.warning("Rejecting webhook: invalid JSON: %s", exc)
            return web.json_response({"error": "invalid json"}, status=400)

        if not isinstance(payload, dict):
            return web.json_response(
                {"error": "payload must be a JSON object"}, status=400
            )
        body = webhook_body(payload)
        is_bot_envelope = body is not payload
        payload = body

        if not secret:
            if is_bot_envelope and payload.get("trigger_source") == FROM_ME:
                # chatlytics-hermes#59: the server's own summon. Unsigned it can't be believed, and as an
                # ordinary turn its answer would leave on the owner's session, not the bot's.
                # DO NOT let it run. 400: the server doesn't retry it.
                logger.warning(
                    "Rejecting unsigned webhook: it says the owner summoned this turn, which can't be verified "
                    "without CHATLYTICS_WEBHOOK_SECRET. Set the secret or use pull mode "
                    "(CHATLYTICS_INBOUND_MODE=longpoll)."
                )
                return web.json_response({"error": "a summon needs a signed webhook"}, status=400)
            bad = bad_unsigned_field(payload)
            if bad:
                # The value itself is not logged: it is whatever the poster typed.
                logger.warning("Rejecting unsigned webhook: %s", bad)
                return web.json_response({"error": bad}, status=400)

        try:
            event = normalize_payload(
                payload, adapter.platform, build_source=getattr(adapter, "build_source", None)
            )
        except ValueError as exc:
            logger.warning("Rejecting webhook: %s", exc)
            return web.json_response({"error": str(exc)}, status=400)

        # Same as adapter._dispatch_envelope (keep in sync). See group_context.py.
        if is_context(payload):
            adapter._group_context.add(
                None, str(payload["chatId"]), sender=payload.get("senderId"), text=payload.get("text"),
                message_id=payload.get("messageId"), ts=payload.get("ts"),
                note=rendezvous_note(payload) if secret else None,
            )
            return web.json_response({"status": "accepted"}, status=200)

        # chatlytics-hermes#51: a message id already delivered (a forwarder retry after a
        # 5xx/timeout, or the same message from the stream) is acked, never a second turn.
        # After the signature and parse checks so an unsigned post cannot poison the cache;
        # before the summon call and the other work a duplicate must not repeat.
        _dkey = delivery_key(
            event.source.chat_id,
            payload.get("messageId"),
            # Unsigned it isn't a summon, and has no ledger of its own, so it is deduplicated here.
            payload.get("trigger_source") if secret else None,
            edited=payload.get("edited"),
            ts=payload.get("ts"),
            session=payload.get("session") or payload.get("sessionName") or payload.get("waha_session"),
        )
        if is_duplicate_delivery(adapter, _dkey):
            logger.info(
                "webhook: duplicate message id %r in chat %s -- acked without a turn",
                log_id(payload.get("messageId")),
                log_id(event.source.chat_id),
            )
            return web.json_response({"status": "accepted"}, status=200)
        # The id is now recorded. If this request dies before handle_message is called (an
        # exception, or the client hanging up), _handle forgets it, so the forwarder's retry
        # of a message that never became a turn is not swallowed.
        state["key"] = _dkey

        # P-19 fix (carried forward): thread the WAHA `session` from the
        # inbound webhook to the outbound /api/v1/send. The Chatlytics
        # gateway requires `session` in the send body; without it every
        # reply 400s with "chatId and session are required". We read it
        # from the top-level payload (or raw_message.* aliases) and record
        # it via register_chat_session so send() can resolve it.
        try:
            inbound_session = (
                payload.get("session")
                or payload.get("sessionName")
                or payload.get("waha_session")
            )
            # chatlytics#956: same as adapter._dispatch_envelope (keep in sync): a summon names its
            # own session, so it doesn't change what the chat's other turns send. DO NOT REMOVE.
            _keeps_session = (
                bool(secret)
                and payload.get("trigger_source") == FROM_ME
                and event.source.chat_id in adapter._chat_session_map
            )
            if isinstance(inbound_session, str) and inbound_session and not _keeps_session:
                register = getattr(adapter, "register_chat_session", None)
                if callable(register):
                    register(event.source.chat_id, inbound_session)
        except Exception:  # noqa: BLE001 -- never let session bookkeeping break dispatch
            logger.debug("inbound session bookkeeping raised; continuing")

        # #3 OWNER TAGGING — same block as adapter._dispatch_envelope (keep
        # the two in sync). The sender identity on a webhook is authenticated
        # ONLY when the HMAC signature was verified above (a configured
        # secret + mismatch already returned 401). Without a secret anyone
        # who can reach this port can claim any senderId, so the owner flag
        # fails closed — lookalike markers are still neutralized.
        _owner_extra = getattr(getattr(adapter, "config", None), "extra", None) or {}
        if not secret and tagging_enabled(_owner_extra):
            _warn_once(
                "owner_tagging:webhook_unsigned",
                "owner tagging is configured (allow_admin_from / "
                "group_allow_admin_from) but CHATLYTICS_WEBHOOK_SECRET is "
                "unset — webhook sender ids are unauthenticated, so NO "
                "message will be tagged as from the owner. Set the secret or "
                "use pull mode (CHATLYTICS_INBOUND_MODE=longpoll)",
            )
        event = apply_typed_answer(event, payload, _owner_extra, sender_authenticated=bool(secret))
        event = apply_owner_tagging(
            event, _owner_extra, sender_authenticated=bool(secret)
        )
        # #5 OWNER ACCESS — same block as adapter._dispatch_envelope (keep in
        # sync). Unsigned webhook → no pin (fail closed).
        _owner_pinned = apply_owner_access(
            event, _owner_extra, sender_authenticated=bool(secret)
        )

        summon_scope = None
        # chatlytics#952 — same as adapter._dispatch_envelope (keep in sync). Only
        # a signed webhook can summon. Outside the try below on purpose: this one
        # must stop the turn, while prompt injection must never break dispatch.
        if secret:
            refusal = summon_refusal(payload)
            if refusal:
                adapter._summon_refused(payload, refusal)
                # 200, not 5xx: a retry cannot change this answer.
                return web.json_response({"status": "accepted"}, status=200)
            # chatlytics#956: same as adapter._dispatch_envelope (keep in sync). DO NOT REMOVE.
            if payload.get("trigger_source") == FROM_ME:
                summon_scope, why = await adapter._open_summon(payload, event)
                if summon_scope is None:
                    if why:
                        adapter._summon_refused(payload, why)
                    return web.json_response({"status": "accepted"}, status=200)
        elif payload.get("trigger_source") == FROM_ME:
            # An unsigned sender is unauthenticated, so this can't be believed, and it runs
            # as an ordinary turn. An unsigned turn is never the owner's DM and its opt-in is not
            # believed, so its memory goes (chatlytics#952, chat_refusal below). No summon line.
            logger.warning(
                "chatlytics#952: an unsigned webhook says the owner summoned this turn in chat %r. "
                "Without CHATLYTICS_WEBHOOK_SECRET that can't be verified, so it runs as an ordinary "
                "turn with no summon context line. Set "
                "the secret or use pull mode (CHATLYTICS_INBOUND_MODE=longpoll).",
                log_id(event.source.chat_id),
            )

        # v4.5.0 (chatlytics v5.4 P8): per-channel prompt injection — same
        # pattern as adapter._dispatch_envelope (keep the two in sync).
        # ``MessageEvent.channel_prompt`` is the harness's native per-turn
        # ephemeral system-prompt channel (applied at API call time, never
        # persisted to the transcript). Webhook envelopes POST the full
        # envelope dict, so the server's bot_module_config "channel-prompts"
        # value rides ``payload["channel_prompt"]``; the local config.yaml
        # ``channel_prompts`` map is the fallback.
        try:
            # chatlytics-hermes#60: this is system prompt text, so only a signed webhook may bring it.
            # The local config.yaml fallback below still applies.
            cp = payload.get("channel_prompt") if secret else None
            if not (isinstance(cp, str) and cp.strip()):
                try:
                    from gateway.platforms.base import resolve_channel_prompt

                    cp = resolve_channel_prompt(
                        getattr(getattr(adapter, "config", None), "extra", None)
                        or {},
                        event.source.chat_id,
                    )
                except Exception as exc:  # noqa: BLE001 -- harness drift
                    # v4.5.1 (review-d3 H7): version drift is operator-
                    # relevant — local channel_prompts config silently
                    # never applies. WARNING once, DEBUG thereafter.
                    _warn_once(
                        "channel_prompt:resolver_unavailable",
                        "channel-prompt config fallback unavailable: "
                        "gateway.platforms.base.resolve_channel_prompt "
                        "missing or raised (%s: %s) — hermes-agent version "
                        "drift; local channel_prompts config will NOT apply",
                        type(exc).__name__,
                        exc,
                    )
                    cp = None
            # chatlytics#956 — same as adapter._dispatch_envelope (keep in sync).
            # Only a signed webhook may say the owner summoned this turn.
            if secret:
                cp = with_trigger_context(
                    cp, payload, summon_scope.key if summon_scope else None,
                    read_scope.summon_read_prefix() if summon_scope else None,
                    memory_shared=bool(summon_scope and summon_scope.owner_memory),
                )
            # chatlytics#956 — same as adapter._dispatch_envelope (keep in sync). An unsigned webhook
            # is never the owner, and reads nothing. DO NOT REMOVE.
            if summon_scope is None:
                cp = read_scope.with_chat_limit(cp, read_scope.open_chat_turn(
                    payload, event, _owner_extra, authenticated=bool(secret), adapter=adapter,
                ))
            if isinstance(cp, str) and cp.strip():
                if hasattr(event, "channel_prompt"):
                    event.channel_prompt = cp.strip()
                else:
                    # v4.5.1 (review-d3 H7): configured prompt DROPPED —
                    # name the missing attribute.
                    _warn_once(
                        "channel_prompt:event_attr_missing",
                        "MessageEvent has no channel_prompt attribute "
                        "(hermes-agent too old for per-channel prompts) — "
                        "the configured channel prompt was dropped for "
                        "chat %s",
                        event.source.chat_id,
                    )
        except Exception:  # noqa: BLE001 -- prompt injection must never break dispatch
            logger.debug("channel_prompt injection raised; continuing")
        # chatlytics#952 — same as adapter._dispatch_envelope (keep in sync). Outside the try above on
        # purpose: any chat but the owner's own DM runs without the owner's memory, or not at all, unless
        # a signed envelope says the owner opted in, and a prompt that failed to build must stop it.
        # DO NOT REMOVE.
        if summon_scope is None:
            refusal = chat_refusal(payload, event, _owner_extra, authenticated=bool(secret))
            if refusal:
                log_chat_refused(event.source.chat_id, refusal)
                # 200, not 5xx: a retry cannot change this answer.
                return web.json_response({"status": "accepted"}, status=200)

        # #5: never a silent refusal — WARN with the reason (advisory only).
        admitted = report_gateway_refusal(
            adapter,
            event,
            _owner_extra,
            sender_authenticated=bool(secret),
            pinned=_owner_pinned,
        )
        if admitted is not False and summon_scope is None and not str(getattr(event, "text", "") or "").lstrip().startswith("/"):
            mark_takes(event, payload, payload.get("messageId") or True)
            if secret:  # the model is asked to follow the hint
                add_note(event, payload)
        state["dispatched"] = True
        try:
            await adapter.handle_message(event)
        except Exception:  # noqa: BLE001 -- never let dispatch errors crash the server
            # v4.5.1 (review-d3 M7): deliberately ack 200 + log at ERROR
            # rather than returning 500. The chatlytics server's
            # webhook-forwarder (src/webhook-forwarder.ts) retries 5xx /
            # 408 / network errors up to 3 more times before dead-lettering
            # — but a handle_message raise here is almost always
            # DETERMINISTIC (payload/harness bug), and worse, the raise may
            # land AFTER the agent turn was partially dispatched, so a 500
            # would make the server re-POST the same message and trigger
            # duplicate agent turns. 200 + the unmissable traceback below
            # is the lesser evil; non-deterministic transport-level
            # failures never reach this handler in the first place.
            logger.exception("handle_message raised; webhook still acked")

        return web.json_response({"status": "accepted"}, status=200)

    async def _handle(request: web.Request) -> web.Response:
        """Serve one POST, in arrival order within its chat (chatlytics-hermes#52).

        Peeks the chat id of a request that passes the signature check (a forged one
        never queues behind a real chat), then runs the whole of ``_process`` inside that
        chat's gate. ``request.read()`` is cached by aiohttp, so ``_process`` re-reads
        the same body.
        """
        chat_id = None
        try:
            body_bytes = await request.read()
            secret = getattr(adapter, "webhook_secret", None)
            if not secret or not signature_problem(secret, body_bytes, request.headers):
                peeked = await request.json()
                if isinstance(peeked, dict):
                    chat_id = _gate_key(webhook_body(peeked).get("chatId"))
        except Exception:  # noqa: BLE001 -- _process owns every error response
            chat_id = None
        state: Dict[str, Any] = {}
        try:
            if chat_id is None:
                return await _process(request, state)
            order = getattr(adapter, "_webhook_order", None)
            if order is None:
                order = adapter._webhook_order = ChatOrder()
            async with order.turn(chat_id):
                return await _process(request, state)
        except BaseException:
            if state.get("key") and not state.get("dispatched"):
                forget_delivery(adapter, state["key"])
            raise

    return _handle


def make_health_handler() -> Callable[[web.Request], Any]:
    """Return a trivial GET handler that responds with ``{"status": "ok"}``."""

    async def _handle(_request: web.Request) -> web.Response:
        return web.json_response({"status": "ok"}, status=200)

    return _handle
