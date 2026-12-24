"""Thin async HTTP client for the Chatlytics REST gateway.

Centralizes auth header injection, base URL, and timeout so the
adapter and (future HERMES-04) media handlers share one transport
surface.  The class is async-context-manager compatible (``__aenter__``
/ ``__aexit__``) so future call-sites can use ``async with`` blocks
when a short-lived client is preferable to the adapter-owned shared
instance.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
from typing import Any, Dict, Optional

import httpx

from ._version import __version__

logger = logging.getLogger("chatlytics_hermes.client")

DEFAULT_TIMEOUT_SECONDS: float = 30.0
# User-Agent is derived from ``_version.__version__`` (the package's ``__version__``), so it cannot
# go stale. History: stuck at 2.0.0, then at 5.0.3 through four releases, while it was hand-edited.
USER_AGENT: str = f"chatlytics-hermes/{__version__}"


class ChatlyticsClient:
    """Async wrapper around ``httpx.AsyncClient`` with Bearer auth + timeout."""

    def __init__(
        self,
        base_url: str = "https://node.chatlytics.ai",
        api_key: str = "",
        *,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        user_agent: str = USER_AGENT,
    ) -> None:
        # v4.1.0: base_url defaults to the public DNS name for token-only
        # onboarding. An omitted/None URL falls back to the default; only an
        # explicitly-passed empty string still raises.
        if base_url is None:
            base_url = "https://node.chatlytics.ai"
        if not base_url:
            raise ValueError("ChatlyticsClient requires a non-empty base_url")
        if not api_key:
            raise ValueError("ChatlyticsClient requires a non-empty api_key")

        self.base_url: str = base_url.rstrip("/")
        self._api_key: str = api_key
        self.timeout: float = float(timeout)
        self._headers: Dict[str, str] = {
            "Authorization": f"Bearer {api_key}",
            "User-Agent": user_agent,
            "Accept": "application/json",
        }

        # One ``httpx.AsyncClient`` per event loop: its connection pool belongs to the loop that first
        # uses it. The gateway runs on one loop and hermes-agent runs tools on others.
        #
        # DO NOT go back to one shared client that is rebuilt when the loop changes. Every tool call then
        # closed the gateway's client while its requests were waiting: a plain one failed with ReadError,
        # and a slow send could end as "not known whether it arrived". See tests/test_client_loops.py.
        self._clients: Dict[asyncio.AbstractEventLoop, httpx.AsyncClient] = {}
        self._lock = threading.Lock()
        self._closed = False

    # --- internal: loop-aware client accessor ------------------------

    def _build_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self.base_url,
            timeout=self.timeout,
            headers=dict(self._headers),
        )

    def _get_client(self) -> httpx.AsyncClient:
        """The client of the running loop, built on its first request."""
        loop = asyncio.get_running_loop()
        with self._lock:
            client = self._clients.get(loop)
            if client is None or client.is_closed:
                # A closed loop can't close its client any more: drop it, or every short-lived tool loop leaks one.
                self._clients = {k: c for k, c in self._clients.items() if not k.is_closed()}
                client = self._clients[loop] = self._build_client()
            self._closed = False
            return client

    # --- lifecycle ---------------------------------------------------

    async def aclose(self) -> None:
        """Close the clients of every loop (idempotent). Each one is closed on its own loop."""
        current = asyncio.get_running_loop()
        with self._lock:
            clients, self._clients, self._closed = self._clients, {}, True
        mine = clients.pop(current, None)
        for loop, client in clients.items():
            # A stopped loop never runs this, and a closed one refuses it: garbage collection is all that's left.
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(lambda c=client, on=loop: on.create_task(c.aclose()))
        if mine is not None:
            await mine.aclose()

    async def __aenter__(self) -> "ChatlyticsClient":
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.aclose()

    @property
    def is_closed(self) -> bool:
        return self._closed

    # --- verbs -------------------------------------------------------

    async def get(
        self,
        path: str,
        *,
        params: Optional[Dict[str, Any]] = None,
        timeout: Any = httpx.USE_CLIENT_DEFAULT,
    ) -> httpx.Response:
        """GET ``{base_url}{path}`` with optional query params.

        ``timeout`` defaults to ``httpx.USE_CLIENT_DEFAULT`` so existing
        callers keep the client-level :data:`DEFAULT_TIMEOUT_SECONDS`.
        """
        return await self._get_client().get(path, params=params, timeout=timeout)

    async def post(
        self,
        path: str,
        *,
        json: Optional[Dict[str, Any]] = None,
        timeout: Any = httpx.USE_CLIENT_DEFAULT,
        headers: Optional[Dict[str, str]] = None,
    ) -> httpx.Response:
        """POST ``{base_url}{path}`` with a JSON body."""
        return await self._get_client().post(path, json=json, timeout=timeout, headers=headers)

    async def request(
        self,
        method: str,
        path: str,
        *,
        json: Optional[Dict[str, Any]] = None,
        params: Optional[Dict[str, Any]] = None,
    ) -> httpx.Response:
        """Generic verb (PUT / PATCH / DELETE) against ``{base_url}{path}``."""
        return await self._get_client().request(method, path, json=json, params=params)

    async def post_multipart(
        self,
        path: str,
        *,
        files: Dict[str, Any],
        data: Optional[Dict[str, Any]] = None,
    ) -> httpx.Response:
        """POST ``{base_url}{path}`` as ``multipart/form-data``.

        ``files`` is forwarded to ``httpx.AsyncClient.post`` -- callers
        pass ``{"file": (filename, content_bytes, content_type)}`` for the
        Chatlytics upload endpoint contract.  ``data`` is optional
        non-file form fields.
        """
        return await self._get_client().post(path, files=files, data=data or {})

    # --- HERMES-04 helpers ------------------------------------------------

    async def send_media(self, payload: Dict[str, Any]) -> httpx.Response:
        """POST ``/api/v1/send-media`` with a JSON ``payload``.

        Thin wrapper kept separate from :meth:`post` so future media
        helpers (signed-upload buckets, retry shims) can subclass-override
        without re-implementing the JSON post path.
        """
        return await self._get_client().post("/api/v1/send-media", json=payload)

    async def upload_file(
        self,
        filename: str,
        content: bytes,
        content_type: str = "application/octet-stream",
    ) -> httpx.Response:
        """POST ``/api/v1/upload`` as multipart/form-data; returns the raw response.

        The Chatlytics upload endpoint responds with JSON ``{"url": "..."}``;
        callers reference that URL in subsequent ``send_media`` payloads as
        the ``mediaUrl`` field.  This wrapper does not parse the response --
        the adapter does, so the unit-test surface can stay close to the
        wire-level shape.
        """
        return await self.post_multipart(
            "/api/v1/upload",
            files={"file": (filename, content, content_type)},
        )
