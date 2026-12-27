"""Chatlytics tool handlers for Hermes (HERMES-05).

This module declares the full Chatlytics tool surface as a tuple of
``(name, schema, handler)`` triples in :data:`TOOLS`.  The plugin
``register()`` (in :mod:`chatlytics_hermes.adapter`) iterates the
tuple and calls ``ctx.register_tool(name=..., toolset='chatlytics',
schema=..., handler=...)`` for each entry, wrapping the bare async
handler in a closure that resolves the live ``ChatlyticsClient`` at
call time (since the adapter instance is constructed by the gateway
``adapter_factory`` *after* ``register()`` runs).

Handler contract:

    async def chatlytics_<action>(
        client: ChatlyticsClient,
        *,
        adapter: ChatlyticsAdapter | None = None,  # media handlers only
        **kwargs,
    ) -> dict

Return shape is **always** ``{"success": bool, ...}``.  ``True``
responses spread the gateway payload into the dict; ``False`` responses
include ``"error"`` (str) and, on HTTP failures, ``"status_code"`` and
``"raw_response"``.

Tool count is locked at **22** (v4.7.0, issue #35); the registration
test guards against accidental growth or shrinkage.  Sources:
- 8 baseline tools from the Claude Code MCP bundle
  (``chatlytics-mcp.js`` at ``omernesh/chatlytics-claude-code``).
- 10 messaging extensions specified in ROADMAP HERMES-05.
- 5 media tools wrapping HERMES-04 adapter handlers.
- (-2) overlap: ``chatlytics_send`` and ``chatlytics_read`` exist in
  both groups; counted once.
- +1 ``chatlytics_resolve_entity`` (v4.7.0): a Hermes bot could not
  reliably find a contact by name because the fuzzy ``resolveTarget``
  action was not exposed as a tool, so agents fell back to browsing
  ``chatlytics_directory`` and sometimes guessed the wrong candidate.
  See GitHub issue omernesh/chatlytics.ai#35.

= 8 + 10 + 5 - 2 + 1 = 22.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import re
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple
from urllib.parse import quote

import httpx

from . import read_scope, rendezvous
from .adapter import NO_TOKEN_PROMPT, _coerce_success_payload, _tool_times, _until, _url_file_field
from .client import ChatlyticsClient
from .send_once import DeliveryUnknown, post_send

logger = logging.getLogger("chatlytics_hermes.tools")

Handler = Callable[..., Awaitable[Dict[str, Any]]]


# v4.1.5 (telegram-style onboarding): tools that MUST NOT be no-token-guarded.
# These status/health tools should still report the degraded state rather than
# return a get-a-token prompt — an operator running chatlytics_health on a
# token-less gateway wants the health truth, not the onboarding nudge. Every
# OTHER tool in TOOLS is a DATA tool that hits the authed API and is guarded.
_NO_TOKEN_EXEMPT_TOOLS: frozenset = frozenset(
    {"chatlytics_health", "chatlytics_login"}
)


def _no_token_failure() -> Dict[str, Any]:
    """Canonical no-credential failure dict carrying NO_TOKEN_PROMPT.

    v4.1.5 (telegram-style onboarding): returned by every agent-callable
    DATA tool when the adapter loaded in the degraded no-credential state
    (no CHATLYTICS_BOT_TOKEN). Matches the standard tool failure shape
    (``{"success": False, "error": ...}``) so callers/relays treat it like
    any other non-success return — the ``error`` string is the relayable
    get-a-token guidance (Web UI + CLI routes).
    """
    return {"success": False, "error": NO_TOKEN_PROMPT}


def _adapter_lacks_credential(adapter: Any) -> bool:
    """True when ``adapter`` loaded WITHOUT a bot token (degraded state).

    v4.1.5: the per-tool guard short-circuits on this so data tools never
    issue an unauthenticated API call. Checks both the explicit
    ``_no_credential`` flag (set by ``connect()``) and a falsy
    ``_auth_token`` (defensive — covers a never-connected adapter).
    """
    if adapter is None:
        return False
    if getattr(adapter, "_no_credential", False):
        return True
    return not getattr(adapter, "_auth_token", "")


# ---------------------------------------------------------------------------
# Response shape helpers
# ---------------------------------------------------------------------------


def _ok(payload: Any) -> Dict[str, Any]:
    """Wrap a successful gateway response as ``{"success": True, ...payload}``.

    If ``payload`` is a dict, its keys are merged into the response
    (``success`` is then re-asserted ``True`` so a payload-side
    ``success: False`` cannot override the derived flag).  Non-dict
    payloads land under the ``"result"`` key.
    """
    if isinstance(payload, dict):
        out: Dict[str, Any] = {"success": True}
        out.update(payload)
        out["success"] = True
        return out
    return {"success": True, "result": payload}


def _err_from_response(response: httpx.Response) -> Dict[str, Any]:
    """Convert a non-2xx response into the canonical failure dict."""
    try:
        payload: Any = response.json()
    except Exception:  # noqa: BLE001
        # HERMES-09 (closes 02-LOW-01): operators tracing a malformed
        # gateway error response can see why raw_text was used.
        logger.debug(
            "_err_from_response JSON decode failed; using raw_text fallback"
        )
        payload = {"raw_text": response.text}
    msg = (
        payload.get("error") if isinstance(payload, dict) else None
    ) or f"HTTP {response.status_code}"
    return {
        "success": False,
        "error": msg,
        "status_code": response.status_code,
        "raw_response": payload,
    }


def _err_from_exception(exc: Exception) -> Dict[str, Any]:
    return {"success": False, "error": f"{type(exc).__name__}: {str(exc) or 'no detail'}"}


# Bug 3 (search ReadTimeout): server-side cold-cache search can exceed the
# client-level 30s default. ``chatlytics_search`` threads this longer read
# window through ``_post`` so ONLY the search call gets the extended timeout;
# every other tool keeps the default. connect/write/pool stay tight so a dead
# connection still fails fast — only the server's processing window is widened.
_SEARCH_TIMEOUT: httpx.Timeout = httpx.Timeout(
    connect=10.0, read=90.0, write=10.0, pool=10.0
)


# The hub's FROM_ME_ROUTE_ACTIONS: the /api/v1/actions verbs a reply route can move to the owner's
# number. Every other verb stays on the bot's own, whatever is named.
_ROUTE_ACTIONS = frozenset({"react", "startTyping", "stopTyping", "sendSeen"})


def _name_outbound_session(path: str, body: Dict[str, Any]) -> None:
    """chatlytics#956: a tool's send names the account the adapter's would. See adapter._outbound_session.

    DO NOT REMOVE. A send naming no session follows the chat's live reply route, so a tool on an
    ordinary turn would write from the owner's number while the owner's summon runs there, and a tool
    on a summon from the bot's number once a person's message closed the route.
    """
    resolver = read_scope.OUTBOUND_RESOLVER.get()
    if resolver is None:
        return
    if path == "/api/v1/send":
        holder: Any = body
    elif path == "/api/v1/actions":
        holder = body.get("params") or {}
        if body.get("action") not in _ROUTE_ACTIONS:
            read_scope.refuse_off_route_action(holder)
            return
    else:
        return
    on_summon = read_scope.current_turn_key() is not None
    if "session" in body and not on_summon:
        return
    if on_summon and body.get("type") != "forward":  # a forward's id names the chat it comes from, not the target
        # The message id decides. The hub 403s a chatId that isn't the chat the id names, and a reaction
        # to this chat's message with any other chatId, or none, would run from the bot's number.
        for named in read_scope.message_id_chats(holder):
            session, routed = resolver(named)
            if routed:
                body["session"] = session
                holder["chatId"] = named
                return
    chat = holder.get("chatId")
    session, routed_chat = resolver(chat) if isinstance(chat, str) and chat else (None, None)
    if session:
        body["session"] = session
    if routed_chat:
        holder["chatId"] = routed_chat


def _chat_of_body(body: Dict[str, Any]) -> Any:
    return body.get("chatId") or (body.get("params") or {}).get("chatId")


def _note_summon_refusal(body: Dict[str, Any], response: httpx.Response) -> None:
    """A 409 closes a summon's route for its later sends, as it does on the adapter's own paths."""
    try:
        payload = response.json()
    except Exception:  # noqa: BLE001 -- no code, so it says nothing about the route
        return
    read_scope.note_route_refused(read_scope.current_turn_key(), _chat_of_body(body), payload)


async def _post(
    client: ChatlyticsClient,
    path: str,
    body: Dict[str, Any],
    *,
    timeout: Any = httpx.USE_CLIENT_DEFAULT,
) -> Dict[str, Any]:
    """POST helper -- enforces the canonical return shape.

    MD-01 fix (HERMES-08): delegates success derivation to
    :func:`chatlytics_hermes.adapter._coerce_success_payload` so this
    helper, ``_make_send_result``, and ``_standalone_send`` all agree
    on the contract.  In particular, a gateway response of
    ``200 {"success": false, "error": "..."}`` now correctly returns
    ``{"success": false, ...}`` instead of being coerced to truthy by
    :func:`_ok`.

    ``timeout`` defaults to the client-level timeout; callers that need a
    longer read window (e.g. ``chatlytics_search`` cold-cache) pass an
    explicit :class:`httpx.Timeout`. Bug 3 fix.
    """
    try:
        _name_outbound_session(path, body)
    except read_scope.SummonSendRefused as exc:
        read_scope.log_send_refused(exc, _chat_of_body(body), read_scope.current_turn_key())
        return {"success": False, "error": exc.error}
    try:
        if path == "/api/v1/send":
            # chatlytics#2021: answer before the host gives the call up, or the agent sends the message again.
            response = await _until(time.monotonic() + _tool_times()[1], post_send(client, body))
        else:
            response = await client.post(path, json=body, timeout=timeout)
    except asyncio.TimeoutError:
        return _err_from_exception(DeliveryUnknown("still being sent"))
    except httpx.RequestError as exc:
        return _err_from_exception(exc)
    if response.status_code == 409:
        _note_summon_refusal(body, response)
    if response.status_code >= 400:
        return _err_from_response(response)
    try:
        payload = response.json()
    except Exception:  # noqa: BLE001
        # HERMES-09 (closes 02-LOW-01): same rationale as
        # _err_from_response -- operators see the decode-failure
        # fallback instead of a mysterious raw_text payload.
        logger.debug("_post JSON decode failed; using raw_text fallback")
        return _ok({"raw_text": response.text})
    success, error_msg = _coerce_success_payload(response.status_code, payload)
    if not success:
        return {
            "success": False,
            "error": error_msg,
            "status_code": response.status_code,
            "raw_response": payload,
        }
    return _ok(payload)


async def _get(
    client: ChatlyticsClient,
    path: str,
    params: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """GET helper -- enforces the canonical return shape.

    MD-01 fix (HERMES-08): see :func:`_post` docstring.
    """
    try:
        response = await client.get(path, params=params)
    except httpx.RequestError as exc:
        return _err_from_exception(exc)
    if response.status_code >= 400:
        return _err_from_response(response)
    try:
        payload = response.json()
    except Exception:  # noqa: BLE001
        # HERMES-09 (closes 02-LOW-01).
        logger.debug("_get JSON decode failed; using raw_text fallback")
        return _ok({"raw_text": response.text})
    success, error_msg = _coerce_success_payload(response.status_code, payload)
    if not success:
        return {
            "success": False,
            "error": error_msg,
            "status_code": response.status_code,
            "raw_response": payload,
        }
    return _ok(payload)


async def _request(
    client: ChatlyticsClient,
    method: str,
    path: str,
    *,
    body: Optional[Dict[str, Any]] = None,
    params: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """PUT / PATCH / DELETE helper -- same return contract as :func:`_post`."""
    try:
        response = await client.request(method, path, json=body, params=params)
    except httpx.RequestError as exc:
        return _err_from_exception(exc)
    if response.status_code >= 400:
        return _err_from_response(response)
    try:
        payload = response.json()
    except Exception:  # noqa: BLE001
        logger.debug("_request JSON decode failed; using raw_text fallback")
        return _ok({"raw_text": response.text})
    success, error_msg = _coerce_success_payload(response.status_code, payload)
    if not success:
        return {
            "success": False,
            "error": error_msg,
            "status_code": response.status_code,
            "raw_response": payload,
        }
    return _ok(payload)


def _media_result_dict(result: Any) -> Dict[str, Any]:
    """Convert an adapter ``SendResult`` into the tool return shape."""
    success = bool(getattr(result, "success", False))
    out: Dict[str, Any] = {"success": success}
    message_id = getattr(result, "message_id", None)
    if message_id is not None:
        out["messageId"] = message_id
    error = getattr(result, "error", None)
    if error and not success:
        out["error"] = error
    raw = getattr(result, "raw_response", None)
    if raw is not None:
        out["raw_response"] = raw
    return out


# ---------------------------------------------------------------------------
# JSON Schemas (Draft 2020-12)
# ---------------------------------------------------------------------------

_DRAFT = "https://json-schema.org/draft/2020-12/schema"


# HERMES-14 (v3.0 BREAKING -- see CHANGELOG entry "BREAKING -- strict JID
# regex on chatId schemas"): replaces v2.1's permissive
# ``_CHAT_ID_PATTERN`` (which only rejected empty + control chars) with
# a strict JID-only validator. Matches the sibling JS bundle's canonical
# ``looksLikeJid`` regex at
# ``chatlytics-claude-code/servers/chatlytics-mcp.js:58-61``:
#
#     function looksLikeJid(s) {
#       if (typeof s !== "string" || s.length === 0) return false;
#       return /@(c\.us|g\.us|lid|newsletter)$/i.test(s);
#     }
#
# Suffix families (lowercase, per WAHA convention):
#   - ``@c.us``       -- 1:1 contacts
#   - ``@g.us``       -- groups
#   - ``@lid``        -- NOWEB linked-id form
#   - ``@newsletter`` -- channels / newsletters
#
# Phones, display names, and ambiguous strings are now rejected at the
# schema boundary. Callers MUST pre-resolve via ``chatlytics_search``
# before invoking any chatId-bearing tool.
#
# Note on case-sensitivity: JSON Schema ``pattern`` flags are
# implementation-defined; jsonschema's Python validator treats the
# pattern as case-sensitive by default. The JS ``/i`` flag is permissive
# but real-world WAHA JIDs are lowercase, so case-sensitivity matches
# the JS bundle's behavior for every legitimate input.
_JID_PATTERN: str = r"^.+@(c\.us|g\.us|lid|newsletter)$"

# ``_message_id_field`` stays on the v2.1 permissive validator (empty +
# control-char rejection only). The JS canonical bundle does NOT regex-
# validate WhatsApp messageIds -- they are treated as opaque strings --
# so the Python plugin matches. Renamed from ``_CHAT_ID_PATTERN`` to
# make the dual intent explicit; the messageId helper still uses it.
_PERMISSIVE_ID_PATTERN: str = r"^[^\x00-\x1f\x7f]+$"


def _chat_id_field(
    description: str = (
        "WhatsApp JID. Format: <id>@<suffix> where suffix is one of "
        "c.us (1:1), g.us (groups), lid (NOWEB linked-id), "
        "newsletter (channels). Phones and display names are rejected -- "
        "use chatlytics_search first to resolve them to a JID."
    ),
) -> Dict[str, Any]:
    """Reusable schema fragment for ``chatId`` properties (strict JID).

    HERMES-14 (v3.0 BREAKING): emits a Draft 2020-12 string schema with
    ``minLength: 1`` and a ``pattern`` enforcing the JID suffix families
    (c.us / g.us / lid / newsletter). Inputs that lack a valid suffix --
    bare phones, display names, ambiguous strings -- are rejected at
    validation time.

    Callers needing a permissive identifier (e.g. ``messageId``) should
    use :func:`_message_id_field` instead.
    """
    return {
        "type": "string",
        # HERMES-18 (closes Phase 10 LOW-02): ``minLength: 1`` is
        # deliberately redundant with the pattern's ``+`` quantifier
        # (``+`` already rejects empty strings). The two-layer guard
        # is intentional defense-in-depth: a future maintainer who
        # changes the pattern to ``*`` (zero-or-more) will not
        # accidentally allow empty chatIds through validation.
        "minLength": 1,
        "pattern": _JID_PATTERN,
        "description": description,
    }


def _message_id_field(
    description: str = "Target message identifier.",
) -> Dict[str, Any]:
    """Reusable schema fragment for ``messageId`` properties.

    HERMES-14: stays permissive (empty + control-char rejection only).
    The sibling JS bundle (``looksLikeJid`` at
    ``servers/chatlytics-mcp.js``) does NOT regex-validate WhatsApp
    messageIds -- they are treated as opaque strings. Matching that
    behavior here keeps the Python plugin and JS bundle in lockstep.
    """
    return {
        "type": "string",
        # HERMES-18 (closes Phase 10 LOW-02): ``minLength: 1`` is
        # deliberately redundant with the pattern's ``+`` quantifier
        # (``+`` already rejects empty strings). The two-layer guard
        # is intentional defense-in-depth -- see the same rationale
        # on :func:`_chat_id_field`.
        "minLength": 1,
        "pattern": _PERMISSIVE_ID_PATTERN,
        "description": description,
    }


SEND_SCHEMA: Dict[str, Any] = {
    "$schema": _DRAFT,
    "title": "chatlytics_send",
    "description": "Send a WhatsApp text message via the Chatlytics gateway.",
    "type": "object",
    "properties": {
        "chatId": _chat_id_field(
            "Chat JID (e.g. 12036...@g.us, 9725...@c.us). "
            "Use chatlytics_search to resolve names/phones to a JID."
        ),
        "text": {"type": "string", "minLength": 1, "description": "Message text."},
        "replyTo": _message_id_field("Optional message ID to reply to."),
        "accountId": {"type": "string", "description": "Optional Chatlytics account override."},
    },
    "required": ["chatId", "text"],
    "additionalProperties": False,
}


REPLY_SCHEMA: Dict[str, Any] = {
    "$schema": _DRAFT,
    "title": "chatlytics_reply",
    "description": "Reply to a specific WhatsApp message (sets replyTo).",
    "type": "object",
    "properties": {
        "chatId": _chat_id_field(),
        "text": {"type": "string", "minLength": 1},
        "replyTo": _message_id_field("Message ID being replied to."),
        "accountId": {"type": "string"},
    },
    "required": ["chatId", "text", "replyTo"],
    "additionalProperties": False,
}


REACT_SCHEMA: Dict[str, Any] = {
    "$schema": _DRAFT,
    "title": "chatlytics_react",
    "description": "Send an emoji reaction to a message.",
    "type": "object",
    "properties": {
        "messageId": _message_id_field(),
        "emoji": {"type": "string", "minLength": 1, "description": "Single emoji."},
        "chatId": _chat_id_field("Optional chat context."),
    },
    "required": ["messageId", "emoji"],
    "additionalProperties": False,
}


EDIT_SCHEMA: Dict[str, Any] = {
    "$schema": _DRAFT,
    "title": "chatlytics_edit",
    "description": (
        "Edit a WhatsApp message this bot already sent. messageId must be the full message id "
        "(true_/false_<chat>_<id>); it names the chat. If the edit can't apply, success is false."
    ),
    "type": "object",
    "properties": {
        "messageId": _message_id_field(),
        "text": {"type": "string", "minLength": 1},
        "chatId": _chat_id_field(),
    },
    "required": ["messageId", "text"],
    "additionalProperties": False,
}


FORWARD_MESSAGE_SCHEMA: Dict[str, Any] = {
    "$schema": _DRAFT,
    "title": "chatlytics_forward_message",
    "description": (
        "Forward an existing WhatsApp message (text, photo, video, voice note, audio, document, location, contact "
        "card) to another chat. When you are asked to forward something, use this. Don't download it and upload it "
        "again. Usually WhatsApp shows it as Forwarded (forwarded_as: native). Some messages from group members can "
        "only be sent again as a copy (forwarded_as: copy): the same text, caption and media, without the Forwarded "
        "label, the quote and the @mentions. View-once messages can't be forwarded, nor stickers and polls that need "
        "a copy."
    ),
    "type": "object",
    "properties": {
        "chatId": _chat_id_field(
            "The chat to forward the message TO. Use chatlytics_search to resolve names/phones to a JID."
        ),
        "messageId": _message_id_field(
            "The full id of the message to forward (true_/false_<chat>_<id>), as chatlytics_read gives it. "
            "It names the chat the message is in."
        ),
    },
    "required": ["chatId", "messageId"],
    "additionalProperties": False,
}


UNSEND_SCHEMA: Dict[str, Any] = {
    "$schema": _DRAFT,
    "title": "chatlytics_unsend",
    "description": "Recall (unsend) a previously sent message.",
    "type": "object",
    "properties": {
        "messageId": _message_id_field(),
        "chatId": _chat_id_field(),
    },
    "required": ["messageId"],
    "additionalProperties": False,
}


PIN_SCHEMA: Dict[str, Any] = {
    "$schema": _DRAFT,
    "title": "chatlytics_pin",
    "description": "Pin a message in a chat.",
    "type": "object",
    "properties": {
        "messageId": _message_id_field(),
        "chatId": _chat_id_field(),
        "duration": {"type": "integer", "minimum": 1, "description": "Pin duration in seconds (optional)."},
    },
    "required": ["messageId"],
    "additionalProperties": False,
}


UNPIN_SCHEMA: Dict[str, Any] = {
    "$schema": _DRAFT,
    "title": "chatlytics_unpin",
    "description": "Unpin a message in a chat.",
    "type": "object",
    "properties": {
        "messageId": _message_id_field(),
        "chatId": _chat_id_field(),
    },
    "required": ["messageId"],
    "additionalProperties": False,
}


READ_SCHEMA: Dict[str, Any] = {
    "$schema": _DRAFT,
    "title": "chatlytics_read",
    "description": "Read recent messages from a chat (paged).",
    "type": "object",
    "properties": {
        "chatId": _chat_id_field(),
        "limit": {"type": "integer", "minimum": 1, "maximum": 1000, "default": 10},
    },
    "required": ["chatId"],
    "additionalProperties": False,
}


DELETE_SCHEMA: Dict[str, Any] = {
    "$schema": _DRAFT,
    "title": "chatlytics_delete",
    "description": (
        "Delete a message (local-only or for everyone, gateway-dependent). "
        "Bot-token callers may be refused: delete is not in the hub's "
        "bot-dispatchable action set."
    ),
    "type": "object",
    "properties": {
        "messageId": _message_id_field(),
        "chatId": _chat_id_field(),
        "forEveryone": {"type": "boolean", "default": False},
    },
    "required": ["messageId"],
    "additionalProperties": False,
}


POLL_SCHEMA: Dict[str, Any] = {
    "$schema": _DRAFT,
    "title": "chatlytics_poll",
    "description": (
        "Create a WhatsApp poll in a chat. Sent through POST /api/v1/send "
        "(type: poll), the route bot tokens use for every send. "
        "``name`` is accepted as an alias of ``question``."
    ),
    "type": "object",
    "properties": {
        "chatId": _chat_id_field(),
        "question": {"type": "string", "minLength": 1, "maxLength": 255},
        "name": {"type": "string", "minLength": 1, "maxLength": 255, "description": "Alias of ``question``."},
        "options": {
            "type": "array",
            "items": {"type": "string", "minLength": 1, "maxLength": 100},
            "minItems": 2,
            "maxItems": 12,
        },
        "multiple": {"type": "boolean", "default": False, "description": "Allow multiple selections."},
    },
    "required": ["chatId", "options"],
    "anyOf": [{"required": ["question"]}, {"required": ["name"]}],
    "additionalProperties": False,
}


# Media tools share a common shape: chatId + file (URL or local path; mediaUrl/filePath aliases), optional caption.
def _media_schema(title: str, description: str, extra_props: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    base: Dict[str, Any] = {
        "$schema": _DRAFT,
        "title": title,
        "description": description,
        "type": "object",
        "properties": {
            # HERMES-14 (v3.0 BREAKING): strict JID validation via _chat_id_field().
            "chatId": _chat_id_field(),
            "file": {"type": "string", "description": "Media to send: an https:// URL or a local file path (preferred — URL vs path auto-detected). If it is too large, the error says how large it may be."},
            "mediaUrl": {"type": "string", "format": "uri", "description": "https:// URL of the media (alias of file)."},
            "filePath": {"type": "string", "description": "Local file path (alias of file)."},
            "caption": {"type": "string"},
        },
        "required": ["chatId"],
        "anyOf": [
            {"required": ["file"]},
            {"required": ["mediaUrl"]},
            {"required": ["filePath"]},
        ],
        "additionalProperties": False,
    }
    if extra_props:
        base["properties"].update(extra_props)
    return base


SEND_IMAGE_SCHEMA = _media_schema(
    "chatlytics_send_image",
    "Send an image (URL or local file).",
)
SEND_VOICE_SCHEMA = _media_schema(
    "chatlytics_send_voice",
    "Send an audio file as a WhatsApp voice bubble (push-to-talk UX).",
)
SEND_VIDEO_SCHEMA = _media_schema(
    "chatlytics_send_video",
    "Send a video as inline playable media.",
)
SEND_FILE_SCHEMA = _media_schema(
    "chatlytics_send_file",
    "Send a generic file as a downloadable WhatsApp document.",
    extra_props={"filename": {"type": "string", "description": "Displayed attachment name."}},
)
SEND_ANIMATION_SCHEMA = _media_schema(
    "chatlytics_send_animation",
    "Send an animated GIF or short MP4 (delivered as inline video).",
)


DIRECTORY_SCHEMA: Dict[str, Any] = {
    "$schema": _DRAFT,
    "title": "chatlytics_directory",
    "description": (
        "Browse or SEARCH WhatsApp contacts, groups and newsletters. Pass "
        "`search=<name or phone fragment>` to filter (indexed, Hebrew ok). "
        "For a single best match by name use chatlytics_resolve_entity."
    ),
    "type": "object",
    "properties": {
        "type": {"type": "string", "enum": ["contact", "group", "newsletter"]},
        "search": {
            "type": "string",
            "description": (
                "Substring filter (indexed, Hebrew ok). For a single best "
                "match by name, prefer chatlytics_resolve_entity instead."
            ),
        },
        "limit": {"type": "integer", "minimum": 1, "maximum": 1000},
    },
    "required": [],
    "additionalProperties": False,
}


SEARCH_SCHEMA: Dict[str, Any] = {
    "$schema": _DRAFT,
    "title": "chatlytics_search",
    "description": "Search WhatsApp contacts, groups, and channels by name.",
    "type": "object",
    "properties": {
        "query": {"type": "string", "minLength": 1},
    },
    "required": ["query"],
    "additionalProperties": False,
}


# HERMES issue #35 (v4.7.0): Robin (a Hermes bot) could not find a contact
# by name because chatlytics_directory is described as "Browse..." and the
# real fuzzy resolver (server-side `resolveTarget` action) was not exposed
# as a tool -- he used a partner's MCP instead, and his first guess was the
# WRONG phone number. This schema/handler pair exposes `resolveTarget`
# directly with a description written to stop that guess: the tool ONLY
# ever says "this is the one" when the server has positively identified a
# single winner (`best` non-null); otherwise the render leads with an
# explicit "ask the user" instruction. See _render_resolve_entity below.
RESOLVE_ENTITY_SCHEMA: Dict[str, Any] = {
    "$schema": _DRAFT,
    "title": "chatlytics_resolve_entity",
    "description": (
        "Find a WhatsApp contact, group or channel by name or phone BEFORE "
        "sending. Returns ranked candidates with confidence. `best` is set "
        "only when one candidate clearly wins; if it is null the match is "
        "ambiguous or weak -- ask the user which candidate they mean, "
        "never guess. Use this instead of browsing the directory."
    ),
    "type": "object",
    "properties": {
        "query": {
            "type": "string",
            "minLength": 1,
            "description": "Name or phone number to resolve.",
        },
        "type": {
            "type": "string",
            "enum": ["contact", "group", "channel", "auto"],
            "description": "Restrict the search to one entity type. Default: auto (search everything).",
        },
    },
    "required": ["query"],
    "additionalProperties": False,
}


# ---------------------------------------------------------------------------
# Access / gates (#17) -- mirror the server MCP tools of the same
# name (chatlytics_access, chatlytics_gates). Descriptions
# keep the server wording, in particular that a bot grants itself access ONLY
# when its owner explicitly asks.
# ---------------------------------------------------------------------------

ACCESS_SCHEMA: Dict[str, Any] = {
    "$schema": _DRAFT,
    "title": "chatlytics_access",
    "description": (
        "Give THIS bot access to a chat, or take it away. Use ONLY when the "
        "bot's owner explicitly asks you to give the bot access to a chat "
        "(e.g. \"forward this to group X\", \"you may talk to Dana\"). If the "
        "owner asked you to send or forward to this chat, that is the "
        "permission: grant it, also after bot_unpaired, and say so. NEVER "
        "call it on your own initiative: when the owner didn't ask, pass a "
        "refusal's hint to the owner instead. After granting, tell the owner exactly what "
        "you granted (chat, dm or group, and until when). "
        "action=list_grants lists the bot's active grants with expiry. "
        "action=grant lets the bot reply to a contact (scope dm) or group "
        "(scope group); a contact is also heard, but a group is heard only "
        "while the deployment's group paired routing is on: target is a "
        "name, phone or JID (a name is resolved and refused when ambiguous); "
        "hours (default 8) or permanent:true (never expires; needs the "
        "chatlytics_bot_self_write scope). action=revoke removes a grant "
        "(needs chatlytics_bot_self_write). action=get_allowed_groups reads "
        "the session's group allow-list; action=edit_allowed_groups "
        "adds/removes groups on it (own-workspace sessions only; needs "
        "chatlytics_bot_self_write; on a session with no list every group is "
        "already admitted, so add changes nothing, and a remove that would "
        "empty the list is refused). Every change is audited."
    ),
    "type": "object",
    "properties": {
        "action": {
            "type": "string",
            "enum": ["list_grants", "grant", "revoke", "get_allowed_groups", "edit_allowed_groups"],
            "description": "What to do",
        },
        "target": {
            "type": "string",
            "description": "grant/revoke: the contact or group -- a display name, phone number or JID (...@c.us / ...@lid / ...@g.us)",
        },
        "scope": {
            "type": "string",
            "enum": ["dm", "group"],
            "description": "grant/revoke: dm (a contact) or group. Default: group when target resolves to a ...@g.us JID, else dm",
        },
        "hours": {
            "type": "integer",
            "minimum": 1,
            "description": "grant: how long the grant lasts, in hours (default 8)",
        },
        "permanent": {
            "type": "boolean",
            "description": "grant: true = never expires (needs chatlytics_bot_self_write). Do not combine with hours",
        },
        "session": {
            "type": "string",
            "description": "get/edit_allowed_groups: a session your own workspace owns; default = the bot's own session. With edit_allowed_groups, when you pass session, add/remove must be ...@g.us JIDs (group names are only resolved for the bot's own session)",
        },
        "add": {
            "type": "array",
            "items": {"type": "string"},
            "description": "edit_allowed_groups: groups to admit -- names or ...@g.us JIDs",
        },
        "remove": {
            "type": "array",
            "items": {"type": "string"},
            "description": "edit_allowed_groups: groups to drop -- names or ...@g.us JIDs",
        },
    },
    "required": ["action"],
    "additionalProperties": False,
}

GATES_SCHEMA: Dict[str, Any] = {
    "$schema": _DRAFT,
    "title": "chatlytics_gates",
    "description": (
        "Read or change THIS bot's own session send gates. "
        "action=get_quiet_hours returns the effective quiet-hours window for "
        "the bot's sends (effective_window/ends_at = today's daily-jittered "
        "window the send gate enforces); action=set_quiet_hours changes the "
        "session's quiet hours (enabled/start/end HH:MM/timezone IANA or "
        "null = follow the session's location; jitterMinutes 0-60 or null; "
        "reset=true returns to the inherited default). A bot cannot turn "
        "quiet hours off or set a window under 4 hours (400 ban_risk_refused). "
        "Omit fields you are not changing; null resets (timezone null = follow "
        "location, jitterMinutes null = default). "
        "Only the bot's own session; changing requires the "
        "chatlytics_bot_self_write scope; every change is audited."
    ),
    "type": "object",
    "properties": {
        "action": {
            "type": "string",
            "enum": ["get_quiet_hours", "set_quiet_hours"],
            "description": "What to do",
        },
        "enabled": {"type": "boolean", "description": "set_quiet_hours: quiet hours on/off"},
        "start": {"type": "string", "description": "set_quiet_hours: window start, HH:MM (24h)"},
        "end": {"type": "string", "description": "set_quiet_hours: window end (exclusive), HH:MM (24h)"},
        "timezone": {
            "type": ["string", "null"],
            "description": "set_quiet_hours: IANA zone, or null to follow the session's location",
        },
        "jitterMinutes": {
            "type": ["integer", "null"],
            "description": "set_quiet_hours: daily jitter on each window edge, 0-60 minutes; null = default",
        },
        "reset": {
            "type": "boolean",
            "description": "set_quiet_hours: true clears the session override (inherit the default)",
        },
    },
    "required": ["action"],
    "additionalProperties": False,
}

ACTIONS_SCHEMA: Dict[str, Any] = {
    "$schema": _DRAFT,
    "title": "chatlytics_actions",
    "description": "List the full Chatlytics action catalog (~100 actions).",
    "type": "object",
    "properties": {},
    "required": [],
    "additionalProperties": False,
}


HEALTH_SCHEMA: Dict[str, Any] = {
    "$schema": _DRAFT,
    "title": "chatlytics_health",
    "description": "Check Chatlytics gateway and WhatsApp connection status.",
    "type": "object",
    "properties": {},
    "required": [],
    "additionalProperties": False,
}


LOGIN_SCHEMA: Dict[str, Any] = {
    "$schema": _DRAFT,
    "title": "chatlytics_login",
    "description": (
        "Validate the configured API key and webhook registration via /health. "
        "Returns success=True only when webhook_registered is True (matches the "
        "Claude Code MCP bundle semantics in chatlytics-mcp.js). On "
        "webhook_registered=False the tool returns success=False with the "
        "webhook_registered + sessions fields populated for diagnostic visibility."
    ),
    "type": "object",
    "properties": {},
    "required": [],
    "additionalProperties": False,
}


DISPATCH_SCHEMA: Dict[str, Any] = {
    "$schema": _DRAFT,
    "title": "chatlytics_dispatch",
    "description": (
        "Dispatch any Chatlytics action by name (POST /api/v1/actions). "
        "Send verbs (send, reply, poll, sendPoll, sendImage, sendVideo, sendFile, sendVoice, "
        "sendPollVote, sendLocation, sendContactVcard, sendEvent, sendLinkPreview) and edit are "
        "posted to POST /api/v1/send instead, like chatlytics_send; media must be an http(s) URL. "
        "Use chatlytics_actions to list the catalog. Use specific tools "
        "(chatlytics_send/react/...) for common operations."
    ),
    "type": "object",
    "properties": {
        "action": {"type": "string", "minLength": 1, "description": "Action name from the catalog."},
        "target": {"type": "string", "description": "Optional chat ID / JID / contact name (action-dependent)."},
        "parameters": {"type": "object", "description": "Action-specific parameters."},
        "session": {
            "type": "string",
            "description": (
                "Optional session ID. Ignored for send verbs and edit: those go through POST /api/v1/send, "
                "which sends from the turn's own account."
            ),
        },
    },
    "required": ["action"],
    "additionalProperties": False,
}


# ---------------------------------------------------------------------------
# Handlers -- Messaging (11)
# ---------------------------------------------------------------------------


async def chatlytics_send(
    client: ChatlyticsClient,
    *,
    chatId: str,
    text: str,
    replyTo: Optional[str] = None,
    accountId: Optional[str] = None,
) -> Dict[str, Any]:
    body: Dict[str, Any] = {"chatId": chatId, "text": text}
    if replyTo:
        body["replyTo"] = replyTo
    if accountId:
        body["accountId"] = accountId
    return await _post(client, "/api/v1/send", body)


async def chatlytics_reply(
    client: ChatlyticsClient,
    *,
    chatId: str,
    text: str,
    replyTo: str,
    accountId: Optional[str] = None,
) -> Dict[str, Any]:
    body: Dict[str, Any] = {"chatId": chatId, "text": text, "replyTo": replyTo}
    if accountId:
        body["accountId"] = accountId
    return await _post(client, "/api/v1/send", body)


async def chatlytics_react(
    client: ChatlyticsClient,
    *,
    messageId: str,
    emoji: str,
    chatId: Optional[str] = None,
) -> Dict[str, Any]:
    params: Dict[str, Any] = {"messageId": messageId, "emoji": emoji}
    if chatId:
        params["chatId"] = chatId
    body: Dict[str, Any] = {"action": "react", "params": params}
    return await _post(client, "/api/v1/actions", body)


def _same_chat(a: str, b: str) -> bool:
    fix = lambda j: j.strip().replace("@s.whatsapp.net", "@c.us")  # noqa: E731
    return fix(a) == fix(b)


async def chatlytics_edit(
    client: ChatlyticsClient,
    *,
    messageId: str,
    text: str,
    chatId: Optional[str] = None,
) -> Dict[str, Any]:
    """Edit a message this bot sent, through ``POST /api/v1/send`` with ``edit_message_id``.

    chatlytics.ai#1102: the ``edit`` action on ``/api/v1/actions`` always runs on the bot's own
    session, so for a bubble sent from the connection owner's number it is refused with 409
    ``edit_sent_from_other_session``. ``edit_message_id`` on ``/send`` edits through the session
    that sent the bubble. DO NOT go back to ``{"action": "edit"}``.

    DO NOT REMOVE the three guards. The hub falls back to a NEW message when it can't edit
    (``edit_fallback``) or ignores the edit (``edit_ignored``) and still answers 200; reporting that as
    an edit lets the model claim an edit that never happened. The full id names the chat, so the chat is
    never guessed, and no ``session`` is taken from the model: ``_name_outbound_session`` chooses it.
    """
    named = read_scope.message_id_chats({"messageId": messageId})
    if not named:
        return {
            "success": False,
            "error": "Editing needs the full message id (true_/false_<chat>_<id>); a short id does not name its chat. Nothing was changed.",
        }
    if chatId and not _same_chat(chatId, named[0]):
        return {
            "success": False,
            "error": "chatId is not the chat this message id names. Nothing was changed.",
        }
    body: Dict[str, Any] = {"chatId": named[0], "text": text, "edit_message_id": messageId}
    result = await _post(client, "/api/v1/send", body)
    if result.get("success") and (result.get("edit_fallback") or result.get("edit_ignored")):
        result["success"] = False
        result["edited"] = False
        result["error"] = (
            "The edit did not apply; a new message was posted instead "
            f"({result.get('edit_fallback') or 'edit_ignored'}). Do not tell the user the message was edited."
        )
    return result


async def chatlytics_forward_message(client: ChatlyticsClient, *, chatId: str, messageId: str) -> Dict[str, Any]:
    """Forward a message through ``POST /api/v1/send`` with ``type: "forward"`` (#139).

    DO NOT send it as the ``forwardMessage`` action: the hub refuses that for a bot token. The body's ``chatId`` is
    the chat it goes to, never the one the message is in: see ``_name_outbound_session``.
    """
    if not read_scope.message_id_chats({"messageId": messageId}):
        return {
            "success": False,
            "error": "Forwarding needs the full message id (true_/false_<chat>_<id>), as chatlytics_read gives it. Nothing was sent.",
        }
    # On a summon the summoned chat is written to from the owner's number, and the hub forwards nothing from there.
    try:
        read_scope.refuse_off_route_action({"chatId": chatId})
    except read_scope.SummonSendRefused as exc:
        read_scope.log_send_refused(exc, chatId, read_scope.current_turn_key())
        return {"success": False, "error": exc.error}
    return await _post(client, "/api/v1/send", {"chatId": chatId, "type": "forward", "messageId": messageId})


async def chatlytics_unsend(
    client: ChatlyticsClient,
    *,
    messageId: str,
    chatId: Optional[str] = None,
) -> Dict[str, Any]:
    params: Dict[str, Any] = {"messageId": messageId}
    if chatId:
        params["chatId"] = chatId
    body: Dict[str, Any] = {"action": "unsend", "params": params}
    return await _post(client, "/api/v1/actions", body)


async def chatlytics_pin(
    client: ChatlyticsClient,
    *,
    messageId: str,
    chatId: Optional[str] = None,
    duration: Optional[int] = None,
) -> Dict[str, Any]:
    params: Dict[str, Any] = {"messageId": messageId}
    if chatId:
        params["chatId"] = chatId
    if duration is not None:
        params["duration"] = duration
    body: Dict[str, Any] = {"action": "pin", "params": params}
    return await _post(client, "/api/v1/actions", body)


async def chatlytics_unpin(
    client: ChatlyticsClient,
    *,
    messageId: str,
    chatId: Optional[str] = None,
) -> Dict[str, Any]:
    params: Dict[str, Any] = {"messageId": messageId}
    if chatId:
        params["chatId"] = chatId
    body: Dict[str, Any] = {"action": "unpin", "params": params}
    return await _post(client, "/api/v1/actions", body)


async def chatlytics_read(
    client: ChatlyticsClient,
    *,
    chatId: str,
    limit: int = 10,
) -> Dict[str, Any]:
    body = {
        "action": "readMessages",
        "params": {"chatId": chatId, "limit": int(limit)},
    }
    return rendezvous.clean_history(await _post(client, "/api/v1/actions", body))


async def chatlytics_delete(
    client: ChatlyticsClient,
    *,
    messageId: str,
    chatId: Optional[str] = None,
    forEveryone: bool = False,
) -> Dict[str, Any]:
    params: Dict[str, Any] = {
        "messageId": messageId,
        "forEveryone": bool(forEveryone),
    }
    if chatId:
        params["chatId"] = chatId
    body: Dict[str, Any] = {"action": "delete", "params": params}
    return await _post(client, "/api/v1/actions", body)


async def chatlytics_poll(
    client: ChatlyticsClient,
    *,
    chatId: str,
    question: Optional[str] = None,
    options: list,
    multiple: bool = False,
    name: Optional[str] = None,
) -> Dict[str, Any]:
    """Create a poll through ``POST /api/v1/send`` with ``type: "poll"``.

    Bot tokens are refused on ``/api/v1/actions`` for every send-class action
    (403 ``bot_send_via_dispatch_denied``; omernesh/chatlytics-hermes#43). The
    body is the hub's ``send_poll`` shape (chatlytics.ai ``src/mcp-server.ts``
    send_poll handler): ``poll: {name, options, multipleAnswers}``.
    ``name`` is an alias of ``question``; ``question`` wins when both are set.
    """
    text = question or name
    if not text:
        return {"success": False, "error": "chatlytics_poll needs `question` (or its alias `name`)."}
    return await _post(client, "/api/v1/send", _poll_body(chatId, text, options, multiple))


def _poll_body(chatId: str, text: str, options: Any, multiple: Any) -> Dict[str, Any]:
    """The ``/api/v1/send`` body of a poll: shared by ``chatlytics_poll`` and ``chatlytics_dispatch``."""
    return {
        "chatId": chatId,
        "type": "poll",
        "poll": {
            "name": text,
            "options": list(options) if isinstance(options, (list, tuple)) else options,
            "multipleAnswers": bool(multiple),
        },
    }


# ---------------------------------------------------------------------------
# Handlers -- Media (5) -- wrap HERMES-04 adapter methods.
# ---------------------------------------------------------------------------


def _resolve_resource(*, file: Optional[str] = None, mediaUrl: Optional[str] = None, filePath: Optional[str] = None) -> Any:
    """Pick the resource argument for adapter.send_<media> from tool kwargs.

    ``file`` is the canonical param — a URL or a local path; the adapter
    auto-detects URL vs local-path vs bytes in
    :meth:`ChatlyticsAdapter._resolve_media_file_field`. ``mediaUrl``/``filePath``
    are back-compat aliases. Precedence: file > mediaUrl > filePath.
    Returning ``None`` is a programming error (the schema's ``anyOf``
    enforces presence of at least one); the adapter call then fails with a
    clear error rather than masking the bug.
    """
    if file:
        return file
    if mediaUrl:
        return mediaUrl
    return filePath


async def chatlytics_send_image(
    client: ChatlyticsClient,
    *,
    adapter: Any = None,
    chatId: str,
    file: Optional[str] = None,
    mediaUrl: Optional[str] = None,
    filePath: Optional[str] = None,
    caption: Optional[str] = None,
) -> Dict[str, Any]:
    """Send an image via the Chatlytics gateway.

    HERMES-15 (v3.0 BREAKING — library API; tool surface unchanged):
    dispatches to the unified ``adapter.send_image(chatId, resource,
    ...)`` method. Either ``mediaUrl`` or ``filePath`` is required —
    ``_resolve_resource`` picks one of them and hands it to the
    adapter, which auto-detects URL vs local-path vs bytes in
    :meth:`ChatlyticsAdapter._resolve_media_file_field`.

    Tool surface stays at 21 tools — this is an internal simplification
    only. MCP / Hermes callers see no behavior change.
    """
    if adapter is None:
        return {"success": False, "error": "Media tools require a live adapter; ensure register() ran."}
    # v4.1.5 (telegram-style onboarding): no-credential degraded state.
    if _adapter_lacks_credential(adapter):
        return _no_token_failure()
    resource = _resolve_resource(file=file, mediaUrl=mediaUrl, filePath=filePath)
    if not resource:
        return {"success": False, "error": "A media `file` (an https:// URL or a local path) is required."}
    result = await adapter.send_image(chatId, resource=resource, caption=caption)
    return _media_result_dict(result)


async def chatlytics_send_voice(
    client: ChatlyticsClient,
    *,
    adapter: Any = None,
    chatId: str,
    file: Optional[str] = None,
    mediaUrl: Optional[str] = None,
    filePath: Optional[str] = None,
    caption: Optional[str] = None,
) -> Dict[str, Any]:
    if adapter is None:
        return {"success": False, "error": "Media tools require a live adapter; ensure register() ran."}
    # v4.1.5 (telegram-style onboarding): no-credential degraded state.
    if _adapter_lacks_credential(adapter):
        return _no_token_failure()
    resource = _resolve_resource(file=file, mediaUrl=mediaUrl, filePath=filePath)
    if not resource:
        return {"success": False, "error": "A media `file` (an https:// URL or a local path) is required."}
    result = await adapter.send_voice(chatId, resource=resource, caption=caption)
    return _media_result_dict(result)


async def chatlytics_send_video(
    client: ChatlyticsClient,
    *,
    adapter: Any = None,
    chatId: str,
    file: Optional[str] = None,
    mediaUrl: Optional[str] = None,
    filePath: Optional[str] = None,
    caption: Optional[str] = None,
) -> Dict[str, Any]:
    if adapter is None:
        return {"success": False, "error": "Media tools require a live adapter; ensure register() ran."}
    # v4.1.5 (telegram-style onboarding): no-credential degraded state.
    if _adapter_lacks_credential(adapter):
        return _no_token_failure()
    resource = _resolve_resource(file=file, mediaUrl=mediaUrl, filePath=filePath)
    if not resource:
        return {"success": False, "error": "A media `file` (an https:// URL or a local path) is required."}
    result = await adapter.send_video(chatId, resource=resource, caption=caption)
    return _media_result_dict(result)


async def chatlytics_send_file(
    client: ChatlyticsClient,
    *,
    adapter: Any = None,
    chatId: str,
    file: Optional[str] = None,
    mediaUrl: Optional[str] = None,
    filePath: Optional[str] = None,
    caption: Optional[str] = None,
    filename: Optional[str] = None,
) -> Dict[str, Any]:
    if adapter is None:
        return {"success": False, "error": "Media tools require a live adapter; ensure register() ran."}
    # v4.1.5 (telegram-style onboarding): no-credential degraded state.
    if _adapter_lacks_credential(adapter):
        return _no_token_failure()
    resource = _resolve_resource(file=file, mediaUrl=mediaUrl, filePath=filePath)
    if not resource:
        return {"success": False, "error": "A media `file` (an https:// URL or a local path) is required."}
    result = await adapter.send_document(
        chatId, resource=resource, caption=caption, file_name=filename
    )
    return _media_result_dict(result)


async def chatlytics_send_animation(
    client: ChatlyticsClient,
    *,
    adapter: Any = None,
    chatId: str,
    file: Optional[str] = None,
    mediaUrl: Optional[str] = None,
    filePath: Optional[str] = None,
    caption: Optional[str] = None,
) -> Dict[str, Any]:
    if adapter is None:
        return {"success": False, "error": "Media tools require a live adapter; ensure register() ran."}
    # v4.1.5 (telegram-style onboarding): no-credential degraded state.
    if _adapter_lacks_credential(adapter):
        return _no_token_failure()
    resource = _resolve_resource(file=file, mediaUrl=mediaUrl, filePath=filePath)
    if not resource:
        return {"success": False, "error": "A media `file` (an https:// URL or a local path) is required."}
    result = await adapter.send_animation(chatId, resource=resource, caption=caption)
    return _media_result_dict(result)


# ---------------------------------------------------------------------------
# Handlers -- Directory / search (3)
# ---------------------------------------------------------------------------


async def chatlytics_directory(
    client: ChatlyticsClient,
    *,
    type: Optional[str] = None,  # noqa: A002 -- matches MCP bundle field name
    search: Optional[str] = None,
    limit: Optional[int] = None,
) -> Dict[str, Any]:
    params: Dict[str, Any] = {}
    if type:
        params["type"] = type
    if search:
        params["search"] = search
    if limit is not None:
        params["limit"] = int(limit)
    return await _get(client, "/api/v1/directory", params=params or None)


async def chatlytics_search(
    client: ChatlyticsClient,
    *,
    query: str,
) -> Dict[str, Any]:
    # Bug 3: server cold-cache search can exceed the 30s client default and
    # trip a ReadTimeout. Use the extended read window for THIS call only.
    body = {"action": "search", "params": {"query": query}}
    return await _post(client, "/api/v1/actions", body, timeout=_SEARCH_TIMEOUT)


def _fmt_resolve_candidate(m: Dict[str, Any]) -> str:
    """Render one resolveTarget candidate as a single readable clause."""
    name = m.get("name") or m.get("jid") or "unknown"
    mtype = m.get("type") or "contact"
    ident = m.get("phone") or m.get("jid") or "?"
    confidence = m.get("confidence")
    conf_str = f"{confidence:.2f}" if isinstance(confidence, (int, float)) else "unknown"
    return f"{name} ({mtype}, {ident}, confidence {conf_str})"


def _unwrap_resolve_target_result(payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Unwrap the server's dispatch envelope for the ``resolveTarget`` action.

    Bug (found on the live server, 2026-09-07): the real server's
    ``POST /api/v1/actions`` response for ``resolveTarget`` is NOT the flat
    ``{matches, best, ambiguous, reason, ...}`` shape this module was
    written against. It is a dispatch envelope::

        {"success": true, "session_used": "...",
         "result": {"content": [{"type": "text", "text": "<JSON string>"}],
                     "details": {}}}

    ...where the actual ``ResolveTargetResult`` payload is JSON-encoded
    inside ``result.content[0].text``. Reading ``matches``/``best`` at the
    top level (the pre-fix behavior) silently found nothing and always
    rendered "NO MATCH", even for a query with real candidates.

    No prior unwrap helper existed anywhere in this package or in the
    sibling Claude Code MCP bundle (``chatlytics-mcp.js``) to reuse --
    every existing ``/api/v1/actions`` caller here only reads the
    top-level ``success`` flag, so this is genuinely the first caller
    that needs the payload's structured content.

    Returns the flat matches/best/... dict on success. Tolerates a
    server that already returns the flat shape directly (checked first,
    so this stays forward/backward compatible if the server contract
    changes). Returns ``None`` -- never raises -- when the envelope is
    present but its content can't be parsed as JSON, so a malformed
    response degrades to a diagnostic message instead of a crash.
    """
    if any(k in payload for k in ("matches", "best", "reason")):
        return payload

    result_obj = payload.get("result")
    if not isinstance(result_obj, dict):
        return None
    content = result_obj.get("content")
    if not isinstance(content, list):
        return None

    for item in content:
        if not (isinstance(item, dict) and item.get("type") == "text"):
            continue
        text = item.get("text")
        if not isinstance(text, str):
            continue
        try:
            parsed = json.loads(text)
        except (ValueError, TypeError):
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


def _render_resolve_entity(payload: Dict[str, Any]) -> str:
    """Render a resolveTarget response as an unambiguous string for the LLM.

    Issue #35: the failure mode was an agent treating an unranked list of
    candidates as if the first one were "the" contact. This renderer is
    deliberately conservative:

    - ``best`` non-null (server positively identified one winner) ->
      leads with "Best match: ...".
    - ``best`` null but candidates exist (ambiguous/weak) -> leads with
      "NO single match -- ask the user which one they mean:" and NEVER
      says "Best match" anywhere in the string.
    - no candidates at all (or explicit ``reason == "no_match"``) -> says
      so and points at chatlytics_directory as the fallback.
    - Older server (payload has none of best/ambiguous/reason -- ships
      only ``matches``): only ever derive a best match when there is
      exactly one candidate AND its confidence is >= 0.85. Otherwise the
      list is treated as ambiguous, never guessed.
    """
    matches = payload.get("matches")
    if not isinstance(matches, list):
        matches = []

    has_new_fields = any(k in payload for k in ("best", "ambiguous", "reason"))
    best: Optional[Dict[str, Any]] = payload.get("best") if has_new_fields else None
    reason = payload.get("reason")

    if reason == "no_match" or not matches:
        return (
            "NO MATCH for the query. Try chatlytics_directory with "
            "search=<name or phone fragment> to browse the directory instead."
        )

    if not has_new_fields and len(matches) == 1:
        confidence = matches[0].get("confidence")
        if isinstance(confidence, (int, float)) and confidence >= 0.85:
            best = matches[0]

    if best is not None:
        # Bug (found live, v4.7.2): ``best`` and the matching entry in
        # ``matches`` are DIFFERENT dict objects once the payload has been
        # through json.loads() (the unwrap path), so `m is not best`
        # never excludes anything -- the best match got listed a second
        # time as an "other candidate", reading to an LLM as two distinct
        # people. Exclude by ``jid`` (the stable identity field) instead;
        # fall back to identity only when ``best`` has no jid at all.
        best_jid = best.get("jid")
        if best_jid is not None:
            others = [m for m in matches if m.get("jid") != best_jid]
        else:
            others = [m for m in matches if m is not best]
        lines = [f"Best match: {_fmt_resolve_candidate(best)}."]
        if others:
            lines.append(
                f"{len(others)} other candidate(s): "
                + "; ".join(_fmt_resolve_candidate(m) for m in others[:5])
                + "."
            )
        return " ".join(lines)

    lines = ["NO single match -- ask the user which one they mean:"]
    for i, m in enumerate(matches[:10], start=1):
        lines.append(f"{i}. {_fmt_resolve_candidate(m)}")
    return "\n".join(lines)


async def chatlytics_resolve_entity(
    client: ChatlyticsClient,
    *,
    query: str,
    type: Optional[str] = None,  # noqa: A002 -- matches chatlytics_directory field name
) -> Dict[str, Any]:
    """Resolve a fuzzy name/phone to a WhatsApp entity via the server's
    ``resolveTarget`` action (v4.0+ contract; see docstring on
    :func:`_render_resolve_entity`). Adds a ``message`` field carrying the
    decisive natural-language render on success -- callers should read
    that field rather than re-deriving their own verdict from ``matches``.

    The server wraps the actual payload in a dispatch envelope (see
    :func:`_unwrap_resolve_target_result`); this unwraps it before
    rendering and surfaces the unwrapped fields (``matches``, ``best``,
    ``ambiguous``, ``reason``, ``searchedTypes``, ``query``) at the top
    level of the returned dict alongside ``message``.
    """
    params: Dict[str, Any] = {"query": query}
    if type:
        params["type"] = type
    body = {"action": "resolveTarget", "params": params}
    # Same rationale as chatlytics_search (Bug 3): a fuzzy resolve can hit
    # the same cold-cache search path server-side.
    result = await _post(client, "/api/v1/actions", body, timeout=_SEARCH_TIMEOUT)
    if not result.get("success"):
        return result
    unwrapped = _unwrap_resolve_target_result(result)
    if unwrapped is None:
        result["message"] = (
            "Could not read the server's resolveTarget response (unexpected "
            "shape). Try chatlytics_directory with search=<name or phone "
            "fragment> instead."
        )
        return result
    for key in ("matches", "best", "ambiguous", "reason", "searchedTypes", "query"):
        if key in unwrapped:
            result[key] = unwrapped[key]
    result["message"] = _render_resolve_entity(unwrapped)
    return result


async def chatlytics_actions(client: ChatlyticsClient) -> Dict[str, Any]:
    """List the Chatlytics action catalog."""
    return await _get(client, "/api/v1/actions")


# ---------------------------------------------------------------------------
# Handlers -- Sessions / health (3)
# ---------------------------------------------------------------------------


async def chatlytics_health(client: ChatlyticsClient, *, adapter: Any = None) -> Dict[str, Any]:
    result = await _get(client, "/health")
    # v5.0.0 (bot stream): report which inbound transport each served bot is
    # on (stream / stopped) — fingerprints only, never tokens.
    status = getattr(adapter, "inbound_status", None)
    if callable(status) and isinstance(result, dict):
        try:
            result["inbound"] = status()
        except Exception:  # noqa: BLE001 -- status must never break health
            pass
    return result


async def chatlytics_login(client: ChatlyticsClient) -> Dict[str, Any]:
    """Validate API key + webhook registration via /health.

    HERMES-10 (05-LOW-03 + PR-LOW-03): aligns with the Claude Code MCP
    bundle's semantics (``chatlytics-mcp.js`` :240-303).

    Behavior:

    - When ``/health`` itself fails (transport error or non-200): pass
      through the failure dict returned by :func:`_get` (already
      populated with ``success=False`` + ``error``).
    - When ``/health`` returns 200 but ``webhook_registered`` is not
      literally ``True``: return ``success=False`` with an error message
      indicating the webhook is unregistered. WhatsApp inbound is
      effectively down even though the gateway responds, so a "login
      OK" return would mislead the operator.
    - When ``/health`` returns 200 AND ``webhook_registered`` is
      ``True``: return ``success=True`` with ``webhook_registered`` and
      ``sessions`` (derived count) populated.

    ``sessions`` derivation matches the MCP bundle:

    - ``list`` payload -> ``len(list)``
    - ``int`` payload -> ``int``
    - anything else (missing, ``None``, string) -> ``"unknown"``
    """
    result = await _get(client, "/health")
    if not result.get("success"):
        # Transport error or non-200 -- _get already populated success=False.
        return result

    webhook_value = result.get("webhook_registered")
    webhook_ok = webhook_value is True

    sessions = result.get("sessions")
    # LOW-01 fix (10-REVIEW): ``bool`` is a subclass of ``int`` in
    # Python, so a bare ``isinstance(sessions, int)`` matches True/False
    # too. The MCP bundle's ``typeof === "number"`` does NOT match JS
    # booleans, so without the explicit bool exclusion this branch
    # would diverge from the reference implementation under a
    # degenerate ``{"sessions": true}`` response.
    if isinstance(sessions, list):
        session_count: Any = len(sessions)
    elif isinstance(sessions, int) and not isinstance(sessions, bool):
        session_count = sessions
    else:
        session_count = "unknown"

    raw_response = {k: v for k, v in result.items() if k != "success"}

    if not webhook_ok:
        # MCP-aligned: gateway reachable but webhook unregistered ->
        # surface as a clear failure so operators do not think the
        # plugin is healthy when inbound is silently dropped.
        return {
            "success": False,
            "error": (
                f"webhook_registered is not true (got {webhook_value!r}); "
                "WhatsApp inbound may be down"
            ),
            "webhook_registered": webhook_value,
            "sessions": session_count,
            "raw_response": raw_response,
        }

    return {
        "success": True,
        "webhook_registered": True,
        "sessions": session_count,
        "raw_response": raw_response,
    }


# chatlytics.ai SEND_CLASS_ALTERNATIVE (src/bot-action-authz.ts): the send-class verbs the hub refuses on
# /api/v1/actions for a bot token, and the /api/v1/send ``type`` that carries each. The verbs /send can't
# carry (SEND_CLASS_NO_ROUTE: sendMulti, sendList, sendButtonsReply, the status verbs) are
# not here: they still go to /api/v1/actions, where a bot gets the hub's 403 and the operator key runs them.
_DISPATCH_SEND_TYPES: Dict[str, str] = {
    "send": "text",
    "reply": "text",
    "poll": "poll",
    "sendPoll": "poll",
    "sendImage": "image",
    "sendVideo": "video",
    "sendFile": "file",
    "sendVoice": "voice",
    "sendPollVote": "poll_vote",
    "sendLocation": "location",
    "sendContactVcard": "vcard",
    "sendEvent": "event",
    "sendLinkPreview": "link_preview",
}

# The action's own keys for its media, as the hub's channel.ts reads them (sendImage: image|url|file, ...).
_DISPATCH_MEDIA_KEYS: Dict[str, Tuple[str, ...]] = {
    "image": ("image", "url", "file"),
    "video": ("video", "url", "file"),
    "file": ("file", "url"),
    "voice": ("voice", "file", "url"),
}

# The /send fields each rich type reads (chatlytics.ai src/proxy-send-rich-types.ts). They are the
# action's own parameter names, so they pass as they are.
_DISPATCH_RICH_FIELDS: Dict[str, Tuple[str, ...]] = {
    "location": ("latitude", "longitude", "title", "name"),
    "vcard": ("contacts", "fullName", "phoneNumber", "organization"),
    "event": ("name", "startTime", "endTime", "description", "location", "extraGuestsAllowed"),
    "link_preview": ("url", "title", "description", "text"),
    "poll_vote": ("votes", "vote"),
}


def _first_str(params: Dict[str, Any], *keys: str) -> Optional[str]:
    for key in keys:
        value = params.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return None


def _id_chat(message_id: Optional[str]) -> Optional[str]:
    named = read_scope.message_id_chats({"messageId": message_id}) if message_id else []
    return named[0] if named else None


async def _dispatch_send(client: ChatlyticsClient, action: str, params: Dict[str, Any]) -> Dict[str, Any]:
    """A send-class ``chatlytics_dispatch`` verb, posted to ``/api/v1/send`` like ``chatlytics_send``.

    DO NOT send it to ``/api/v1/actions``: the hub refuses it for a bot token, and a bot's send has to
    pass the pairing and session checks of /send. DO NOT copy ``params`` into the body wholesale: only
    the fields the type reads go in. A ``session`` from the model would make ``_name_outbound_session``
    keep it on an ordinary turn, and the hub honours a session on a live reply route, so an ordinary turn
    could write from the owner's number; and a ``messageId`` would be read as the chat the send is for.
    ``_post`` names the account and refuses on a summon exactly as for ``chatlytics_send``.
    """
    send_type = _DISPATCH_SEND_TYPES[action]
    if action == "send" and isinstance(params.get("contacts"), list):
        send_type = "vcard"  # The hub's `send` action sent a contacts array as vCards (channel.ts).
    # `target` inside parameters is the same as the top-level one: it only ever becomes the chatId, and
    # the chatId is what _post routes on.
    chat = _first_str(params, "chatId", "to", "target")
    # The hub's precedence for the quoted message: reply_to, then replyToId, then replyTo.
    reply_to = _first_str(params, "reply_to", "replyToId", "replyTo")

    if action == "reply":
        reply_to = _first_str(params, "messageId") or reply_to
        if not reply_to:
            return {"success": False, "error": "reply needs messageId, the message to quote. Nothing was sent."}
        chat = chat or _id_chat(reply_to)
    poll_id: Optional[str] = None
    if send_type == "poll_vote":
        poll_id = _first_str(params, "pollMessageId", "messageId")
        named = _id_chat(poll_id)
        if chat and named and not _same_chat(read_scope.strip_target_prefix(chat), named):
            # The vote would answer a poll of another chat, from whichever account this chat is sent on.
            return {"success": False, "error": "chatId is not the chat this poll's message id names. Nothing was sent."}
        chat = chat or named
    if not chat:
        return {"success": False, "error": f"{action} needs chatId (or target). Nothing was sent."}
    if send_type == "poll_vote":
        # DO NOT REMOVE. A vote is the voter's: on a summon, a vote in the summoned chat would be cast
        # as the OWNER, from the owner's number. Refused there, as main's refuse_off_route_action did
        # for the sendPollVote action; a vote in another chat stays on the bot's number.
        try:
            read_scope.refuse_off_route_action({"chatId": chat, "messageId": poll_id})
        except read_scope.SummonSendRefused as exc:
            read_scope.log_send_refused(exc, chat, read_scope.current_turn_key())
            return {"success": False, "error": exc.error}
    if send_type == "link_preview" and params.get("image") is not None:
        return {
            "success": False,
            "error": (
                "sendLinkPreview can't carry an image through /api/v1/send: the preview image would be fetched "
                "from a URL the model gave. Send it without image. Nothing was sent."
            ),
        }

    if send_type == "text":
        text = params.get("text")
        if not isinstance(text, str):
            text = params.get("message")  # The hub's `send` action took `message` as the text.
        return await chatlytics_send(client, chatId=chat, text=text if isinstance(text, str) else "", replyTo=reply_to)
    if send_type == "poll":
        question = _first_str(params, "name", "question")
        if not question:
            return {"success": False, "error": f"{action} needs name (the question). Nothing was sent."}
        multiple = next(
            (params[k] for k in ("multipleAnswers", "allowMultiple", "multiple") if params.get(k) is not None), False
        )
        body = _poll_body(chat, question, params.get("options"), multiple is True)
    elif send_type in _DISPATCH_MEDIA_KEYS:
        body = {"chatId": chat, "type": send_type}
        filename = _first_str(params, "filename", "fileName")
        media = next((params[k] for k in _DISPATCH_MEDIA_KEYS[send_type] if params.get(k)), None)
        if isinstance(media, dict):
            body["file"] = {**media, **({"filename": filename} if filename and "filename" not in media else {})}
        elif isinstance(media, str) and media.startswith(("http://", "https://")):
            body["file"] = _url_file_field(media, filename)
        else:
            return {
                "success": False,
                "error": (
                    f"{action} needs an http(s) URL of the media in `file`. Nothing was sent. For a local file "
                    "use chatlytics_send_image / chatlytics_send_video / chatlytics_send_voice / chatlytics_send_file."
                ),
            }
        caption = _first_str(params, "caption", "text")
        if caption:
            body["caption"] = caption
    else:
        body = {"chatId": chat, "type": send_type}
        body.update({k: params[k] for k in _DISPATCH_RICH_FIELDS[send_type] if k in params})
        if poll_id:
            body["pollMessageId"] = poll_id
    if reply_to and send_type != "poll_vote":
        body["reply_to"] = reply_to
    return await _post(client, "/api/v1/send", body)


async def chatlytics_dispatch(
    client: ChatlyticsClient,
    *,
    action: str,
    target: Optional[str] = None,
    parameters: Optional[Dict[str, Any]] = None,
    session: Optional[str] = None,
) -> Dict[str, Any]:
    # Hub /api/v1/actions is .strict(): a top-level `target` is UNKNOWN_FIELD.
    # Carry it inside params as `chatId` -- send-path actions read only
    # chatId/to, and getGroup/getContact/react also fall back to chatId.
    # Caller-supplied params win (an explicit chatId is never clobbered).
    merged: Dict[str, Any] = {}
    if target is not None:
        merged["chatId"] = target
    if parameters is not None:
        merged.update(parameters)
    if action == "edit":
        # chatlytics.ai#1102: the hub refuses the `edit` action for a bubble sent from another
        # session; an edit goes through /send's `edit_message_id`. Same call as chatlytics_edit.
        return await chatlytics_edit(
            client,
            messageId=str(merged.get("messageId") or ""),
            text=str(merged.get("text") if merged.get("text") is not None else ""),
            chatId=merged.get("chatId") or None,
        )
    if action == "forwardMessage":
        to, message_id = _first_str(merged, "chatId", "to", "target"), _first_str(merged, "messageId")
        if not to:
            return {"success": False, "error": "forwardMessage needs chatId (or target), the chat to forward to. Nothing was sent."}
        return await chatlytics_forward_message(client, chatId=to, messageId=message_id or "")
    if action in _DISPATCH_SEND_TYPES:
        # chatlytics-hermes#45: the hub refuses every send-class verb on /api/v1/actions for a bot token
        # (403 bot_send_via_dispatch_denied). Each one that /api/v1/send carries goes there instead.
        return await _dispatch_send(client, action, merged)
    body: Dict[str, Any] = {"action": action}
    if merged:
        body["params"] = merged
    if session is not None:
        body["session"] = session
    result = await _post(client, "/api/v1/actions", body)
    return rendezvous.clean_history(result) if action == "readMessages" else result


# ---------------------------------------------------------------------------
# Tool-layer wrapper for adapter.get_chat_info (HERMES-13)
# ---------------------------------------------------------------------------
#
# Not registered in the TOOLS tuple — scope-locked at 21 tools for HERMES-13;
# only the SEMANTICS of get_chat_info break in this phase, not the tool count.
# Exposed as a module-level coroutine so in-plugin callers and tests can use
# the canonical {"success": bool, ...} shape with the v3.0 ``_error`` machine
# code. A future v3.1 minor MAY add this wrapper to TOOLS if the operator
# decides the tool surface needs an explicit get_chat_info entry.


async def chatlytics_get_chat_info(
    client: ChatlyticsClient,
    *,
    adapter: Any = None,
    chatId: str,
) -> Dict[str, Any]:
    """Tool-layer wrapper for :meth:`ChatlyticsAdapter.get_chat_info`.

    Translates the new v3.0 three-way adapter contract
    (``dict | None | raises ChatlyticsLookupError``) into the canonical
    tool-shape:

    - ``{"success": True,  "chat": {...}}``    — chat found
    - ``{"success": True,  "chat": None}``     — legitimate empty
    - ``{"success": False, "error": "...",     — any error
       "_error": "<code>"}``                     code per ChatlyticsLookupError

    Codes (lowercase snake_case): ``transport_error``, ``auth_error``,
    ``server_error``, ``validation_error``, ``unknown_error``.

    ``client`` is accepted for signature parity with the other handlers
    in this module (the adapter-level lookup uses ``adapter.client``
    internally; the parameter is unused here but keeps the call shape
    uniform).
    """
    # Local import keeps the module-load dependency direction consistent
    # with the existing pattern (tools.py already imports the lower-level
    # helper _coerce_success_payload from adapter at module top).
    from .adapter import ChatlyticsLookupError

    if adapter is None:
        return {
            "success": False,
            "error": "chatlytics_get_chat_info requires a live adapter",
            "_error": "unknown_error",
        }
    # v4.1.5 (telegram-style onboarding): no-credential degraded state.
    if _adapter_lacks_credential(adapter):
        return _no_token_failure()
    try:
        chat = await adapter.get_chat_info(chatId)
    except ChatlyticsLookupError as exc:
        return {
            "success": False,
            "error": exc.message,
            "_error": exc.code,
        }
    return {"success": True, "chat": chat}


# ---------------------------------------------------------------------------
# Handlers -- Access / gates (2) (#17)
# ---------------------------------------------------------------------------

_JID_RE = re.compile(_JID_PATTERN)
_PHONE_RE = re.compile(r"^\+?\d[\d\s\-().]{4,}$")


async def _resolve_target_jid(
    client: ChatlyticsClient, target: str, entity_type: Optional[str] = None
) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
    """Name / phone / JID -> JID, mirroring the server tool's resolver.

    A JID or phone number passes through (the REST route canonicalises it); a
    name goes through ``resolveTarget`` and is refused when ambiguous.
    Returns ``(jid, None)`` or ``(None, failure_dict)``.
    """
    target = target.strip()
    if _JID_RE.match(target) or _PHONE_RE.match(target):
        return target, None
    params: Dict[str, Any] = {"query": target}
    if entity_type:
        params["type"] = entity_type
    res = await _post(
        client,
        "/api/v1/actions",
        {"action": "resolveTarget", "params": params},
        timeout=_SEARCH_TIMEOUT,
    )
    if not res.get("success"):
        return None, res
    unwrapped = _unwrap_resolve_target_result(res)
    best = unwrapped.get("best") if isinstance(unwrapped, dict) else None
    jid = best.get("jid") if isinstance(best, dict) else None
    if isinstance(jid, str) and jid:
        return jid, None
    reason = (
        _render_resolve_entity(unwrapped)
        if isinstance(unwrapped, dict)
        else "unexpected resolveTarget response"
    )
    return None, {
        "success": False,
        "error": f"Could not resolve '{target}' to exactly one chat (ambiguous or no match). {reason}",
    }


async def chatlytics_access(
    client: ChatlyticsClient,
    *,
    action: str,
    target: Optional[str] = None,
    scope: Optional[str] = None,
    hours: Optional[int] = None,
    permanent: Optional[bool] = None,
    session: Optional[str] = None,
    add: Optional[List[str]] = None,
    remove: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Own access grants + session group allow-list (bot bearer)."""
    grants = "/api/v1/bot/me/access-grants"
    groups = "/api/v1/bot/me/allowed-groups"
    if action == "list_grants":
        return await _get(client, grants)
    if action in ("grant", "revoke"):
        if not target:
            return {"success": False, "error": f"chatlytics_access {action} needs target (a name, phone or JID)"}
        jid, failure = await _resolve_target_jid(client, target)
        if failure is not None:
            return failure
        assert jid is not None
        eff_scope = scope or ("group" if jid.endswith("@g.us") else "dm")
        if action == "revoke":
            return await _request(client, "DELETE", grants, params={"jid": jid, "scope": eff_scope})
        if permanent is True and hours is not None:
            return {"success": False, "error": "chatlytics_access grant: pass hours OR permanent:true, not both"}
        body: Dict[str, Any] = {"jid": jid, "scope": eff_scope}
        if permanent is True:
            body["expires_at"] = None
        elif hours is not None:
            body["hours"] = int(hours)
        return await _post(client, grants, body)
    if action == "get_allowed_groups":
        return await _get(client, groups, params={"session": session} if session else None)
    if action == "edit_allowed_groups":
        if not add and not remove:
            return {"success": False, "error": "chatlytics_access edit_allowed_groups needs add and/or remove"}
        patch: Dict[str, Any] = {}
        if session is not None:
            patch["session"] = session
            # Names resolve against the bot's own account only; for an explicit
            # session they could miss or hit the wrong group, so require JIDs.
            bare = [n for n in (add or []) + (remove or []) if not _JID_RE.match(n.strip())]
            if bare:
                return {
                    "success": False,
                    "error": (
                        "chatlytics_access edit_allowed_groups with session needs ...@g.us group JIDs, "
                        f"not names (got: {', '.join(bare)}). Names only resolve for the bot's own session."
                    ),
                }
        for key, names in (("add", add), ("remove", remove)):
            if not names:
                continue
            jids: List[str] = []
            for name in names:
                if _JID_RE.match(name.strip()):
                    jids.append(name.strip())
                    continue
                jid, failure = await _resolve_target_jid(client, name, "group")
                if failure is not None:
                    return failure
                assert jid is not None
                jids.append(jid)
            patch[key] = jids
        return await _request(client, "PATCH", groups, body=patch)
    return {"success": False, "error": f"chatlytics_access: unknown action '{action}'"}


async def chatlytics_gates(
    client: ChatlyticsClient,
    *,
    action: str,
    enabled: Optional[bool] = None,
    start: Optional[str] = None,
    end: Optional[str] = None,
    timezone: Any = ...,
    jitterMinutes: Any = ...,
    reset: Optional[bool] = None,
) -> Dict[str, Any]:
    """This bot's own quiet-hours gate (bot bearer)."""
    path = "/api/v1/bot/me/quiet-hours"
    if action == "get_quiet_hours":
        return await _get(client, path)
    if action == "set_quiet_hours":
        change: Dict[str, Any] = {}
        if enabled is not None:
            change["enabled"] = enabled
        if start is not None:
            change["start"] = start
        if end is not None:
            change["end"] = end
        # ``...`` = not supplied; an explicit None is meaningful (null).
        if timezone is not ...:
            change["timezone"] = timezone
        if jitterMinutes is not ...:
            change["jitterMinutes"] = jitterMinutes
        if reset is True:
            change["reset"] = True
        return await _request(client, "PUT", path, body=change)
    return {"success": False, "error": f"chatlytics_gates: unknown action '{action}'"}


# ---------------------------------------------------------------------------
# TOOLS registry -- iterated by chatlytics_hermes.adapter.register()
# ---------------------------------------------------------------------------


TOOLS: Tuple[Tuple[str, Dict[str, Any], Handler], ...] = (
    # Messaging (11)
    ("chatlytics_send",         SEND_SCHEMA,         chatlytics_send),
    ("chatlytics_reply",        REPLY_SCHEMA,        chatlytics_reply),
    ("chatlytics_react",        REACT_SCHEMA,        chatlytics_react),
    ("chatlytics_edit",         EDIT_SCHEMA,         chatlytics_edit),
    ("chatlytics_forward_message", FORWARD_MESSAGE_SCHEMA, chatlytics_forward_message),
    ("chatlytics_unsend",       UNSEND_SCHEMA,       chatlytics_unsend),
    ("chatlytics_pin",          PIN_SCHEMA,          chatlytics_pin),
    ("chatlytics_unpin",        UNPIN_SCHEMA,        chatlytics_unpin),
    ("chatlytics_read",         READ_SCHEMA,         chatlytics_read),
    ("chatlytics_delete",       DELETE_SCHEMA,       chatlytics_delete),
    ("chatlytics_poll",         POLL_SCHEMA,         chatlytics_poll),
    # Media (5) -- wrap HERMES-04 adapter methods (handler accepts adapter kwarg)
    ("chatlytics_send_image",      SEND_IMAGE_SCHEMA,      chatlytics_send_image),
    ("chatlytics_send_voice",      SEND_VOICE_SCHEMA,      chatlytics_send_voice),
    ("chatlytics_send_video",      SEND_VIDEO_SCHEMA,      chatlytics_send_video),
    ("chatlytics_send_file",       SEND_FILE_SCHEMA,       chatlytics_send_file),
    ("chatlytics_send_animation",  SEND_ANIMATION_SCHEMA,  chatlytics_send_animation),
    # Directory / search (4) -- resolve_entity listed first: it is the
    # preferred entry point for "find a contact" (issue #35).
    ("chatlytics_resolve_entity", RESOLVE_ENTITY_SCHEMA, chatlytics_resolve_entity),
    ("chatlytics_directory",    DIRECTORY_SCHEMA,    chatlytics_directory),
    ("chatlytics_search",       SEARCH_SCHEMA,       chatlytics_search),
    ("chatlytics_actions",      ACTIONS_SCHEMA,      chatlytics_actions),
    # Sessions / health (3)
    ("chatlytics_health",       HEALTH_SCHEMA,       chatlytics_health),
    ("chatlytics_login",        LOGIN_SCHEMA,        chatlytics_login),
    ("chatlytics_dispatch",     DISPATCH_SCHEMA,     chatlytics_dispatch),
    # Access / gates (2) -- mirror the server MCP tools (#17)
    ("chatlytics_access",       ACCESS_SCHEMA,       chatlytics_access),
    ("chatlytics_gates",        GATES_SCHEMA,        chatlytics_gates),
)

# Locked count -- bumped 21 -> 22 in v4.7.0 for chatlytics_resolve_entity
# (issue #35), then 22 -> 24 in v5.1.0 for chatlytics_access / _gates
# (issue #17), then 24 -> 25 in v5.9.1 for chatlytics_forward_message
# (issue #139). The registration test fails loudly if this drifts --
# adding tools is a design decision, not a typo.
assert len(TOOLS) == 25, (
    f"Chatlytics tool surface drift: expected 25 tools, got {len(TOOLS)}"
)


def handler_takes_adapter(handler: Handler) -> bool:
    """Return True when ``handler`` accepts an ``adapter`` keyword.

    Used by the register-time wrapper in :mod:`chatlytics_hermes.adapter`
    to decide whether to inject the live adapter instance alongside the
    httpx client.  Cached via ``inspect.signature`` introspection so the
    wrapper does not pay the cost on every call.
    """
    try:
        sig = inspect.signature(handler)
    except (TypeError, ValueError):
        return False
    return "adapter" in sig.parameters
