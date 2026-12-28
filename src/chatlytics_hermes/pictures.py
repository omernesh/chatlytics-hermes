"""A picture, video or document in a message reaches the agent as a local file, not as an address it can't open.

The server's envelope names one as ``[media] mime=... url=<its own>/api/v1/bot/media/<message id>``.
That address needs the bot's token. The host's ``vision_analyze`` fetches it without one and gets a 401, and
the token must never go to the model. So the plugin fetches the file itself and puts it on the event, as
hermes-agent's own platform adapters do.

Voice notes and other audio are left out. DO NOT add them as they are: hermes-agent transcribes audio on an event
and, by default (``stt.echo_transcripts``), posts the transcript in the chat, where everyone reads it. The plugin
can't switch that off for its own chats only.
"""

from __future__ import annotations

import asyncio
import logging
import mimetypes
import re
import time
from typing import Any, Dict, Mapping, Optional, Tuple
from urllib.parse import quote

logger = logging.getLogger("chatlytics_hermes.pictures")

# The stream reads one envelope at a time, so a file holds up the bot's next messages. DO NOT raise this: a
# message without its file is better than a bot that is late for everyone.
BUDGET_S = 3.0
_RETRY_AFTER_S = 0.5
# After one file took too long, this bot's next ones of that kind aren't tried for a while, or a slow server would
# cost BUDGET_S for each picture of an album.
PAUSE_S = 30.0
# And however fast or slow they are, all files together hold up one bot this long in any PAUSE_S.
HOLD_S = 6.0
MAX_BYTES = 25 * 1024 * 1024
# The envelope's media_type, and what the agent is told it is.
_NOUN = {"image": "picture", "video": "video", "document": "file"}
_EXT = {"image/jpeg": ".jpg", "image/jpg": ".jpg", "image/png": ".png", "image/webp": ".webp", "image/gif": ".gif"}
# The server's codes (chatlytics.ai src/bot-media-routes.ts), in words the agent can pass on.
_WHY = {
    404: "the server no longer has it",
    410: "it has expired on WhatsApp",
    422: "the server is set not to download it",
}
_LATER = "the server could not deliver it"


class _NoFile(Exception):
    """``str()`` says why, for the agent and the log. Never put an address, an id or a body in it."""


def _media_path(message_id: str) -> str:
    # The server's own encodeURIComponent, so the address in the text can be found again.
    return "/api/v1/bot/media/" + quote(message_id, safe="!'()*~")


async def _fetch(client: Any, message_id: str) -> Tuple[bytes, str]:
    """The file's bytes and type. One more try after a failure that may pass."""
    from .client import BodyTooLarge

    problem = _LATER
    for attempt in range(2):
        if attempt:
            await asyncio.sleep(_RETRY_AFTER_S)
        try:
            status, content_type, data = await client.get_limited(_media_path(message_id), max_bytes=MAX_BYTES)
        except BodyTooLarge:
            raise _NoFile("it is too large") from None
        except Exception as exc:  # noqa: BLE001 -- any transport failure; its text may hold the address
            logger.debug("media: download raised %s", type(exc).__name__)
            continue
        if status == 200:
            mime = content_type.partition(";")[0].strip().lower()
            return data, mime or "application/octet-stream"
        if status != 429 and status < 500:
            raise _NoFile(_WHY.get(status, f"the server refused it, HTTP {status}"))
        problem = f"{_LATER}, HTTP {status}"
    raise _NoFile(problem)


async def _to_file(client: Any, message_id: str, kind: str) -> Tuple[str, str]:
    # The host's own folders: the only ones its sandboxed tools may read, and the host cleans them up.
    from gateway.platforms.base import cache_document_from_bytes, cache_image_from_bytes, cache_video_from_bytes

    data, mime = await _fetch(client, message_id)
    if mime.startswith("audio/"):
        raise _NoFile("audio is not opened automatically")  # sent as a document; see the top of this file
    if kind == "video" and mime.startswith("video/"):
        return await asyncio.to_thread(cache_video_from_bytes, data, mimetypes.guess_extension(mime) or ".mp4"), mime
    if kind == "document":
        if mime.startswith("image/"):
            # By its type this goes to the model as a picture, and a provider can refuse the whole turn over one
            # it can't read. The type is the sender's word, so the host's own check of the bytes decides.
            try:
                return await asyncio.to_thread(cache_image_from_bytes, data, _EXT.get(mime, ".jpg")), mime
            except ValueError:
                mime = "application/octet-stream"  # an SVG or junk: a file the agent is told about
        # The server doesn't say the file's name.
        name = "document" + (mimetypes.guess_extension(mime) or ".bin")
        return await asyncio.to_thread(cache_document_from_bytes, data, name), mime
    if kind != "image" or not mime.startswith("image/"):
        raise _NoFile(f"the server sent something that is not a {_NOUN[kind]}")
    try:
        path = await asyncio.to_thread(cache_image_from_bytes, data, _EXT.get(mime, ".jpg"))
    except ValueError:
        raise _NoFile("the file is not a picture that can be opened") from None
    return path, mime


