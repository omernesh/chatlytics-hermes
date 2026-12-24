"""What hermes-agent has, but the server doesn't know about yet.

Acknowledgements are cumulative, so a message that was handed over waits for its own until an older one that is still
held is handed over too. If the process ends in between, the server sends both again, and the second one would be
answered twice. So its id is kept on disk until the acknowledgement went out. Written when a message has to wait, not at
the stop: a crash is covered too. Usually nothing waits, and nothing is written.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import tempfile
import time
from pathlib import Path
from typing import Dict, Optional

logger = logging.getLogger("chatlytics_hermes.unacked")

_MAX = 2000
_TTL_S = 24 * 3600.0


def path_for(bot: str) -> Optional[Path]:
    """One file for each bot. ``bot`` is the token's fingerprint, never the token."""
    try:
        from hermes_constants import get_hermes_home

        return Path(get_hermes_home()) / f"chatlytics-unacked-{bot}.json"
    except Exception as exc:  # noqa: BLE001 -- costs the restart case only
        logger.warning("no home for the file of unacknowledged messages: %s", exc)
        return None


def _key(env_id: str) -> str:
    return hashlib.sha256(env_id.encode("utf-8", "surrogatepass")).hexdigest()[:32]


class Unacked:
    """Ids of messages that were handed over and not acknowledged."""

    def __init__(self, path: Optional[Path] = None) -> None:
        self._path = path
        self._at: Dict[str, float] = {}
        self._changed = False
        if path is None:
            return
        try:
            stored = json.loads(path.read_text(encoding="utf-8"))
            now = time.time()
            self._at = {k: float(v) for k, v in stored.items() if 0 <= now - v < _TTL_S}
        except FileNotFoundError:
            pass
        except Exception as exc:  # noqa: BLE001 -- starting empty costs a second answer at worst
            logger.warning("could not read the file of unacknowledged messages: %s", exc)

    def __contains__(self, env_id: str) -> bool:
        return _key(env_id) in self._at

    def add(self, env_id: str) -> None:
        self._at[_key(env_id)] = time.time()
        while len(self._at) > _MAX:
            del self._at[next(iter(self._at))]
        self._changed = True

    def acked(self, env_id: str) -> None:
        if self._at.pop(_key(env_id), None) is not None:
            self._changed = True

    def save(self) -> None:
        """Call it once it is clear what has to wait. Never raises."""
        if not self._changed or self._path is None:
            return
        self._changed = False
        tmp = None
        try:
            if not self._at:
                self._path.unlink(missing_ok=True)
                return
            self._path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=str(self._path.parent), prefix=f"{self._path.name}.")
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(self._at, handle)
            os.replace(tmp, self._path)
        except OSError as exc:
            logger.warning("could not save the file of unacknowledged messages: %s", exc)
            if tmp is not None:
                with contextlib.suppress(OSError):
                    os.unlink(tmp)
