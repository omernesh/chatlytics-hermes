"""Under ``gateway.multiplex_profiles`` a profile reads its own settings, never the default profile's (#63).

The host's real secret scope: the process environment is the default profile's, the scope the second one's.
"""

from __future__ import annotations

import json
import re
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, List

import httpx
import pytest
import respx

from chatlytics_hermes import adapter as adapter_module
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


# --- every other setting of the adapter ------------------------------------------------------------

# name -> (the default profile's value, the second one's, the config key, the field, what each value reads as, built-in)
OTHERS = {
    "CHATLYTICS_SESSION": ("d-session", "o-session", "session", "session_name", ("d-session", "o-session"), None),
    "CHATLYTICS_INBOUND_MODE": ("longpoll", "webhook", "inbound_mode", "inbound_mode", ("longpoll", "webhook"), "webhook"),
    "CHATLYTICS_STATUS_EDIT_IN_PLACE": ("false", "true", "status_edit_in_place", "status_edit_in_place", (False, True), True),
    "CHATLYTICS_STATUS_BUBBLE_AFTER_S": ("7", "9", "status_bubble_after_s", "status_bubble_after_s", (7.0, 9.0), None),
    "CHATLYTICS_STATUS_BUBBLE_TEXT": ("default", "own", "status_bubble_text", "status_bubble_text", ("default", "own"), None),
    "CHATLYTICS_INJECT_SENDER_IDS": ("true", "false", "inject_sender_ids", "inject_sender_ids", (True, False), False),
    "CHATLYTICS_INJECT_MEDIA_MARKERS": ("true", "false", "inject_media_markers", "inject_media_markers", (True, False), False),
}


def _built(extra: Dict[str, Any], field: str) -> Any:
    return getattr(ChatlyticsAdapter(FakePlatformConfig(extra={"bot_token": "sk_bot_OWN", **extra})), field)


@pytest.mark.parametrize("name", list(OTHERS))
def test_every_other_setting_is_the_profiles_own(
    scopes: Any, profile: Any, monkeypatch: pytest.MonkeyPatch, name: str,
) -> None:
    theirs, own, key, field, (theirs_read, own_read), built_in = OTHERS[name]
    unset = _built({}, field)  # nothing set anywhere yet
    assert built_in is None or unset == built_in
    monkeypatch.setenv(name, theirs)
    assert _built({}, field) == theirs_read != unset  # the default profile, without a scope: its own value
    with profile({name: own}):
        assert _built({key: theirs}, field) == own_read
    with profile({}):
        assert _built({key: own}, field) == own_read
        assert _built({}, field) == unset


def test_the_media_wait_is_the_profiles_own(scopes: Any, profile: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    fields = [k for k in vars(ChatlyticsAdapter(FakePlatformConfig(extra={"bot_token": "b"}))) if "coalesce" in k]
    monkeypatch.setenv("CHATLYTICS_MEDIA_COALESCE_MS", "7000")

    def wait(extra: Dict[str, Any]) -> List[Any]:
        return [_built(extra, f) for f in fields if isinstance(_built(extra, f), (int, float))]

    theirs = wait({})
    with profile({"CHATLYTICS_MEDIA_COALESCE_MS": "3000"}):
        assert wait({}) != theirs
    with profile({}):
        assert wait({}) != theirs and wait({"media_coalesce_ms": 7000}) == theirs


def test_the_transport_warning_is_the_profiles_own(
    scopes: Any, profile: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("CHATLYTICS_TRANSPORT", "longpoll")
    with profile({}):
        _built({}, "bot_token")
        assert "longpoll" not in caplog.text
    _built({}, "bot_token")
    assert "transport 'longpoll' is ignored" in caplog.text  # the control


def test_a_profiles_upload_folders_are_its_own(
    scopes: Any, profile: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    theirs, own = tmp_path / "default", tmp_path / "own"
    monkeypatch.setenv("CHATLYTICS_UPLOAD_ALLOWED_ROOTS", str(theirs))
    assert _built({}, "upload_allowed_roots") == [theirs.resolve()]  # the default profile
    with profile({}):
        assert _built({}, "upload_allowed_roots") == []
        assert _built({}, "uploads_limited") is False  # no limit of its own, and not the default profile's
        assert _built({"upload_allowed_roots": str(own)}, "upload_allowed_roots") == [own.resolve()]
    with profile({"CHATLYTICS_UPLOAD_ALLOWED_ROOTS": str(own)}):
        assert _built({}, "upload_allowed_roots") == [own.resolve()]


async def test_a_separate_send_names_the_profiles_own_session(
    scopes: Any, profile: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CHATLYTICS_SESSION", "d-session")
    # Only an operator key names a session.
    key = {"bot_token": "", "api_key": "k", "home_channel": "yaml-home@g.us", "base_url": "https://yaml.example"}
    with profile({}):
        assert "session" not in await _sent(key, "https://yaml.example")
        assert (await _sent({**key, "session": "yaml"}, "https://yaml.example"))["session"] == "yaml"
    with profile({"CHATLYTICS_SESSION": "o-session"}):
        assert (await _sent({**key, "session": "yaml"}, "https://yaml.example"))["session"] == "o-session"


def test_the_adapter_reads_no_setting_past_the_host() -> None:
    source = Path(adapter_module.__file__).read_text("utf-8")
    assert not re.findall(r"os\.(?:getenv\(|environ(?:\.get\(|\[))\s*[\"']CHATLYTICS_\w+", source)
