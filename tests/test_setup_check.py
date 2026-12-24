"""`hermes chatlytics doctor`, and the warning for a bot that can't receive (issues #107 and #108)."""

from __future__ import annotations

import argparse
import logging
from pathlib import Path
from typing import Any, List

import httpx
import pytest
import respx

from chatlytics_hermes import doctor as doctor_mod
from chatlytics_hermes import register
from chatlytics_hermes.diagnostics import inbound_warning
from tests.test_media import adapter  # noqa: F401
from tests.test_media import BASE_URL

pytest.importorskip("hermes_cli.config")
NAMES = ("CHATLYTICS_BOT_TOKEN", "CHATLYTICS_API_KEY", "CHATLYTICS_BASE_URL", "CHATLYTICS_INBOUND_MODE")


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name in NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    plugin = tmp_path / "plugins" / "chatlytics"
    plugin.mkdir(parents=True)
    (plugin / "__init__.py").write_text("")
    return tmp_path


def _doctor(me: Any) -> "tuple[int, str, List[httpx.Request]]":
    lines: List[str] = []
    with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
        router.get("/health").mock(return_value=httpx.Response(200, json={}))
        router.get("/api/v1/bot/me").mock(return_value=httpx.Response(200, json=me))
        router.get("/api/v1/bot/stream").mock(return_value=httpx.Response(426))
        code = doctor_mod.doctor(print_fn=lines.append)
        return code, "\n".join(lines), [call.request for call in router.calls]


def test_the_doctor_reads_the_profiles_env_file(home: Path) -> None:
    (home / ".env").write_text(f"CHATLYTICS_BOT_TOKEN=sk_bot_file\nCHATLYTICS_BASE_URL={BASE_URL}\n")
    code, report, requests = _doctor({"name": "Bot", "webhook_url": None})
    assert code == 0, report
    assert {r.headers["authorization"] for r in requests} == {"Bearer sk_bot_file"}
    assert "sk_bot_file" not in report


@pytest.mark.parametrize("nested", [True, False])
def test_the_doctor_reads_config_yaml(home: Path, nested: bool) -> None:
    settings = {"bot_token": "sk_bot_yaml", "base_url": BASE_URL, "inbound_mode": "longpoll"}
    pad = "      " if nested else "    "
    body = "".join(f"{pad}{k}: {v}\n" for k, v in settings.items()) + f'{pad}allow_admin_from: ["15550001111@c.us"]\n'
    (home / "config.yaml").write_text("platforms:\n  chatlytics:\n" + ("    extra:\n" if nested else "") + body)
    code, report, requests = _doctor({"name": "Bot", "webhook_url": None})
    assert code == 0, report
    assert requests[0].headers["authorization"] == "Bearer sk_bot_yaml"
    assert "inbound_mode=longpoll" in report and "WARN" not in report


def test_a_bot_that_cant_receive_and_a_missing_owner_are_warnings(home: Path) -> None:
    (home / ".env").write_text(
        f"CHATLYTICS_BOT_TOKEN=sk_bot_file\nCHATLYTICS_BASE_URL={BASE_URL}\nCHATLYTICS_UPLOAD_ALLOWED_ROOTS={home}\n")
    code, report, _ = _doctor({"name": "Bot", "webhook_url": None})
    assert code == 0
    assert "WARN — upload: the bot may send files from" in report
    assert "WARN — inbound: inbound_mode is 'webhook'" in report
    assert "WARN — owner: no allow_admin_from" in report
    assert "all checks passed" in report


@pytest.mark.parametrize(("mode", "me", "warned"), [
    ("webhook", {"webhook_url": None}, True),
    ("webhook", {"webhook_url": ""}, True),
    ("webhook", {"webhook_url": "https://gw.example/chatlytics/webhook"}, False),
    ("webhook", {"name": "an older server doesn't say"}, False),
    ("webhook", None, False),
    ("longpoll", {"webhook_url": None}, False),
])
def test_when_a_bot_is_said_not_to_receive(mode: str, me: Any, warned: bool) -> None:
    assert (inbound_warning(mode, me) is not None) is warned


@pytest.mark.parametrize(("allowed", "says"), [
    ("{tmp}", "the hermes home"), ("{tmp}/hermes", "the hermes home"), ("{tmp}/user", "your home folder"),
    ("{tmp}/hermes/profiles", "the hermes home"), ("{tmp}/app", "a .env file in {tmp}/app/deep"),
    ("{tmp}/out", None), ("{tmp}/hermes/cache", None), ("{tmp}/gone", None), ("{tmp}/out:{tmp}/user", "your home folder"),
    ("", None),
])
def test_an_allowed_folder_with_secrets_is_a_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, allowed: str, says: Any
) -> None:
    for folder in ("hermes/profiles/one", "hermes/cache", "user", "app/deep", "out"):
        (tmp_path / folder).mkdir(parents=True)
    (tmp_path / "app" / "deep" / ".env.local").write_text("")
    (tmp_path / "out" / ".env.example").write_text("")
    monkeypatch.setenv("HOME", str(tmp_path / "user"))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes" / "profiles" / "one"))
    monkeypatch.setenv("CHATLYTICS_UPLOAD_ALLOWED_ROOTS", allowed.replace("{tmp}", str(tmp_path)))
    warning = doctor_mod.upload_warning()
    if says is None:
        assert warning is None
    else:
        assert says.replace("{tmp}", str(tmp_path)) in (warning or "")


async def test_the_gateway_log_says_it_too(adapter: Any, caplog: pytest.LogCaptureFixture) -> None:  # noqa: F811
    adapter.webhook_port = 0
    with respx.mock(base_url=BASE_URL, assert_all_called=False) as router, caplog.at_level(logging.WARNING):
        router.get("/health").mock(return_value=httpx.Response(200, json={}))
        router.get("/api/v1/bot/me").mock(return_value=httpx.Response(200, json={"name": "Bot", "webhook_url": None}))
        await adapter.connect()
        await adapter.disconnect()
    assert [r for r in caplog.records if "this bot has no webhook address" in r.getMessage()]


def test_the_command_is_registered_and_returns_the_result(monkeypatch: pytest.MonkeyPatch) -> None:
    class Ctx:
        cli: tuple = ()

        def register_platform(self, *_a: Any, **_k: Any) -> None: ...

        def register_cli_command(self, *args: Any) -> None:
            self.cli = args

    ctx = Ctx()
    register(ctx)
    name, _help, setup, handler = ctx.cli
    assert name == "chatlytics"
    parser = argparse.ArgumentParser()
    setup(parser)
    seen: List[Any] = []
    monkeypatch.setattr(doctor_mod, "doctor", lambda **kw: seen.append(kw) or 1)
    with pytest.raises(SystemExit) as exit_:
        handler(parser.parse_args(["doctor", "--base-url", "http://x"]))
    assert exit_.value.code == 1 and seen[0]["base_url"] == "http://x"
    with pytest.raises(SystemExit):
        parser.parse_args([])


def test_a_token_is_asked_for_and_never_an_argument(monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
    seen: List[Any] = []
    monkeypatch.setattr(doctor_mod, "doctor", lambda **kw: seen.append(kw["token"]) or 0)
    monkeypatch.setattr(doctor_mod, "ask_secret", lambda _prompt: " sk_bot_typed ")
    assert doctor_mod.main(["--token"]) == 0 and doctor_mod.main([]) == 0
    assert seen == ["sk_bot_typed", None]
    monkeypatch.setattr(doctor_mod, "ask_secret", lambda _prompt: "")
    assert doctor_mod.main(["--token"]) == 1 and len(seen) == 2
