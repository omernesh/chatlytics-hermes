"""Shared test helpers for chatlytics-hermes tests.

This module consolidates copy-pasted test shims that appeared across
8 test files in the v2.0 milestone. Phase 11 (HERMES-11) carved this
out as part of test-infra cleanup (PR-review INFO-02).
"""
from __future__ import annotations

import hashlib
import hmac
import time
from typing import Any, Dict


class FakePlatformConfig:
    """Minimal PlatformConfig stand-in for tests.

    The adapter only reads ``getattr(config, "extra", {})`` plus the
    convenience attributes set below. A namespace-like object is
    sufficient and keeps tests insulated from upstream PlatformConfig
    schema churn.
    """

    def __init__(self, extra: Dict[str, Any]) -> None:
        self.extra = extra
        self.enabled = True
        self.name = "chatlytics"
        self.token = None
        self.api_key = extra.get("api_key")
        self.home_channel = extra.get("home_channel")


# Hermes 0.23.1's ``GatewayRunner._set_session_env`` reads the turn's actor off the session context
# (``actor_user_id`` / ``actor_user_name`` / ``turn_event``, defaulting to None on the real
# ``SessionContext``). A stand-in context handed to the real host must carry them too; ``None`` is
# the host's own default and means "the route's user". Older hosts ignore the extra attributes.
HOST_TURN_ACTOR = {"actor_user_id": None, "actor_user_name": None, "turn_event": None}


def signed_headers(secret: str, body: bytes, at: Any = None) -> Dict[str, str]:
    """The signature headers chatlytics puts on a webhook sent at ``at`` (Unix seconds; now)."""
    stamp = str(int(time.time()) if at is None else at)

    def sign(data: bytes) -> str:
        return "sha256=" + hmac.new(secret.encode(), data, hashlib.sha256).hexdigest()

    return {
        "X-Chatlytics-Timestamp": stamp,
        "X-Chatlytics-Signature": sign(body),
        "X-Chatlytics-Signature-V2": sign(stamp.encode() + b"." + body),
    }
