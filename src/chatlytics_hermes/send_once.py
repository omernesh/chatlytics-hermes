"""POST /api/v1/send so that one message can't arrive twice (issue #2).

Every send carries an id in its ``Idempotency-Key`` header. The server keeps the outcome of an id for 24 hours: the same id again
returns that outcome instead of sending a second copy. So a lost answer is asked for again with the SAME
body and id, here and nowhere else. DO NOT let the host retry a send that ends in :class:`DeliveryUnknown`:
its retry is a new id, and the server would send the message again.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from typing import Any, Dict, Optional

import httpx

logger = logging.getLogger(__name__)

# The server can hold a send for about 60 s, and a video, which it converts first, for about 120 s.
SEND_TIMEOUT = httpx.Timeout(connect=10.0, read=90.0, write=60.0, pool=10.0)
VIDEO_TIMEOUT = httpx.Timeout(connect=10.0, read=150.0, write=60.0, pool=10.0)
_LOOKUP_TIMEOUT = httpx.Timeout(10.0)

_BACKOFF_S = (1.0, 3.0)  # one entry per repeat after a lost answer
# One entry per repeat after an answer that says nothing about the message: long enough for a server restart.
_NO_WORD_BACKOFF_S = (2.0, 5.0, 10.0, 20.0, 30.0)
# A proxy's "I got no answer": the server may have had the message. A 503 means it never got there.
_LOST_BEHIND_PROXY = frozenset({502, 504, 520, 522, 524})
_IN_PROGRESS_WAITS = 12  # times the server's 5 s: a first attempt still running after that is given up on
# The server downloads a file sent by link, converts a video and uploads both to WhatsApp, which takes minutes.
# DO NOT go near 15 minutes: then the server forgets an id that is still in progress, and asking again sends a copy.
_IN_PROGRESS_WAITS_FILE = 60
_IN_PROGRESS_WAIT_S = 5.0
_MAX_WAIT_S = 10.0

# The connection was never made, so nothing was sent and a new send is safe.
NEVER_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)

# Questions about a bubble whose answer was lost: the server can hold a send for 60 s, and a restart takes about 30 s.
_BUBBLE_LOOKUPS_S = (1.0, 3.0, 5.0, 10.0, 15.0)

_sleep = asyncio.sleep


class DeliveryUnknown(httpx.RequestError):
    """The message may or may not have been delivered. It must not be sent again."""

    def __init__(self, why: str) -> None:
        # "timed out" is what every hermes-agent version reads as "don't send this again".
        # DO NOT put the exception's own text here: "broken pipe" or "network" makes the host retry.
        super().__init__(
            f"send timed out without a confirmation ({why}): the message may have been delivered, "
            "so do not send it again. Check the chat first"
        )


def _json(response: httpx.Response) -> Any:
    try:
        return response.json()
    except Exception:  # noqa: BLE001 -- a proxy's error page
        return None


def _wait_of(response: httpx.Response) -> float:
    try:
        wait = float(response.headers.get("Retry-After", ""))
    except ValueError:
        wait = _IN_PROGRESS_WAIT_S
    return min(max(wait, 0.5), _MAX_WAIT_S)


async def _look_up(client: Any, request_id: str) -> Dict[str, Any]:
    """What the server recorded for ``request_id``; ``{}`` when it can't say."""
    try:
        answer = _json(await client.get(f"/api/v1/send/{request_id}", timeout=_LOOKUP_TIMEOUT))
    except Exception as exc:  # noqa: BLE001 -- only a question about a send that already failed
        logger.debug("send status lookup failed: %s", type(exc).__name__)
        return {}
    return answer if isinstance(answer, dict) else {}


async def post_send(
    client: Any, body: Dict[str, Any], *, timeout: Optional[httpx.Timeout] = None, request_id: Optional[str] = None
) -> httpx.Response:
    """One logical send. Returns the server's answer, or raises.

    ``client`` is a ``ChatlyticsClient`` or an ``httpx.AsyncClient``. A ``ChatlyticsClient`` counts its sends,
    see burst_cap.py. Raises :class:`DeliveryUnknown` when the
    message may have been delivered, and any other ``httpx.RequestError`` when it certainly was not.

    ``request_id`` is only for a second try after ``upload_not_found``, where the server wants the same id.
    """
    response = await _post_once(client, body, timeout, request_id or uuid.uuid4().hex)
    pace = getattr(client, "pace", None)
    if pace is not None:
        pace.note(body, response.status_code, response.text, _json(response))
    return response


