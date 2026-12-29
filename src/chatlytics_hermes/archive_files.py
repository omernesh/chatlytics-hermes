"""A file of the summoned chat reaches the agent as a local file, not as an address it may not fetch.

``get_media_url`` answers a summon with a temporary address on the archive's storage. That address names the
archive, and a shell command that does is refused (``read_scope._TEXT_ROUTE_MARKS``), so the agent was told
where a file is and could not open it. The plugin fetches it instead and adds the local path to the result.

This is a ``transform_tool_result`` callback of its own. DO NOT fold it into ``read_scope.transform_tool_result``:
the host gives a callback a time limit (30 seconds by default), and then lets the result through and skips that
callback for a minute. A slow download would switch off the check that keeps other chats' rows out.
"""

from __future__ import annotations

import json
import logging
import mimetypes
import re
import time
from typing import Any, Dict, List, Mapping, Optional
from urllib.parse import urlsplit

import httpx

from . import pictures, read_scope
from .host_names import host_attr

logger = logging.getLogger(__name__)

# All files of one call together. Only this turn waits for it, unlike pictures.BUDGET_S.
BUDGET_S = 20.0
_STALL_S = 5.0
_AGENT_PATH = ("terminal_backends.credential_files", "tools.credential_files")
_SUFFIX = re.compile(r"\.[A-Za-z0-9]{1,8}\Z")
_SAVED = (
    "The file is saved on this machine at local_path. Open it there. Do not download media_url: on this turn "
    "that is refused."
)


def _get(url: str, deadline: float) -> "tuple[bytes, str]":
    """The file's bytes and type. One more try after a failure that may pass."""
    problem = pictures._LATER
    for attempt in range(2):
        if attempt:
            time.sleep(pictures._RETRY_AFTER_S)
        left = deadline - time.monotonic()
        if left <= 0:
            raise pictures._NoFile("it took too long to load")
        try:
            # A link that lasts (/m/<token>) redirects to the storage. No credential is sent to either.
            with httpx.stream("GET", url, timeout=min(_STALL_S, left), follow_redirects=True) as resp:
                if resp.status_code == 200:
                    data = bytearray()
                    for chunk in resp.iter_bytes():
                        data += chunk
                        if len(data) > pictures.MAX_BYTES:
                            raise pictures._NoFile("it is too large")
                        if time.monotonic() > deadline:
                            raise pictures._NoFile("it took too long to load")
                    return bytes(data), resp.headers.get("content-type", "")
                problem = f"the archive refused it, HTTP {resp.status_code}"
                if resp.status_code != 429 and resp.status_code < 500:
                    break
        except (httpx.HTTPError, httpx.InvalidURL) as exc:  # its text may hold the address
            logger.debug("summon file: download raised %s", type(exc).__name__)
            problem = pictures._LATER
    raise pictures._NoFile(problem)


def _agent_path(path: str) -> str:
    """The path as the agent's tools see it, when the host runs them in a sandbox."""
    try:
        visible = host_attr(_AGENT_PATH, "to_agent_visible_cache_path")
    except ImportError:
        return path
    seen = visible(path)
    if not seen:
        raise pictures._NoFile("the sandbox of this agent can't see it")
    return seen


def _save(row: Mapping[str, Any], deadline: float) -> str:
    size = row.get("file_size")
    if isinstance(size, (int, float)) and size > pictures.MAX_BYTES:
        raise pictures._NoFile("it is too large")
    data, served_as = _get(row["media_url"], deadline)
    declared = row.get("mime_type")
    mime = (declared if isinstance(declared, str) and declared else served_as).partition(";")[0].strip().lower()
    # Only the ending of the sender's file name: the path goes into shell commands and through _TEXT_ROUTE_MARKS.
    ending = _SUFFIX.search(str(row.get("original_filename") or ""))
    kind = "video" if mime.startswith("video/") else "document"
    path, _ = pictures.store(data, mime, kind, suffix=ending.group(0) if ending else "")
    return _agent_path(path)


def _has_address(row: Mapping[str, Any]) -> bool:
    url = row.get("media_url")
    try:
        return isinstance(url, str) and urlsplit(url).scheme in ("http", "https")
    except ValueError:
        return False


def _with_payload(result: Any, payload: Dict[str, Any]) -> str:
    """``result`` as the host gave it, with ``payload`` in the place ``read_scope._payload`` read it from."""
    outer = json.loads(result) if isinstance(result, str) else dict(result)
    if isinstance(outer.get("result"), str):
        payload = {**outer, "result": json.dumps(payload, ensure_ascii=False)}
    elif isinstance(outer.get("result"), dict):
        payload = {**outer, "result": payload}
    return json.dumps(payload, ensure_ascii=False)


def transform_tool_result(
    tool_name: Any = "", result: Any = None, session_id: Any = "", task_id: Any = "", **_: Any
) -> Optional[str]:
    """hermes-agent ``transform_tool_result``: a summon's ``get_media_url`` result, with the files on this machine.

    ``pre_tool_call`` has let this call through, so its ids are of the summoned chat. The address is taken from
    the result of that call and from nowhere else. Never raises: without a file the result stays as it is.
    """
    try:
        if read_scope._lextrove_tool(tool_name) != "get_media_url" or not read_scope._on_limited_server(tool_name):
            return None
        scope = read_scope._scope_for(session_id, task_id)
        if scope is None or scope.kind != read_scope.KIND_SUMMON or scope.session is None:
            return None
        # The check's own callback answers this result. The host runs this one too.
        if read_scope._result_problem("get_media_url", result, scope):
            return None
        payload = read_scope._payload(result)
        rows: List[Any] = [row for row in read_scope._rows(payload) if _has_address(row)]
        if not rows:
            return None
        began = time.monotonic()
        saved = 0
        for row in rows:
            try:
                row["local_path"] = _save(row, began + BUDGET_S)
                saved += 1
            except pictures._NoFile as exc:
                logger.warning("chatlytics#956: summon file not loaded scope=%s: %s", scope.key, exc)
                row["local_path_error"] = f"This file could not be loaded: {exc}."
            except Exception as exc:  # noqa: BLE001 -- a full disk or host drift must not cost the result
                logger.warning("chatlytics#956: summon file not stored scope=%s: %s", scope.key, type(exc).__name__)
                row["local_path_error"] = "This file could not be stored on this machine."
        if saved:
            payload["note_on_files"] = _SAVED
        logger.info("chatlytics#956: summon files saved scope=%s count=%d of=%d seconds=%.1f",
                    scope.key, saved, len(rows), time.monotonic() - began)
        return _with_payload(result, payload)
    except Exception as exc:  # noqa: BLE001 -- see the docstring; its text may hold the address
        logger.warning("chatlytics#956: summon files not added: %s", type(exc).__name__)
        return None