def is_file(env: Mapping[str, Any]) -> bool:
    return bool(env.get("has_media")) and env.get("media_type") in _NOUN and bool(_message_id(env))


# What the plugin leaves alone, and what the agent is told instead of an address that it can't open.
_UNOPENED = {
    "audio": "(the voice note or audio itself can't be opened here)",
    "sticker": "(the sticker itself can't be opened here)",
}


def is_unopened(env: Mapping[str, Any]) -> bool:
    return bool(env.get("has_media")) and env.get("media_type") in _UNOPENED


def say_unopened(event: Any, env: Mapping[str, Any]) -> Any:
    """``event`` with that note in place of the address. DO NOT say more: an addon may have written the text out."""
    note, text = _UNOPENED[str(env.get("media_type"))], getattr(event, "text", "") or ""
    mid = _message_id(env)
    if mid is not None:
        text = _address(mid).sub(lambda _m: " " + note, text)
    event.text = text if text.strip() else note
    return event


def _address(message_id: str) -> "re.Pattern[str]":
    return re.compile(r" ?\burl=https?://[^\s/]+" + re.escape(_media_path(message_id)) + r"(?!\S)")


def _host_names_files() -> bool:
    """Does the host tell the agent where a video or a document is? 0.14 does so only for its own message types."""
    try:
        from gateway import run
    except Exception:  # noqa: BLE001 -- no host here
        return False
    return hasattr(run, "_event_media_is_video")


def _message_id(env: Mapping[str, Any]) -> Optional[str]:
    mid = env.get("message_id")
    return mid if isinstance(mid, str) and mid else None


async def _unless_cut(loading: Any, cut: "Optional[asyncio.Future[None]]") -> Any:
    """The result of ``loading``, or :class:`_NoFile` as soon as ``cut`` is done."""
    if cut is None:
        return await loading
    task = asyncio.ensure_future(loading)
    try:
        await asyncio.wait({task, cut}, return_when=asyncio.FIRST_COMPLETED)
        if not task.done():
            raise _NoFile("a command came first")
        return task.result()
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def attach_file(
    event: Any, env: Mapping[str, Any], client: Any, *, cut: "Optional[asyncio.Future[None]]" = None,
) -> Any:
    """``event`` with the file of ``env`` on this machine, and without the address in its text.

    DO NOT take the address from the text: a sender can type one there. The id comes from the envelope, and
    the client only talks to the bot's own server. DO NOT call this for an unsigned webhook, whose id is
    whatever the poster wrote. If the file can't be had, the turn runs anyway and its text says why.
    ``cut`` ends the download early (see lane.py). Never raises, except when it is cancelled.
    """
    mid = _message_id(env)
    kind = str(env.get("media_type"))
    if client is None or mid is None or kind not in _NOUN:
        return event
    began = time.monotonic()
    path = mime = None
    try:
        if began < client.media_paused_until.get(kind, 0.0):
            raise _NoFile("the server is too slow right now")
        left = HOLD_S - sum(took for ended, took in client.media_held if began - ended < PAUSE_S)
        if left <= 0:
            raise _NoFile("too many files came at once, or the server is slow")
        try:
            path, mime = await _unless_cut(asyncio.wait_for(_to_file(client, mid, kind), min(BUDGET_S, left)), cut)
        finally:
            ended = time.monotonic()
            client.media_held = [h for h in client.media_held if ended - h[0] < PAUSE_S] + [(ended, ended - began)]
        why = ""
    except asyncio.TimeoutError:
        client.media_paused_until[kind] = time.monotonic() + PAUSE_S
        why = "it took too long to load"
    except _NoFile as exc:
        why = str(exc)
    except Exception as exc:  # noqa: BLE001 -- a full disk or host drift must not cost the message
        logger.warning("media: could not be stored: %s", type(exc).__name__)
        why = "it could not be stored"
    address = _address(mid)
    text = getattr(event, "text", "") or ""
    if path is not None:
        logger.info("media: %s loaded in %.1f s", _NOUN[kind], time.monotonic() - began)
        where = "" if kind == "image" or _host_names_files() else f" saved at: {path}"
        changes: Dict[str, Any] = {
            "text": address.sub(lambda _m: where, text),
            "media_urls": [*(getattr(event, "media_urls", None) or []), path],
            "media_types": [*(getattr(event, "media_types", None) or []), mime],
        }
    else:
        logger.warning("media: %s not loaded, the agent is told so: %s", _NOUN[kind], why)
        note = f"(this {_NOUN[kind]} could not be loaded: {why})"
        new, found = address.subn(lambda _m: " " + note, text)
        changes = {"text": new if found else (f"{text}\n{note}" if text else note)}
    for name, value in changes.items():
        setattr(event, name, value)
    return event
