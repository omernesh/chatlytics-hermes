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
from typing import Any, AsyncIterator, Dict, List, Optional, Tuple

import httpx

from .burst_cap import Pace

from ._version import __version__

logger = logging.getLogger("chatlytics_hermes.client")

DEFAULT_TIMEOUT_SECONDS: float = 30.0
# User-Agent is derived from ``_version.__version__`` (the package's ``__version__``), so it cannot
# go stale. History: stuck at 2.0.0, then at 5.0.3 through four releases, while it was hand-edited.
USER_AGENT: str = f"chatlytics-hermes/{__version__}"


class BodyTooLarge(Exception):
    """An answer of :meth:`ChatlyticsClient.get_limited` was longer than allowed."""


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
        self.media_paused_until: Dict[str, float] = {}  # by media type, time.monotonic(); see pictures.py
        self.media_held: List[Tuple[float, float]] = []  # when each recent download ended, and how long it took
        self.pace = Pace()
        self._headers: Dict[str, str] = {
            "Authorization": f"Bearer {api_key}",
            "User-Agent": user_agent,
            "Accept": "application/json",
        }

        # An ``httpx.AsyncClient`` belongs to the event loop that uses it. The gateway builds this object on its
        # own loop, which gets one lasting client. hermes-agent runs tools on other loops: each request there
        # opens and closes a client of its own.
        #
        # DO NOT share one client between loops: rebuilding it for a tool call closed the gateway's client while
        # its requests were waiting. DO NOT keep a client per loop either: hermes-agent 1.0.8 leaves most tool
        # loops unclosed, and each one kept here stayed in memory with its sockets. See tests/test_client_loops.py.
        try:
            self._home: Optional[asyncio.AbstractEventLoop] = asyncio.get_running_loop()
        except RuntimeError:
            self._home = None
        self._client: Optional[httpx.AsyncClient] = None
        self._closed = False

    # --- internal: loop-aware client accessor ------------------------

    def _build_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self.base_url,
            timeout=self.timeout,
            headers=dict(self._headers),
        )

    @contextlib.asynccontextmanager
    async def _http(self) -> AsyncIterator[httpx.AsyncClient]:
        """The client for one request on the running loop. Read the whole answer before leaving the block."""
        if asyncio.get_running_loop() is not self._home:
            async with self._build_client() as client:
                yield client
            return
        self._closed = False
        if self._client is None or self._client.is_closed:
            self._client = self._build_client()
        yield self._client

    # --- lifecycle ---------------------------------------------------

    async def aclose(self) -> None:
        """Close the gateway's client, on its own loop (idempotent)."""
        client, self._client, self._closed = self._client, None, True
        if client is None or self._home is None:
            return
        if asyncio.get_running_loop() is self._home:
            await client.aclose()
            return
        with contextlib.suppress(RuntimeError):  # the loop has ended, and its connections with it
            self._home.call_soon_threadsafe(lambda: self._home.create_task(client.aclose()))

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
        async with self._http() as client:
            return await client.get(path, params=params, timeout=timeout)

    async def get_limited(self, path: str, *, max_bytes: int) -> Tuple[int, str, bytes]:
        """GET a file: ``(status, content type, body)``. The body is read only on a 200, and never beyond
        ``max_bytes`` (:class:`BodyTooLarge`). Redirects are not followed: the token stays with this server."""
        async with self._http() as client, client.stream(
            "GET", path, headers={"Accept": "*/*"}, follow_redirects=False,
        ) as resp:
            content_type = resp.headers.get("content-type", "")
            if resp.status_code != 200:
                return resp.status_code, content_type, b""
            data = bytearray()
            async for chunk in resp.aiter_bytes():
                data += chunk
                if len(data) > max_bytes:
                    raise BodyTooLarge
            return 200, content_type, bytes(data)

    async def post(
        self,
        path: str,
        *,
        json: Optional[Dict[str, Any]] = None,
        timeout: Any = httpx.USE_CLIENT_DEFAULT,
        headers: Optional[Dict[str, str]] = None,
    ) -> httpx.Response:
        """POST ``{base_url}{path}`` with a JSON body."""
        async with self._http() as client:
            return await client.post(path, json=json, timeout=timeout, headers=headers)

    async def request(
        self,
        method: str,
        path: str,
        *,
        json: Optional[Dict[str, Any]] = None,
        params: Optional[Dict[str, Any]] = None,
    ) -> httpx.Response:
        """Generic verb (PUT / PATCH / DELETE) against ``{base_url}{path}``."""
        async with self._http() as client:
            return await client.request(method, path, json=json, params=params)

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
        async with self._http() as client:
            return await client.post(path, files=files, data=data or {})

    # --- HERMES-04 helpers ------------------------------------------------

    async def send_media(self, payload: Dict[str, Any]) -> httpx.Response:
        """POST ``/api/v1/send-media`` with a JSON ``payload``.

        Thin wrapper kept separate from :meth:`post` so future media
        helpers (signed-upload buckets, retry shims) can subclass-override
        without re-implementing the JSON post path.
        """
        async with self._http() as client:
            return await client.post("/api/v1/send-media", json=payload)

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
