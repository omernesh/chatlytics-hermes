"""Commands don't wait while a bot's file is downloading.

The stream hands on one envelope at a time, so a download (:mod:`.pictures`) holds up everything behind it.

- A command in another chat runs at once, next to the download. It is still acknowledged in its own place:
  acknowledgements are cumulative, so an early one would lose the file's message if the connection dropped.
- ``/stop`` or ``/new`` by the same person in the same chat ends the download. DO NOT let it run first: it would
  stop the turn before, and then the file's message would start one that nobody stopped.
- Any other command in the same chat waits, as before.

Only the commands below. One that runs early is acknowledged late, so if the process ends in between, the server sends
it again: DO NOT add one that does harm twice. ``/restart`` would restart the gateway over and over. DO NOT add
``retry_last`` either: it can start a download of its own.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import Any, Awaitable, Callable, Dict, Iterator, List, Mapping, Optional

from .group_context import is_context
from .owner import canonical_identity

logger = logging.getLogger("chatlytics_hermes.lane")

_CONTROLS = ("stop", "new_conversation", "question_resolved")
_ENDING_CONTROLS = ("stop", "new_conversation")
_ENDING_TEXTS = ("/stop", "/new", "/reset")
# Only for a server that sends a text as it was typed. Chatlytics puts a line of its own before each text, so there none of
# these match, and /stop, /new, /approve, /deny and /answer come as controls. DO NOT look behind that line: a sender
# could then write a text that passes for a command.
_TEXTS = _ENDING_TEXTS + ("/approve", "/deny", "/status", "/help")

Frame = Dict[str, Any]


def _first_word(env: Mapping[str, Any]) -> str:
    text = env.get("text")
    words = text.split(None, 1) if isinstance(text, str) else []
    return words[0].lower() if words else ""


def is_command(env: Mapping[str, Any]) -> bool:
    """One of the commands that may run early."""
    kind = env.get("kind")
    if kind == "control":
        return env.get("action") in _CONTROLS
    if kind not in (None, "message") or env.get("has_media") or env.get("edited") or env.get("trigger_source"):
        return False
    if is_context(env):  # only to read, whatever it says
        return False
    return _first_word(env) in _TEXTS


def _ends_the_turn(env: Mapping[str, Any]) -> bool:
    if env.get("kind") == "control":
        return env.get("action") in _ENDING_CONTROLS
    return is_command(env) and _first_word(env) in _ENDING_TEXTS


def _id(value: Any) -> Any:
    return canonical_identity(value) or value


def _maybe_same_chat(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
    """False only when two envelopes are surely of different chats: one DM can come under a phone id and a @lid."""
    x, y = a.get("entity_jid"), b.get("entity_jid")
    if not (isinstance(x, str) and x and isinstance(y, str) and y):
        return True
    p, q = canonical_identity(x), canonical_identity(y)
    if p is not None and q is not None and p[0] != q[0]:
        return True
    return _id(x) == _id(y)


def _same_person_and_chat(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
    return (
        bool(a.get("entity_jid") and a.get("sender_jid"))
        and _id(a.get("entity_jid")) == _id(b.get("entity_jid"))
        and _id(a.get("sender_jid")) == _id(b.get("sender_jid"))
    )


class Lane:
    """The envelopes one bot's stream has received and not finished, oldest first."""

    def __init__(self) -> None:
        self._waiting: List[Frame] = []
        self._early: Dict[int, "asyncio.Task[Any]"] = {}
        self._run: Optional[Callable[[Frame], Awaitable[Any]]] = None
        self._cut: Optional["asyncio.Future[None]"] = None

    # --- the stream's side ---

    def open(self, run: Callable[[Frame], Awaitable[Any]]) -> None:
        """A new connection. ``run`` hands on one frame, unless it was handed on before."""
        self._waiting, self._early, self._run = [], {}, run

    def arrived(self, frame: Frame) -> None:
        self._waiting.append(frame)
        self._look()

    async def finish(self, frame: Frame) -> Any:
        """Hand ``frame`` on, or wait for it if it already runs. Returns what ``run`` returned."""
        try:
            early = self._early.get(id(frame))
            if early is not None:
                return await early
            if self._run is not None:
                return await self._run(frame)
            return None
        finally:
            self._early.pop(id(frame), None)
            self._waiting = [f for f in self._waiting if f is not frame]

    def is_early(self, frame: Frame) -> bool:
        return id(frame) in self._early

    async def close(self, timeout: float) -> None:
        """Let the commands that already run finish, then stop them."""
        tasks, self._waiting, self._early, self._run = list(self._early.values()), [], {}, None
        if not tasks:
            return
        try:
            await asyncio.wait(tasks, timeout=timeout)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    # --- the download's side ---

    @contextlib.contextmanager
    def downloading(self) -> Iterator["asyncio.Future[None]"]:
        """While a file loads. The future is done when the file isn't wanted any more."""
        self._cut = cut = asyncio.get_running_loop().create_future()
        try:
            self._look()
            yield cut
        finally:
            self._cut = None
            cut.cancel()

    def _look(self) -> None:
        if self._cut is None or self._run is None or not self._waiting:
            return
        # What a command has to wait for: everything before it that hasn't run yet.
        waiting = [f for f in self._waiting if not (id(f) in self._early and self._early[id(f)].done())]
        envs = [f.get("envelope") if isinstance(f.get("envelope"), dict) else {} for f in waiting]
        for i, (frame, env) in enumerate(zip(waiting, envs)):
            if i == 0 or id(frame) in self._early or not is_command(env):
                continue
            if _ends_the_turn(env) and _same_person_and_chat(env, envs[0]):
                if not self._cut.done():
                    self._cut.set_result(None)
            elif not any(_maybe_same_chat(env, earlier) for earlier in envs[:i]):
                logger.info("a command doesn't wait for the file that is loading")
                self._early[id(frame)] = task = asyncio.ensure_future(self._run(frame))
                task.add_done_callback(lambda _task: self._look())
