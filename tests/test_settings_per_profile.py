"""Under ``gateway.multiplex_profiles`` a profile reads its own settings, never the default profile's (#63).

The host's real secret scope: the process environment is the default profile's, the scope the second one's.
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from typing import Any, Dict, Iterator

import httpx
import pytest
import respx

from chatlytics_hermes.adapter import ChatlyticsAdapter, _env_enablement, _standalone_send
from tests._fixtures import FakePlatformConfig

DEFAULTS = {
    "CHATLYTICS_BASE_URL": "https://default.example",
    "CHATLYTICS_ACCOUNT_ID": "default-account",
    "CHATLYTICS_HOME_CHANNEL": "default-home@g.us",
    "CHATLYTICS_HOME_CHANNEL_NAME": "Default home",
    "CHATLYTICS_WEBHOOK_HOST": "10.0.0.1",
    "CHATLYTICS_WEBHOOK_PORT": "9001",
    "CHATLYTICS_WEBHOOK_PATH": "/default",
}
OWN = {
    "CHATLYTICS_BASE_URL": "https://own.example",
    "CHATLYTICS_ACCOUNT_ID": "own-account",
    "CHATLYTICS_HOME_CHANNEL": "own-home@g.us",
    "CHATLYTICS_HOME_CHANNEL_NAME": "Own home",
    "CHATLYTICS_WEBHOOK_HOST": "10.0.0.2",
    "CHATLYTICS_WEBHOOK_PORT": "9002",
    "CHATLYTICS_WEBHOOK_PATH": "/own",
}
FIELDS = ("base_url", "account_id", "home_channel", "webhook_host", "webhook_port", "webhook_path")


@pytest.fixture
def scopes(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    """The host's scope module, multiplexing on, with the default profile's settings in the environment."""
    module = pytest.importorskip("agent.secret_scope", reason="this host has no profile scopes")
    for name, value in DEFAULTS.items():
        monkeypatch.setenv(name, value)
    before = module.is_multiplex_active()
    module.set_multiplex_active(True)
    yield module
    module.set_multiplex_active(before)


@pytest.fixture
def profile(scopes: Any) -> Any:
    """``with profile(env)``: the second profile's scope. Entered in the test, whose context it belongs to."""

    @contextmanager
    def enter(env: Dict[str, str]) -> Iterator[None]:
        token = scopes.set_secret_scope(env)
        try:
            yield
        finally:
            scopes.reset_secret_scope(token)

    return enter


def _settings(extra: Dict[str, Any]) -> Dict[str, Any]:
    adapter = ChatlyticsAdapter(FakePlatformConfig(extra={"bot_token": "sk_bot_OWN", **extra}))
    return {field: getattr(adapter, field) for field in FIELDS}


async def _sent(extra: Dict[str, Any], base_url: str) -> Dict[str, Any]:
    with respx.mock(base_url=base_url) as router:
        route = router.post("/api/v1/send").mock(return_value=httpx.Response(200, json={"success": True}))
        result = await _standalone_send("hi", pconfig=FakePlatformConfig(extra={"bot_token": "sk_bot_OWN", **extra}))
    assert result.get("success") is True, result
    return json.loads(route.calls.last.request.content)


async def test_a_profile_uses_its_own_environment(profile: Any) -> None:
    with profile(OWN):
        assert _settings({"base_url": "https://yaml.example"}) == {
            "base_url": "https://own.example", "account_id": "own-account", "home_channel": "own-home@g.us",
            "webhook_host": "10.0.0.2", "webhook_port": 9002, "webhook_path": "/own",
        }
        assert _env_enablement() == {"home_channel": {"chat_id": "own-home@g.us", "name": "Own home"}}
        assert await _sent({}, "https://own.example") == {"chatId": "own-home@g.us", "text": "hi", "accountId": "own-account"}


async def test_then_its_own_config(profile: Any) -> None:
    with profile({}):
        extra = {
            "base_url": "https://yaml.example", "account_id": "yaml-account", "home_channel": "yaml-home@g.us",
            "webhook_host": "10.0.0.3", "webhook_port": 9003, "webhook_path": "/yaml",
        }
        assert _settings(extra) == extra
        assert await _sent(extra, "https://yaml.example") == {
            "chatId": "yaml-home@g.us", "text": "hi", "accountId": "yaml-account",
        }


async def test_then_the_built_in_default(profile: Any) -> None:
    with profile({}):
        assert _settings({}) == {
            "base_url": "https://node.chatlytics.ai", "account_id": None, "home_channel": None,
            "webhook_host": "0.0.0.0", "webhook_port": 8765, "webhook_path": "/webhook",
        }
        assert _env_enablement() is None
        # No chat of its own: nothing is sent, least of all to the default profile's.
        result = await _standalone_send("hi", pconfig=FakePlatformConfig(extra={"bot_token": "sk_bot_OWN"}))
        assert "target chat" in result["error"]


def test_the_default_profile_still_reads_the_environment(scopes: Any) -> None:
    # It runs without a scope, where the host's plain lookup raises.
    assert _settings({"base_url": "https://yaml.example"})["base_url"] == "https://default.example"
    assert _env_enablement() == {"home_channel": {"chat_id": "default-home@g.us", "name": "Default home"}}


def test_a_home_channel_without_a_name_is_named_by_its_id(profile: Any) -> None:
    with profile({"CHATLYTICS_HOME_CHANNEL": "own-home@g.us"}):
        assert _env_enablement() == {"home_channel": {"chat_id": "own-home@g.us", "name": "own-home@g.us"}}
