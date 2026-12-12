"""_host_secret resolution: get_scoped_secret -> agent.secret_scope.get_secret -> os.getenv (#62 review)."""

from __future__ import annotations

import sys
import types

import pytest

from chatlytics_hermes import adapter, read_scope

NAME = "CHATLYTICS_WEBHOOK_SECRET"


def _fake(monkeypatch, module, attr, fn):
    parts = module.split(".")
    for i in range(1, len(parts) + 1):
        monkeypatch.setitem(sys.modules, ".".join(parts[:i]), sys.modules.get(".".join(parts[:i])) or types.ModuleType(".".join(parts[:i])))
    mod = types.ModuleType(module)
    setattr(mod, attr, fn)
    monkeypatch.setitem(sys.modules, module, mod)


def _absent(monkeypatch, module):
    monkeypatch.setitem(sys.modules, module, None)  # import raises ImportError


def _boom(_name):
    raise RuntimeError("no profile bound")


def test_scoped_secret_wins(monkeypatch):
    monkeypatch.setenv(NAME, "from-env")
    _fake(monkeypatch, "gateway.platforms._shared", "get_scoped_secret", lambda n: "scoped")
    _fake(monkeypatch, "agent.secret_scope", "get_secret", lambda n: "plain")
    assert adapter._host_secret(NAME) == "scoped"


def test_scoped_raises_falls_through_to_get_secret(monkeypatch):
    monkeypatch.setenv(NAME, "from-env")
    _fake(monkeypatch, "gateway.platforms._shared", "get_scoped_secret", _boom)
    _fake(monkeypatch, "agent.secret_scope", "get_secret", lambda n: "plain")
    assert adapter._host_secret(NAME) == "plain"


def test_both_raise_falls_through_to_environment(monkeypatch):
    """Default profile under multiplexing: the host raises, the secret must not vanish (fail-open on webhook)."""
    monkeypatch.setenv(NAME, "from-env")
    _fake(monkeypatch, "gateway.platforms._shared", "get_scoped_secret", _boom)
    _fake(monkeypatch, "agent.secret_scope", "get_secret", _boom)
    assert adapter._host_secret(NAME) == "from-env"


def test_both_absent_uses_environment(monkeypatch):
    monkeypatch.setenv(NAME, "from-env")
    _absent(monkeypatch, "gateway.platforms._shared")
    _absent(monkeypatch, "agent.secret_scope")
    assert adapter._host_secret(NAME) == "from-env"


def test_nothing_configured_anywhere_is_none_like_main(monkeypatch):
    monkeypatch.delenv(NAME, raising=False)
    _fake(monkeypatch, "gateway.platforms._shared", "get_scoped_secret", _boom)
    _fake(monkeypatch, "agent.secret_scope", "get_secret", _boom)
    assert not adapter._host_secret(NAME)


def test_configured_webhook_secret_still_verifies_when_host_lookup_raises(monkeypatch):
    monkeypatch.setenv(NAME, "s3cret")
    monkeypatch.setenv("CHATLYTICS_BOT_TOKEN", "sk_bot_x")
    _fake(monkeypatch, "gateway.platforms._shared", "get_scoped_secret", _boom)
    _fake(monkeypatch, "agent.secret_scope", "get_secret", _boom)
    from gateway.config import PlatformConfig

    a = adapter.ChatlyticsAdapter(PlatformConfig(enabled=True, extra={}))
    assert a.webhook_secret == "s3cret"
    assert a.bot_token == "sk_bot_x"


def test_read_scope_strict_helper_is_distinct_and_raises(monkeypatch):
    """read_scope must fail closed (the limited key), so its helper is deliberately strict and named so."""
    assert not hasattr(read_scope, "_host_secret")
    _fake(monkeypatch, "agent.secret_scope", "get_secret", _boom)
    with pytest.raises(RuntimeError):
        read_scope._host_secret_strict("X")
