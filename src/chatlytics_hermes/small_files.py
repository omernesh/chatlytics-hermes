"""Small JSON files in the hermes home, written whole or not at all."""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any

#: A write takes milliseconds. An older temporary file is from a process that was killed in the middle of one.
_LEFT_OVER_S = 60.0


def write_json(path: Path, data: Any) -> None:
    """Raises OSError, and leaves no temporary file then."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f"{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def sweep(path: Path) -> None:
    """Delete what killed writes of ``path`` left behind. Never raises."""
    with contextlib.suppress(OSError):
        for tmp in path.parent.glob(f"{path.name}.*.tmp"):
            with contextlib.suppress(OSError):
                if time.time() - tmp.stat().st_mtime > _LEFT_OVER_S:
                    tmp.unlink()
