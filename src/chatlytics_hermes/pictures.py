"""A picture in a message reaches the agent as a local file, not as an address it can't open.

The server's envelope names a picture as ``[image] mime=... url=<its own>/api/v1/bot/media/<message id>``.
That address needs the bot's token. The host's ``vision_analyze`` fetches it without one and gets a 401, and
the token must never go to the model. So the plugin fetches the picture itself and puts the file on the
event, as hermes-agent's own platform adapters do.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any, Mapping, Optional, Tuple
from urllib.parse import quote

logger = logging.getLogger("chatlytics_hermes.pictures")

# The stream reads one envelope at a time, so a picture holds up the bot's next messages. DO NOT raise this: a
# message without its picture is better than a bot that is late for everyone.
BUDGET_S = 3.0
_RETRY_AFTER_S = 0.5
# After one picture took too long, this bot's next ones aren't tried for a while, or a slow server would cost
# BUDGET_S for each picture of an album.
PAUSE_S = 30.0
MAX_BYTES = 25 * 1024 * 1024
_EXT = {"image/jpeg": ".jpg", "image/jpg": ".jpg", "image/png": ".png", "image/webp": ".webp", "image/gif": ".gif"}
# The server's codes (chatlytics.ai src/bot-media-routes.ts), in words the agent can pass on.
_WHY = {
    404: "the server no longer has it",
    410: "it has expired on WhatsApp",
    422: "the server is set not to download pictures",
}
_LATER = "the server could not deliver it"


class _NoPicture(Exception):
    """``str()`` says why, for the agent and the log. Never put an address, an id or a body in it."""


def _media_path(message_id: str) -> str:
    # The server's own encodeURIComponent, so the address in the text can be found again.
    return "/api/v1/bot/media/" + quote(message_id, safe="!'()*~")


async def _fetch(client: Any, message_id: str) -> Tuple[bytes, str]:
    """The picture's bytes and type. One more try after a failure that may pass."""
    from .client import BodyTooLarge

    problem = _LATER
    for attempt in range(2):
        if attempt:
            await asyncio.sleep(_RETRY_AFTER_S)
        try:
            status, content_type, data = await client.get_limited(_media_path(message_id), max_bytes=MAX_BYTES)
        except BodyTooLarge:
            raise _NoPicture("it is too large") from None
        except Exception as exc:  # noqa: BLE001 -- any transport failure; its text may hold the address
            logger.debug("picture: download raised %s", type(exc).__name__)
            continue
        if status == 200:
            mime = content_type.partition(";")[0].strip().lower()
            if not mime.startswith("image/"):
                raise _NoPicture("the server sent something that is not a picture")
            return data, mime
        if status != 429 and status < 500:
            raise _NoPicture(_WHY.get(status, f"the server refused it, HTTP {status}"))
        problem = f"{_LATER}, HTTP {status}"
    raise _NoPicture(problem)


async def _to_file(client: Any, message_id: str) -> Tuple[str, str]:
    from gateway.platforms.base import cache_image_from_bytes

    data, mime = await _fetch(client, message_id)
    try:
        # The host's own picture folder: the only one its sandboxed tools may read, and the host cleans it up.
        path = await asyncio.to_thread(cache_image_from_bytes, data, _EXT.get(mime, ".jpg"))
    except ValueError:
        raise _NoPicture("the file is not a picture that can be opened") from None
    return path, mime


def is_picture(env: Mapping[str, Any]) -> bool:
    return bool(env.get("has_media")) and env.get("media_type") == "image" and bool(_message_id(env))


def _message_id(env: Mapping[str, Any]) -> Optional[str]:
    mid = env.get("message_id")
    return mid if isinstance(mid, str) and mid else None


async def attach_picture(event: Any, env: Mapping[str, Any], client: Any) -> Any:
    """``event`` with the picture of ``env`` as a local file, and without the address in its text.

    DO NOT take the address from the text: a sender can type one there. The id comes from the envelope, and
    the client only talks to the bot's own server. DO NOT call this for an unsigned webhook, whose id is
    whatever the poster wrote. If the picture can't be had, the turn runs anyway and its text says why.
    Never raises, except when it is cancelled.
    """
    mid = _message_id(env)
    if client is None or mid is None:
        return event
    began = time.monotonic()
    path = mime = None
    try:
        if began < getattr(client, "pictures_paused_until", 0.0):
            raise _NoPicture("the server is too slow right now")
        path, mime = await asyncio.wait_for(_to_file(client, mid), BUDGET_S)
        why = ""
    except asyncio.TimeoutError:
        client.pictures_paused_until = time.monotonic() + PAUSE_S
        why = "it took too long to load"
    except _NoPicture as exc:
        why = str(exc)
    except Exception as exc:  # noqa: BLE001 -- a full disk or host drift must not cost the message
        logger.warning("picture: could not be stored: %s", type(exc).__name__)
        why = "it could not be stored"
    address = re.compile(r" ?\burl=https?://[^\s/]+" + re.escape(_media_path(mid)) + r"(?!\S)")
    text = getattr(event, "text", "") or ""
    if path is not None:
        logger.info("picture: loaded in %.1f s", time.monotonic() - began)
        changes = {
            "text": address.sub("", text),
            "media_urls": [*(getattr(event, "media_urls", None) or []), path],
            "media_types": [*(getattr(event, "media_types", None) or []), mime],
        }
    else:
        logger.warning("picture: not loaded, the agent is told so: %s", why)
        note = f"(this picture could not be loaded: {why})"
        new, found = address.subn(lambda _m: " " + note, text)
        changes = {"text": new if found else (f"{text}\n{note}" if text else note)}
    for name, value in changes.items():
        setattr(event, name, value)
    return event