async def _post_once(
    client: Any, body: Dict[str, Any], timeout: Optional[httpx.Timeout], request_id: str
) -> httpx.Response:
    uploaded = "upload_id" in (body.get("file") or {})
    in_progress_waits = _IN_PROGRESS_WAITS_FILE if body.get("file") else _IN_PROGRESS_WAITS
    headers = {"Idempotency-Key": request_id}
    if timeout is None:
        timeout = VIDEO_TIMEOUT if body.get("type") == "video" else SEND_TIMEOUT
    lost: Optional[str] = None  # the first answer that was lost, by exception name or HTTP status
    repeats = silent = waits = 0
    while True:
        try:
            response = await client.post("/api/v1/send", json=body, timeout=timeout, headers=headers)
        except httpx.RequestError as exc:
            if lost is None and isinstance(exc, NEVER_SENT):
                raise
            lost = lost or type(exc).__name__
            if repeats >= len(_BACKOFF_S):
                raise DeliveryUnknown(lost) from exc
            logger.warning("no answer to a send (%s); asking again with the same request id", type(exc).__name__)
            await _sleep(_BACKOFF_S[repeats])
            repeats += 1
            continue

        payload = _json(response)
        code = payload.get("code") if isinstance(payload, dict) else None
        if code == "send_outcome_unknown":
            raise DeliveryUnknown("WhatsApp did not answer")
        if code == "upload_not_found" and (lost or waits):
            # The server restarted in the middle of the send, and its upload went with it. Only on the first try does
            # this mean that nothing was sent. DO NOT return it here: the caller would upload and send again.
            raise DeliveryUnknown("the server restarted")
        if uploaded and payload is not None and response.status_code >= 500 and repeats < len(_BACKOFF_S):
            # The upload contract: after any 5xx, the same body and id again. ``lost`` makes the last one be looked up.
            lost = lost or f"HTTP {response.status_code}"
            logger.warning("HTTP %d for an uploaded file; asking again with the same request id", response.status_code)
            await _sleep(_BACKOFF_S[repeats])
            repeats += 1
            continue
        wait = _wait_of(response) if response.status_code == 409 and code == "idempotency_in_progress" else None
        # A proxy in front of the server replaces the body of a 502, and with it "outcome unknown". And after a
        # lost answer, a rate limit or server error can come before the server has looked at the id.
        if payload is None or (lost and wait is None and (response.status_code == 429 or response.status_code >= 500)):
            found = await _look_up(client, request_id)
            status = found.get("status")
            if status == "unknown":
                raise DeliveryUnknown("WhatsApp did not answer")
            if status in ("sent", "partial", "not_sent"):  # not_sent: a clear answer, the bot's owner holds this text back
                return httpx.Response(
                    207 if status == "partial" else 200, json=found.get("outcome") or {}, request=response.request
                )
            if status == "in_progress":
                wait = _IN_PROGRESS_WAIT_S
            elif status != "not_found":
                # No word on what became of it. DO NOT return this while ``lost`` is set: the host would send
                # the message again under a new id.
                # For an uploaded file, ``upload_not_found`` can come next, and only ``lost`` says that it isn't new then.
                if payload is None and (response.status_code in _LOST_BEHIND_PROXY
                                        or uploaded and response.status_code >= 500 and response.status_code != 503):
                    lost = lost or f"HTTP {response.status_code}"
                if silent < len(_NO_WORD_BACKOFF_S) and (lost or response.status_code >= 500):
                    logger.warning("HTTP %d says nothing about a send; asking again with the same request id",
                                   response.status_code)
                    await _sleep(_NO_WORD_BACKOFF_S[silent])
                    silent += 1
                    continue
                if lost:
                    raise DeliveryUnknown(lost)
        if wait is None:
            return response
        if waits >= in_progress_waits:
            raise DeliveryUnknown("still being sent")
        waits += 1
        await _sleep(wait)


async def post_bubble(client: Any, body: Dict[str, Any]) -> Optional[httpx.Response]:
    """Send a "working…" bubble. When the answer is lost, ask what became of it, so that it can still be removed.

    DO NOT send it again instead: a bubble that never arrived isn't needed any more. ``None``: it isn't in the
    chat, or nobody can say. Raises only when it was never sent.
    """
    request_id = uuid.uuid4().hex
    try:
        response = await client.post("/api/v1/send", json=body, headers={"Idempotency-Key": request_id})
        if _json(response) is not None:
            return response
        why = f"HTTP {response.status_code}"  # a proxy's page
    except NEVER_SENT:
        raise
    except httpx.RequestError as exc:
        why = type(exc).__name__
    status = None
    for wait in _BUBBLE_LOOKUPS_S:
        await _sleep(wait)
        found = await _look_up(client, request_id)
        status = found.get("status")
        if status in ("sent", "partial"):
            return httpx.Response(200, json=found.get("outcome") or {})
        if status in ("not_found", "not_sent"):  # not_sent: the bot's owner holds this text back
            return None
        if status == "unknown":
            break
    logger.warning("no answer to a progress bubble (%s, status %s): it may stay in the chat", why, status)
    return None
