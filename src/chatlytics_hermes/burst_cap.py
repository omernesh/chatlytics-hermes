"""When a file may leave, so that the bot's messages don't wait for it (issue #41).

The server allows a bot's number a few sends in a rolling window, whatever the chat: the burst cap. Files that it
refused wait in the adapter's queues and use only what the messages leave free.
"""

from __future__ import annotations

import re
import time
from collections import deque
from typing import Any, Deque, Dict, Optional, Tuple

# The server's refusal when a session sent too much in its rolling window (issue #41):
# ``[mimicry] Send blocked: Burst cap reached (5/5 in 60s)``, HTTP 403.
_BURST_CAP = re.compile(r"Send blocked: Burst cap reached \(\d+/(\d+) in (\d+)s\)")
# The host sleeps at most this long itself; a longer wait makes it give the send up.
MAX_WAIT_S = 60.0
# Sends that queued files leave free in each window: a few messages at once must not wait for a file.
_KEPT_FREE = 3
# The host sends a refused message again when the window is over. Files stay back until that is done.
_MESSAGE_FIRST_S = 5.0


def burst_cap_wait(status_code: int, error: Optional[str]) -> Optional[float]:
    """Seconds until a send refused by the burst cap can pass, ``None`` for any other failure.

    The window is rolling, so its full length is the longest the wait can be. The hourly, daily
    and quiet-hours refusals are not matched: waiting a minute doesn't help those.
    """
    match = _BURST_CAP.search(error or "") if status_code == 403 else None
    return min(float(match.group(2)), MAX_WAIT_S) if match else None


def is_file(body: Dict[str, Any]) -> bool:
    """A voice message is an answer, so it counts as a message."""
    return "file" in body and body.get("type") != "voice"


class Pace:
    """What one bot's number has sent lately, as far as this gateway knows. ``post_send`` keeps it up to date."""

    def __init__(self) -> None:
        self._cap = 0  # not known before the first refusal, and no file waits before that
        self._window = MAX_WAIT_S
        self._sent: Deque[Tuple[float, bool]] = deque(maxlen=200)  # when, and whether it was a file
        self._closed_until = 0.0
        self._messages_until = 0.0

    def note(self, body: Dict[str, Any], status_code: int, text: str, answer: Any) -> None:
        """Remember what became of one send."""
        now = time.monotonic()
        wait = burst_cap_wait(status_code, text)
        if wait is None:
            held = isinstance(answer, dict) and answer.get("not_sent")  # by the bot's owner: WhatsApp got nothing
            if status_code in (200, 207) and not held:
                parts = answer.get("chunks") if isinstance(answer, dict) else None
                self._sent.extend([(now, is_file(body))] * (parts if isinstance(parts, int) and 0 < parts < 50 else 1))
            return
        match = _BURST_CAP.search(text)
        self._cap, self._window = int(match.group(1)) if match else 1, wait
        self._closed_until = now + wait
        if not is_file(body):
            self._messages_until = now + wait + _MESSAGE_FIRST_S

    def message_wait(self) -> float:
        """Seconds until a refused message can pass."""
        return max(0.0, self._closed_until - time.monotonic())

    def file_wait(self) -> float:
        """Seconds until a file may leave, by what is known now. Ask again after waiting."""
        now = time.monotonic()
        at = max(self._closed_until, self._messages_until)
        sent = [when for when, _ in self._sent]
        files = [when for when, file in self._sent if file]
        for times, most in ((sent, max(self._cap, 1)), (files, max(self._cap - _KEPT_FREE, 1))):
            if len(times) >= most:
                at = max(at, times[-most] + self._window)
        return max(0.0, at - now)
