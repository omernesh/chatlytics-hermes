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
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional

from ._version import __version__

logger = logging.getLogger("chatlytics_hermes.loaded")

_FILE = "chatlytics-running.json"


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


def _path() -> Path:
    from hermes_constants import get_hermes_home

    return Path(get_hermes_home()) / _FILE


def write_down() -> None:
    """The gateway's side, at connect. Never raises."""
    tmp = None
    try:
        path = _path()
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f"{_FILE}.")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"version": __version__, "code": CHECKSUM, "folder": str(FOLDER), "pid": os.getpid(),
                       "at": int(time.time())}, handle)
        os.replace(tmp, path)
    except Exception as exc:  # noqa: BLE001 -- only the doctor needs it
        logger.debug("could not write down the loaded code: %s", exc)
        if tmp is not None:
            with contextlib.suppress(OSError):
                os.unlink(tmp)


def _written_down() -> Dict[str, Any]:
    try:
        stored = json.loads(_path().read_text(encoding="utf-8"))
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
    ran, pid = _written_down(), _gateway_pid()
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
