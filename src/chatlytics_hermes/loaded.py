"""Which code runs: a checksum of the plugin's files, taken when they were loaded.

The version alone doesn't prove an update. hermes-agent can run a built copy of the plugin, which a ``git pull`` in the
plugin folder doesn't change, and a running gateway keeps the code it loaded until its process restarts, also after a
plugin reload. So the gateway writes down what it loaded, and the doctor compares that with the plugin folder.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import re
import socket
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import small_files
from ._version import __version__

logger = logging.getLogger("chatlytics_hermes.loaded")

_PREFIX = "chatlytics-running-"
_KEEP_S = 30 * 24 * 3600.0


def checksum(folder: Path) -> Optional[str]:
    """12 characters for the ``.py`` files in ``folder``. None if there are none or one can't be read.

    DO NOT change how it is computed: the gateway and the doctor can come from two versions, and would then never agree.
    """
    try:
        files = sorted(folder.glob("*.py"), key=lambda p: p.name)
        digest = hashlib.sha256()
        for file in files:
            # Git can check out the same commit with other line ends.
            digest.update(file.name.encode("utf-8") + b"\0" + file.read_bytes().replace(b"\r\n", b"\n") + b"\0")
    except OSError:
        return None
    return digest.hexdigest()[:12] if files else None


FOLDER = Path(__file__).resolve().parent
#: Taken at import. DO NOT compute it later: the files on disk may be newer than the loaded code by then.
CHECKSUM = checksum(FOLDER)


def describe() -> str:
    return f"v{__version__}, code {CHECKSUM or 'unknown'} from {FOLDER}"


def _folders() -> List[Path]:
    """Where the files are. DO NOT read only the first: a gateway from before 5.14.0 wrote its own to the second."""
    return small_files.folders()


def _name(pid: Any) -> str:
    """One file for each process: two gateways can share a home, also from two containers."""
    host = re.sub(r"[^A-Za-z0-9-]", "_", socket.gethostname())[:40] or "host"
    return f"{_PREFIX}{host}-{pid}.json"


def _pid_exists(pid: int) -> bool:
    try:
        from gateway.status import _pid_exists as exists

        return bool(exists(pid))
    except Exception:  # noqa: BLE001 -- keep the file when in doubt
        return True


def _tidy(folder: Path) -> None:
    """Delete the files of processes that are gone, and those of another machine or container after a month."""
    here = _name("")[: -len(".json")]
    for file in folder.glob(f"{_PREFIX}*.json"):
        with contextlib.suppress(OSError):
            pid = file.name[len(here): -len(".json")] if file.name.startswith(here) else ""
            gone = not _pid_exists(int(pid)) if pid.isdigit() else time.time() - file.stat().st_mtime > _KEEP_S
            if gone:
                file.unlink()


def write_down() -> None:
    """The gateway's side, at connect. Never raises."""
    try:
        path = _folders()[0] / _name(os.getpid())
        small_files.sweep(path)
        small_files.write_json(path, {"version": __version__, "code": CHECKSUM, "folder": str(FOLDER),
                                      "pid": os.getpid(), "at": time.time()})
        for folder in _folders():
            _tidy(folder)
    except Exception as exc:  # noqa: BLE001 -- only the doctor needs it
        logger.debug("could not write down the loaded code: %s", exc)


def _written_down(pid: Optional[int]) -> Dict[str, Any]:
    """What the gateway ``pid`` wrote, or the last one that connected."""
    try:
        name = _name(pid) if pid is not None else f"{_PREFIX}*.json"
        files = sorted((f for folder in _folders() for f in folder.glob(name)), key=lambda p: p.stat().st_mtime)
        stored = json.loads(files[-1].read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 -- no file, a broken one, or no host
        return {}
    return stored if isinstance(stored, dict) else {}


def _gateway_pid() -> Optional[int]:
    try:
        from gateway.status import get_running_pid

        return get_running_pid(cleanup_stale=False)
    except Exception:  # noqa: BLE001 -- the doctor also runs without the host
        return None


@dataclass
class Finding:
    ok: bool
    message: str


def compare(plugin_dir: Path) -> Optional[Finding]:
    """The doctor's side: does the gateway run the code of the plugin folder? None if there is nothing to compare."""
    folder = (plugin_dir / "src" / "chatlytics_hermes").resolve()
    code = checksum(folder)
    if code is None:
        return None
    with contextlib.suppress(OSError):
        match = re.search(r'__version__ = "([^"]+)"', (folder / "_version.py").read_text(encoding="utf-8"))
        code = f"{code} (v{match[1]})" if match else code
    pid = _gateway_pid()
    ran = _written_down(pid)
    if pid is not None and ran.get("pid") != pid:
        return Finding(False, (
            f"the plugin folder has code {code}, but the running gateway didn't say which code it runs. It loaded an "
            "older version, or didn't connect yet. Fix: restart the gateway's whole process, a plugin reload is not enough."
        ))
    if not ran:
        return Finding(True, f"the plugin folder has code {code}. No gateway has connected with it yet.")
    who = "the running gateway" if pid is not None else "the last gateway that connected"
    has = f"{ran.get('code')} (v{ran.get('version')}) from {ran.get('folder')}"
    if ran.get("code") == code.split(" ")[0]:
        return Finding(True, f"{who} has the code of the plugin folder: {has}")
    fix = "restart the gateway's whole process, a plugin reload is not enough"
    if ran.get("folder") != str(folder):
        fix = f"hermes plugins update chatlytics, which builds that copy again, then {fix}"
    return Finding(False, f"{who} has code {has}, but the plugin folder has {code}. Fix: {fix}.")
