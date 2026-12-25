"""WebSocket bot stream client — chatlytics ``chatlytics.bot.v1`` (v5.0.0).

The chatlytics server delivers a bot's inbound envelopes over ONE persistent
WebSocket (``GET /api/v1/bot/stream``). This module is
the transport only: it knows the wire protocol and the reconnect contract,
and nothing about Hermes. The adapter (:meth:`ChatlyticsAdapter._inbound_loop`)
owns the per-bot reconnect loop.

Wire contract (server: chatlytics.ai ``src/botstream/protocol.ts``; design
``docs/architecture/bot-update-delivery-v2.md`` §3):

- Upgrade with ``Authorization: Bearer sk_bot_*`` (header ONLY — a token in
  the URL is refused) and subprotocol ``chatlytics.bot.v1``. No compression.
- Server sends ``hello``; we answer ``ready {caps:["control"], cursor?}``
  within 10 s. ``caps`` drives the server's control-capability check, so
  conversation commands and question resolutions keep flowing.
- Server sends one ``env {seq, cursor, id, envelope, delivery_count}`` per
  envelope; we dispatch it, then send a cumulative ``ack {cursor}``.
- ``env.id`` is stable across redelivery, failover and token rotation, so it
  is the dedupe key (:class:`DedupeCache`). Delivery is at-least-once.
- Server pings every 30 s (below Caddy's 120 s read_timeout). We answer each
  ping explicitly and reconnect if nothing at all arrives for 75 s.

Pings are answered by a dedicated reader task, and envelopes are dispatched
by a separate worker task, so a slow dispatch can never starve the pong and
get the socket killed by the server's 60 s heartbeat check.

INV-02: the bearer is only ever placed in the upgrade header. Nothing here
logs it; callers pass a fingerprint for log lines.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import random
import secrets
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Deque, Dict, List, Optional, Set, Tuple

import aiohttp

from .lane import Lane
from .unacked import Unacked

logger = logging.getLogger(__name__)

SUBPROTOCOL: str = "chatlytics.bot.v1"
STREAM_PATH: str = "/api/v1/bot/stream"

#: Header carrying this process's gateway instance id (server design 3.7 /
#: 4.3.1, chatlytics#838). The server uses it to tell "the same gateway
#: reconnecting" and "a restarted gateway" from "a second live gateway on the
#: same token".
GATEWAY_INSTANCE_HEADER: str = "X-Chatlytics-Gateway-Instance"
#: ONE random id per process. 32 hex chars, within the server's accepted
#: 1-128 chars of [A-Za-z0-9._:-]. Deliberately NOT derived from env, config
#: or hostname: two containers sharing one config must still get different
#: ids, or the server would treat the second as a reconnect of the first and
#: the two would evict each other forever. Reused for every reconnect.
GATEWAY_INSTANCE_ID: str = secrets.token_hex(16)
#: ``409`` + this ``X-Chatlytics-Reject-Reason``: a LIVE gateway already holds
#: the bot (not a 4409 close code -- the refusal happens before the 101).
REJECT_REASON_HEADER: str = "X-Chatlytics-Reject-Reason"
REJECT_DUPLICATE_CONSUMER: str = "duplicate_consumer"
#: How long a dropped connection waits for the dispatch it is in the middle of before cancelling it.
DRAIN_TIMEOUT_S: float = 30.0
#: duplicate_consumer backoff (3.7): at least Retry-After (60 s), doubling per
#: consecutive refusal up to 10 min, jittered. Never counts toward giving up.
DUPLICATE_BACKOFF_S: float = 60.0
DUPLICATE_BACKOFF_CAP_S: float = 600.0

#: Client watchdog: no ping and no frame for this long means the socket is
#: dead (protocol §3.2 — server pings every 30 s).
WATCHDOG_S: float = 75.0
#: ``hello`` must arrive within this long after the upgrade.
HELLO_TIMEOUT_S: float = 15.0
#: Upgrade handshake bound (DNS + TCP + TLS + HTTP 101).
HANDSHAKE_TIMEOUT_S: float = 30.0
#: A connection that stayed up this long resets the backoff counter (§3.6).
HEALTHY_RESET_S: float = 60.0
#: Full-jitter backoff cap and base (§3.6): random(0, min(30, 0.5 * 2^n)).
BACKOFF_CAP_S: float = 30.0
BACKOFF_BASE_S: float = 0.5
#: 4409 (another consumer took the socket): back off long, never hot-loop.
SUPERSEDED_BACKOFF_S: float = 60.0
SUPERSEDED_BACKOFF_CAP_S: float = 300.0
#: Dedupe window (§3.6: at least the last 1,000 ids or 24 h).
DEDUPE_MAX: int = 2000
DEDUPE_TTL_S: float = 24 * 3600.0

# §3.3 close codes.
CLOSE_NORMAL = 1000
CLOSE_SERVICE_RESTART = 1012
CLOSE_TRY_AGAIN_LATER = 1013
CLOSE_PROTOCOL_ERROR = 4400
CLOSE_TOKEN_INVALID = 4401
CLOSE_FORBIDDEN = 4403
CLOSE_SLOW_CONSUMER = 4408
CLOSE_SUPERSEDED = 4409

#: Handshake statuses that mean "this server has no stream route" — the bot
#: cannot receive until the server has one. 404 is the
#: server's flag-off answer (byte-identical to a missing route); 426 is an
#: old server that predates the subprotocol. Everything else is transient
#: (503/429/409/5xx/transport) or an auth verdict — retry the stream.
UNAVAILABLE_STATUSES = frozenset({404, 426})


class DedupeCache:
    """Bounded LRU of delivered ``env.id`` values (count + age bound)."""

    def __init__(
        self, max_items: int = DEDUPE_MAX, ttl_s: float = DEDUPE_TTL_S, unacked: Optional[Unacked] = None
    ) -> None:
        self.unacked = Unacked() if unacked is None else unacked
        self._held: Dict[str, "asyncio.Future[None]"] = {}
        self._items: "OrderedDict[str, float]" = OrderedDict()
        self._max = max_items
        self._ttl = ttl_s

    def seen(self, env_id: str) -> bool:
        ts = self._items.get(env_id)
        if ts is None:
            return False
        if time.monotonic() - ts > self._ttl:
            self._items.pop(env_id, None)
            return False
        return True

    def add(self, env_id: str) -> None:
        self._items[env_id] = time.monotonic()
        self._items.move_to_end(env_id)
        while len(self._items) > self._max:
            self._items.popitem(last=False)

    def forget(self, env_id: str) -> None:
        self._items.pop(env_id, None)

    def hold(self, env_id: str, held: "asyncio.Future[None]") -> None:
        """The gateway gets this message when ``held`` is done. If that is cancelled, it never got it."""
        self._held[env_id] = held

        def _done(_held: Any) -> None:
            if self._held.get(env_id) is held:
                del self._held[env_id]
                if held.cancelled():
                    self.forget(env_id)
                else:
                    self.unacked.add(env_id)

        held.add_done_callback(_done)

    def held(self, env_id: str) -> Optional["asyncio.Future[None]"]:
        return self._held.get(env_id)

    def __len__(self) -> int:
        return len(self._items)


class NotTaken(Exception):
    """``on_envelope`` raises this when the gateway takes no more messages. Never acked, so the server sends it again."""


def mark_not_delivered(exc: BaseException) -> None:
    """Tell the stream that this cancel came before the message reached the gateway, so its re-sent copy must run."""
    exc.chatlytics_not_delivered = True  # type: ignore[attr-defined]


@dataclass
class StreamOutcome:
    """How one stream connection attempt ended. Drives the reconnect policy."""

    #: HTTP status of a refused upgrade (None once the socket opened).
    http_status: Optional[int] = None
    #: ``Retry-After`` seconds from a refused upgrade.
    retry_after_s: Optional[float] = None
    #: ``X-Chatlytics-Reject-Reason`` of a refused upgrade, if any.
    reject_reason: Optional[str] = None
    #: WebSocket close code (None when the socket never opened).
    close_code: Optional[int] = None
    #: Last ``reconnect`` frame seen before the close.
    reconnect_reason: Optional[str] = None
    reconnect_after_ms: Optional[int] = None
    #: ``error`` frame code, transport-error text, or watchdog note.
    error: Optional[str] = None
    hello: bool = False
    connected_s: float = 0.0
    envelopes: int = 0

    @property
    def unavailable(self) -> bool:
        return self.http_status in UNAVAILABLE_STATUSES

    @property
    def duplicate_consumer(self) -> bool:
        """409 + ``duplicate_consumer``: another live gateway holds this bot.

        A plain 409 (``bot_already_connected``, lease wait) is NOT this; it
        keeps its ordinary retry-with-Retry-After meaning.
        """
        return self.http_status == 409 and self.reject_reason == REJECT_DUPLICATE_CONSUMER

    @property
    def auth_rejected(self) -> bool:
        return self.http_status in (401, 403) or self.close_code in (
            CLOSE_TOKEN_INVALID,
            CLOSE_FORBIDDEN,
        )

    def describe(self) -> str:
        if self.http_status is not None:
            return f"upgrade refused HTTP {self.http_status}" + (
                f" ({self.error})" if self.error else ""
            )
        if self.close_code is not None:
            extra = f", reconnect={self.reconnect_reason}" if self.reconnect_reason else ""
            return f"closed {self.close_code}{extra}" + (f" ({self.error})" if self.error else "")
        return self.error or "disconnected"


def full_jitter(attempt: int) -> float:
    """§3.6 backoff: ``random(0, min(30, 0.5 * 2^attempt))``."""
    return random.uniform(0.0, min(BACKOFF_CAP_S, BACKOFF_BASE_S * (2 ** max(0, attempt))))


def reconnect_delay(
    outcome: StreamOutcome,
    attempt: int,
    superseded_streak: int,
    duplicate_streak: int = 0,
) -> float:
    """Seconds to wait before the next stream attempt (non-terminal outcomes).

    - ``reconnect`` frame (deploy 1012, token_rotated 1012, redis 1013, …):
      ``after_ms + random(0, after_ms)`` — ``after_ms: 0`` reconnects now.
    - ``409 duplicate_consumer`` (#838): a live gateway holds this bot. At
      least ``Retry-After``, 60 s doubling to 10 min per consecutive refusal,
      plus jitter.
    - 4409 superseded / fenced: another consumer holds this bot. Long,
      escalating, jittered wait (60 s → 300 s cap) so two gateways on one
      token do not flap, while a one-off (a takeover during a restart)
      still self-heals.
    - refused upgrade with ``Retry-After`` (409/429/503): that value plus up
      to 1 s jitter, never less than the jittered backoff floor.
    - anything else: full-jitter backoff.
    """
    if outcome.duplicate_consumer:
        base = min(
            DUPLICATE_BACKOFF_CAP_S,
            DUPLICATE_BACKOFF_S * (2 ** max(0, duplicate_streak - 1)),
        )
        # Honour a larger server Retry-After; jitter keeps two gateways from
        # retrying in lockstep.
        base = max(base, outcome.retry_after_s or 0.0)
        return base + random.uniform(0.0, base / 4)
    if outcome.close_code == CLOSE_SUPERSEDED:
        base = min(SUPERSEDED_BACKOFF_CAP_S, SUPERSEDED_BACKOFF_S * (2 ** max(0, superseded_streak - 1)))
        return base + random.uniform(0.0, base / 2)
    if outcome.reconnect_after_ms is not None and outcome.close_code is not None:
        after = max(0, outcome.reconnect_after_ms) / 1000.0
        return after + random.uniform(0.0, after)
    if outcome.retry_after_s is not None:
        return max(outcome.retry_after_s + random.uniform(0.0, 1.0), full_jitter(attempt))
    delay = full_jitter(attempt)
    if outcome.close_code == CLOSE_PROTOCOL_ERROR:
        # "fix the client, back off — do not hot-loop"
        delay = max(delay, 5.0 + random.uniform(0.0, 5.0))
    return delay


def stream_url(base_url: str) -> str:
    """``https://host`` → ``wss://host/api/v1/bot/stream`` (http → ws)."""
    base = base_url.rstrip("/")
    if base.startswith("https://"):
        base = "wss://" + base[len("https://"):]
    elif base.startswith("http://"):
        base = "ws://" + base[len("http://"):]
    return base + STREAM_PATH


def _parse_retry_after(headers: Any) -> Optional[float]:
    try:
        raw = headers.get("Retry-After") if headers is not None else None
    except Exception:  # noqa: BLE001
        return None
    if raw is None:
        return None
    try:
        return max(0.0, float(str(raw).strip()))
    except ValueError:
        return None


EnvelopeHandler = Callable[[Dict[str, Any]], Awaitable[Any]]


async def run_stream_once(
    *,
    base_url: str,
    token: str,
    user_agent: str,
    cursor: Optional[str],
    dedupe: DedupeCache,
    on_envelope: EnvelopeHandler,
    on_cursor: Callable[[str], None],
    on_open: Optional[Callable[[Dict[str, Any]], None]] = None,
    caps: Optional[List[str]] = None,
    max_inflight: Optional[int] = None,
    should_run: Callable[[], bool] = lambda: True,
    log_tag: str = "",
    instance_id: str = GATEWAY_INSTANCE_ID,
    lane: Optional[Lane] = None,
) -> StreamOutcome:
    """Open ONE stream connection and serve it until it closes.

    Never raises except :class:`asyncio.CancelledError`; every other ending
    (refused upgrade, close frame, transport error, watchdog) is returned as
    a :class:`StreamOutcome` for the caller's reconnect policy.

    ``on_envelope`` is awaited once per NEW ``env.id`` (duplicates are acked
    without dispatch); the cumulative ack for that envelope is sent after it
    returns or raises. If it returns a future, the gateway doesn't have the message yet, and the ack waits
    for that future. After :class:`NotTaken` there is no ack. Any other exception is logged and still acked,
    so a nack is never sent (it would re-run a turn that
    may already have replied). ``on_cursor`` receives every acked cursor so
    the caller can resume from it. ``lane`` lets a command run while a file loads.
    """
    outcome = StreamOutcome()
    lane = Lane() if lane is None else lane
    headers = {
        "Authorization": f"Bearer {token}",
        "User-Agent": user_agent,
        GATEWAY_INSTANCE_HEADER: instance_id,
    }
    session = aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=None, connect=15.0, sock_connect=15.0),
        trust_env=True,
    )
    ws: Optional[aiohttp.ClientWebSocketResponse] = None
    opened_at: Optional[float] = None
    try:
        try:
            ws = await asyncio.wait_for(
                session.ws_connect(
                    stream_url(base_url),
                    protocols=(SUBPROTOCOL,),
                    headers=headers,
                    autoping=False,  # pings are answered by the reader below
                    autoclose=True,
                    heartbeat=None,
                    compress=0,
                    max_msg_size=4 * 1024 * 1024,
                ),
                timeout=HANDSHAKE_TIMEOUT_S,
            )
        except aiohttp.WSServerHandshakeError as exc:
            outcome.http_status = exc.status
            outcome.retry_after_s = _parse_retry_after(getattr(exc, "headers", None))
            outcome.error = (exc.message or "")[:200] or None
            try:
                reason = exc.headers.get(REJECT_REASON_HEADER) if exc.headers is not None else None
            except Exception:  # noqa: BLE001
                reason = None
            outcome.reject_reason = (str(reason).strip() or None) if reason else None
            return outcome
        except asyncio.CancelledError:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
            outcome.error = f"transport error ({type(exc).__name__}: {exc})"[:300]
            return outcome

        opened_at = time.monotonic()
        queue: "asyncio.Queue[Optional[Dict[str, Any]]]" = asyncio.Queue()

        async def _send(frame: Dict[str, Any]) -> None:
            assert ws is not None
            await ws.send_str(json.dumps(frame, separators=(",", ":")))

        async def _run(frame: Dict[str, Any]) -> Optional["asyncio.Future[None]"]:
            env_id = frame.get("id")
            envelope = frame.get("envelope")
            again = dedupe.held(env_id) if isinstance(env_id, str) else None
            if again is not None and not again.done():
                # DO NOT ack this copy: if the process ends before the gateway has the message, nobody would answer it.
                return again
            cancelled = again is not None and again.cancelled()  # it never ran, and dedupe forgets it in a moment
            if isinstance(env_id, str) and not cancelled and (dedupe.seen(env_id) or env_id in dedupe.unacked):
                logger.debug("%sstream: duplicate env id=%s (seq=%s) — acking without dispatch", log_tag, env_id, frame.get("seq"))
                return None
            if isinstance(env_id, str):
                dedupe.add(env_id)
            if not isinstance(envelope, dict):
                return None
            outcome.envelopes += 1
            held: "Optional[asyncio.Future[None]]" = None
            try:
                held = await on_envelope(envelope)
            except NotTaken:
                if isinstance(env_id, str):
                    dedupe.forget(env_id)
                raise
            except asyncio.CancelledError as exc:
                # chatlytics-hermes#61: never acked, so the server sends it again. Without
                # the mark it may have run: keep the id, or it would be a second turn.
                if isinstance(env_id, str) and getattr(exc, "chatlytics_not_delivered", False):
                    dedupe.forget(env_id)
                raise
            except Exception:  # noqa: BLE001 -- one bad envelope must not stall the stream
                logger.exception("%sstream: failed to dispatch one envelope (seq=%s); acking and continuing", log_tag, frame.get("seq"))
            if isinstance(env_id, str):
                if held is not None:
                    dedupe.hold(env_id, held)
                else:
                    dedupe.unacked.add(env_id)
                    if lane.is_early(frame):  # its ack waits for the file that is loading
                        dedupe.unacked.save()
            return held

        lane.open(_run)

        # Handed on, not acked yet, oldest first. An ack covers everything before it, so none may pass
        # a message that on_envelope still holds: its future is done once the gateway has it.
        unacked: "Deque[Tuple[Any, str, Optional[asyncio.Future[None]]]]" = deque()
        ack_lock = asyncio.Lock()
        ack_tasks: "Set[asyncio.Task[None]]" = set()

        async def _ack_ready() -> None:
            async with ack_lock:
                while unacked and not ws.closed:  # closed: redelivered on resume, dedupe skips it
                    env_id, env_cursor, held = unacked[0]
                    if held is not None and (not held.done() or held.cancelled()):
                        return
                    await _send({"t": "ack", "cursor": env_cursor})
                    unacked.popleft()
                    if isinstance(env_id, str):
                        dedupe.unacked.acked(env_id)
                    on_cursor(env_cursor)

        async def _ack_later() -> None:
            with contextlib.suppress(Exception):  # a closed socket: the reader ends the connection
                await _ack_ready()
            dedupe.unacked.save()

        def _taken(_held: Any) -> None:
            task = asyncio.ensure_future(_ack_later())
            ack_tasks.add(task)
            task.add_done_callback(ack_tasks.discard)

        async def _worker() -> None:
            while True:
                frame = await queue.get()
                if frame is None:
                    return
                env_cursor = frame.get("cursor")
                try:
                    held = await lane.finish(frame)
                except NotTaken:
                    return
                if isinstance(env_cursor, str) and env_cursor:
                    if ws.closed:
                        return
                    unacked.append((frame.get("id"), env_cursor, held))
                    if held is not None:
                        held.add_done_callback(_taken)
                    await _ack_ready()
                    dedupe.unacked.save()

        worker: Optional["asyncio.Task[None]"] = None
        try:
            # --- hello → ready -------------------------------------------
            deadline = time.monotonic() + HELLO_TIMEOUT_S
            while True:
                msg = await ws.receive(timeout=max(0.1, deadline - time.monotonic()))
                if msg.type == aiohttp.WSMsgType.PING:
                    await ws.pong(msg.data)
                    continue
                if msg.type == aiohttp.WSMsgType.TEXT:
                    break
                outcome.close_code = ws.close_code
                outcome.error = "closed before hello"
                return outcome
            hello = json.loads(msg.data)
            if not isinstance(hello, dict) or hello.get("t") != "hello":
                outcome.error = f"first frame was not hello (t={hello.get('t') if isinstance(hello, dict) else '?'})"
                await ws.close(code=CLOSE_PROTOCOL_ERROR)
                outcome.close_code = CLOSE_PROTOCOL_ERROR
                return outcome
            outcome.hello = True
            ready: Dict[str, Any] = {"t": "ready", "caps": list(caps if caps is not None else ["control"])}
            if cursor:
                ready["cursor"] = cursor
            if max_inflight:
                ready["max_inflight"] = int(max_inflight)
            await _send(ready)
            if on_open is not None:
                with contextlib.suppress(Exception):
                    on_open(hello)
            worker = asyncio.create_task(_worker())

            # --- reader: pings, frames, watchdog ------------------------
            while should_run():
                if worker.done():
                    exc = worker.exception() if not worker.cancelled() else None
                    outcome.error = f"worker stopped ({type(exc).__name__ if exc else 'closed'})"
                    break
                try:
                    msg = await ws.receive(timeout=WATCHDOG_S)
                except asyncio.TimeoutError:
                    outcome.error = f"no ping or frame for {WATCHDOG_S:.0f}s (watchdog)"
                    break
                if msg.type == aiohttp.WSMsgType.PING:
                    await ws.pong(msg.data)
                    continue
                if msg.type == aiohttp.WSMsgType.PONG:
                    continue
                if msg.type == aiohttp.WSMsgType.TEXT:
                    try:
                        frame = json.loads(msg.data)
                    except ValueError:
                        logger.warning("%sstream: non-JSON frame ignored", log_tag)
                        continue
                    if not isinstance(frame, dict):
                        continue
                    t = frame.get("t")
                    if t == "env":
                        queue.put_nowait(frame)
                        lane.arrived(frame)
                    elif t == "reconnect":
                        outcome.reconnect_reason = str(frame.get("reason") or "") or None
                        try:
                            outcome.reconnect_after_ms = int(frame.get("after_ms") or 0)
                        except (TypeError, ValueError):
                            outcome.reconnect_after_ms = 0
                    elif t == "error":
                        outcome.error = f"{frame.get('code')}: {str(frame.get('message') or '')[:200]}"
                        logger.warning("%sstream: server error frame %s", log_tag, outcome.error)
                    elif t == "acked":
                        pass
                    else:
                        logger.debug("%sstream: unknown frame t=%r ignored", log_tag, t)
                    continue
                if msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.CLOSED):
                    break
                if msg.type == aiohttp.WSMsgType.ERROR:
                    outcome.error = f"socket error ({ws.exception()!r})"[:300]
                    break
                # BINARY is not part of chatlytics.bot.v1 — ignore it.
        except asyncio.CancelledError:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError, RuntimeError) as exc:
            outcome.error = outcome.error or f"{type(exc).__name__}: {exc}"[:300]
        finally:
            drain_until = time.monotonic() + DRAIN_TIMEOUT_S  # for the worker and the commands beside it
            if worker is not None and not worker.done():
                # Let the in-flight dispatch finish (its ack may fail on a
                # closed socket — that envelope is redelivered and deduped),
                # then stop. Queued-but-undispatched frames are redelivered.
                while not queue.empty():
                    with contextlib.suppress(asyncio.QueueEmpty):
                        queue.get_nowait()
                queue.put_nowait(None)
                try:
                    await asyncio.wait_for(asyncio.shield(worker), timeout=DRAIN_TIMEOUT_S)
                except asyncio.TimeoutError:
                    worker.cancel()
                    with contextlib.suppress(BaseException):
                        await worker
                except asyncio.CancelledError:
                    worker.cancel()
                    await lane.close(0)
                    raise
                except Exception:  # noqa: BLE001
                    pass
            await lane.close(max(0.0, drain_until - time.monotonic()))
            await _ack_later()
        if outcome.close_code is None:
            if not ws.closed:
                with contextlib.suppress(Exception):
                    await ws.close()
            outcome.close_code = ws.close_code
        return outcome
    finally:
        dedupe.unacked.save()
        if opened_at is not None:
            outcome.connected_s = time.monotonic() - opened_at
        if ws is not None and not ws.closed:
            with contextlib.suppress(Exception):
                await ws.close()
        with contextlib.suppress(Exception):
            await session.close()
