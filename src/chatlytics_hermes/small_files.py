"""Small JSON files in the plugin's data folder of the hermes home, written whole or not at all."""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any, List

#: A write takes milliseconds. An older temporary file is from a process that was killed in the middle of one.
_LEFT_OVER_S = 60.0


def folders() -> List[Path]:
    """The plugin's data folder, and the hermes home, where the files were before 5.14.0. hermes-agent 0.14 has only that."""
    from hermes_constants import get_hermes_home

    home = Path(get_hermes_home())
    try:
        from plugins.plugin_storage import plugin_data_dir
    except ImportError:
        return [home]
    return [Path(plugin_data_dir("chatlytics")), home]


def data_file(name: str) -> Path:
    """Where the file ``name`` is kept. One from before 5.14.0 is moved there, so what it knows still counts."""
    path, *before = [folder / name for folder in folders()]
    for old in before:
        with contextlib.suppress(OSError):
            if old.is_file() and not path.exists():
                os.replace(old, path)
    return path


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
