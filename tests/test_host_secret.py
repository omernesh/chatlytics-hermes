"""_host_secret resolution (#62 review rounds 1-2).

get_scoped_secret returning a value OR None is the host's answer (None on purpose for a secondary
profile's missing key: it must never see another profile's env). Only ImportError / UnscopedSecretError
move on to agent.secret_scope.get_secret, then os.getenv.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import sys
import types

import httpx
import pytest
import respx
from aiohttp.test_utils import unused_port

from chatlytics_hermes import adapter, read_scope
from tests._fixtures import FakePlatformConfig

NAME = "CHATLYTICS_WEBHOOK_SECRET"
SCOPED = ("gateway.platforms._shared", "get_scoped_secret")
PLAIN = ("agent.secret_scope", "get_secret")


class UnscopedSecretError(RuntimeError):
    """Stand-in for the host's error when no secret scope is bound (default profile, multiplexed)."""


def _fake(monkeypatch, where, fn):
    module, attr = where
    parts = module.split(".")
    for i in range(1, len(parts)):
        pkg = ".".join(parts[:i])
        monkeypatch.setitem(sys.modules, pkg, sys.modules.get(pkg) or types.ModuleType(pkg))
    mod = types.ModuleType(module)
    setattr(mod, attr, fn)
    if module == "agent.secret_scope":
        mod.UnscopedSecretError = UnscopedSecretError
    monkeypatch.setitem(sys.modules, module, mod)


def _absent(monkeypatch, where):
    monkeypatch.setitem(sys.modules, where[0], None)  # import raises ImportError


def _unscoped(_name):
    raise UnscopedSecretError(_name)


def test_scoped_answer_is_final(monkeypatch):
    monkeypatch.setenv(NAME, "from-env")
    _fake(monkeypatch, SCOPED, lambda n: "scoped")
    _fake(monkeypatch, PLAIN, lambda n: "plain")
    assert adapter._host_secret(NAME) == "scoped"


def test_scoped_none_is_final_not_the_default_profiles_env(monkeypatch):
    """Secondary profile: the host answers None on purpose; the default profile's env must not leak in."""
    monkeypatch.setenv(NAME, "default-profile-secret")
    _fake(monkeypatch, SCOPED, lambda n: None)
    _fake(monkeypatch, PLAIN, lambda n: "plain")
    assert adapter._host_secret(NAME) is None


def test_import_error_falls_back_to_get_secret_then_env(monkeypatch):
    monkeypatch.setenv(NAME, "from-env")
    _absent(monkeypatch, SCOPED)
    _fake(monkeypatch, PLAIN, lambda n: "plain")
    assert adapter._host_secret(NAME) == "plain"
    _absent(monkeypatch, PLAIN)
    assert adapter._host_secret(NAME) == "from-env"


def test_unscoped_error_moves_to_the_next_step(monkeypatch):
    monkeypatch.setenv(NAME, "from-env")
    _fake(monkeypatch, SCOPED, _unscoped)
    _fake(monkeypatch, PLAIN, lambda n: "plain")
    assert adapter._host_secret(NAME) == "plain"
    _fake(monkeypatch, PLAIN, _unscoped)
    assert adapter._host_secret(NAME) == "from-env"  # default profile, unscoped: env is its own


def test_other_errors_are_not_swallowed(monkeypatch):
    monkeypatch.setenv(NAME, "from-env")

    def boom(_n):
        raise ValueError("bug")

    _fake(monkeypatch, SCOPED, boom)
    with pytest.raises(ValueError):
        adapter._host_secret(NAME)


def test_nothing_configured_anywhere_is_empty_like_main(monkeypatch):
    monkeypatch.delenv(NAME, raising=False)
    _fake(monkeypatch, SCOPED, _unscoped)
    _fake(monkeypatch, PLAIN, _unscoped)
    assert not adapter._host_secret(NAME)


def test_secondary_profile_uses_its_own_config_not_the_default_profiles_env(monkeypatch):
    monkeypatch.setenv("CHATLYTICS_BOT_TOKEN", "sk_bot_DEFAULT")
    monkeypatch.setenv(NAME, "default-webhook-secret")
    _fake(monkeypatch, SCOPED, lambda n: None)
    a = adapter.ChatlyticsAdapter(
        FakePlatformConfig(extra={"bot_token": "sk_bot_OWN", "webhook_secret": "own-secret"})
    )
    assert a.bot_token == "sk_bot_OWN"
    assert a.webhook_secret == "own-secret"


def test_unset_optional_keys_do_not_warn(monkeypatch, caplog):
    monkeypatch.delenv("CHATLYTICS_API_KEY", raising=False)
    _fake(monkeypatch, SCOPED, _unscoped)
    _fake(monkeypatch, PLAIN, _unscoped)
    with caplog.at_level("WARNING"):
        adapter._host_secret("CHATLYTICS_API_KEY")
        adapter._host_secret("CHATLYTICS_EXTRA_BOT_TOKENS")
    assert not [r for r in caplog.records if r.levelname in ("WARNING", "ERROR")]


async def test_webhook_secret_rejects_unsigned_accepts_signed(monkeypatch):
    """Real verification path with the secret resolved while the host lookup says 'unscoped'."""
    monkeypatch.setenv(NAME, "s3cret")
    _fake(monkeypatch, SCOPED, _unscoped)
    _fake(monkeypatch, PLAIN, _unscoped)
    base = "https://gateway.test.chatlytics.ai"
    a = adapter.ChatlyticsAdapter(
        FakePlatformConfig(
            extra={
                "base_url": base,
                "api_key": "k",
                "webhook_host": "127.0.0.1",
                "webhook_port": unused_port(),
                "webhook_path": "/webhook",
            }
        )
    )
    assert a.webhook_secret == "s3cret"
    seen = []

    async def rec(event):
        seen.append(event)

    a.handle_message = rec
    body = json.dumps({"chatId": "120363100000000000@g.us", "text": "hi"}).encode()
    url = f"http://{a.webhook_host}:{a.webhook_port}/webhook"
    with respx.mock(assert_all_called=False) as router:
        router.get(f"{base}/health").mock(return_value=httpx.Response(200, json={}))
        router.route().pass_through()
        await a.connect()
        try:
            async with httpx.AsyncClient(timeout=5.0) as c:
                bad = await c.post(url, content=body, headers={"Content-Type": "application/json"})
                sig = hmac.new(b"s3cret", body, hashlib.sha256).hexdigest()
                ok = await c.post(
                    url, content=body,
                    headers={"Content-Type": "application/json", "X-Chatlytics-Signature": sig},
                )
        finally:
            await a.disconnect()
    assert bad.status_code == 401
    assert ok.status_code == 200
    assert len(seen) == 1


def test_read_scope_strict_helper_is_distinct_and_raises(monkeypatch):
    assert not hasattr(read_scope, "_host_secret")
    _fake(monkeypatch, PLAIN, _unscoped)
    with pytest.raises(UnscopedSecretError):
        read_scope._host_secret_strict("X")
