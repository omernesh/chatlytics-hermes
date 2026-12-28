"""`hermes chatlytics setup` (issues #107 and #109), and docs that match the plugin (#110)."""

from __future__ import annotations

import copy
import importlib.util
import os
import re
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from typing import Any, List

import httpx
import pytest
import respx
import yaml

from tests.test_media import BASE_URL
from tests.test_setup_check import home  # noqa: F401

pytest.importorskip("hermes_cli.config")
from chatlytics_hermes import doctor  # noqa: E402
from chatlytics_hermes.setup import _GROUP_KEY, _KEY, _PLACES, _has_received, _restart_gateway, add_owner, owner_ids, setup  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


def _run(home: Path, *answers: str, secret: Any = "sk_bot_new", me: Any = None, restart: Any = None, everyone: Any = "") -> "tuple[int, str]":  # noqa: F811
    lines: List[str] = []
    left = list(answers)

    def ask(prompt: str) -> str:
        if "Answer everyone" in prompt:
            return everyone if isinstance(everyone, str) else everyone()
        if not left:
            raise EOFError
        return left.pop(0)

    with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
        router.get("/health").mock(return_value=httpx.Response(200, json={}))
        router.get("/api/v1/bot/me").mock(
            side_effect=me if callable(me) else lambda _request: me or httpx.Response(200, json={"name": "Bot", "webhook_url": None}))
        router.get("/api/v1/bot/stream").mock(return_value=httpx.Response(426))
        code = setup(ask, secret if callable(secret) else lambda _p: secret, lines.append, restart or (lambda: pytest.fail("restarted without a yes")))
    return code, "\n".join(lines)


def _env(home: Path) -> str:  # noqa: F811
    return (home / ".env").read_text()


@pytest.fixture
def new(home: Path, monkeypatch: pytest.MonkeyPatch) -> Path:  # noqa: F811
    (home / ".env").write_text(f"CHATLYTICS_BASE_URL={BASE_URL}\n")
    monkeypatch.setenv("CHATLYTICS_BASE_URL", BASE_URL)
    monkeypatch.setattr("gateway.pairing.PAIRING_DIR", home / "pairing", raising=False)  # 0.14 sets it once
    (home / "pairing").mkdir(exist_ok=True)
    yield home
    for name in ("CHATLYTICS_BOT_TOKEN", "CHATLYTICS_INBOUND_MODE", "CHATLYTICS_ANSWER_EVERYONE"):
        os.environ.pop(name, None)  # the host's save_env_value sets them for this process too


def test_a_new_bot_gets_pull_mode_a_token_and_an_owner(new: Path) -> None:
    code, said = _run(new, "+1 (555) 000-1111, 123456789012345@lid", "y")
    assert code == 0, said
    assert "CHATLYTICS_BOT_TOKEN=sk_bot_new" in _env(new) and "CHATLYTICS_INBOUND_MODE=longpoll" in _env(new)
    extra = yaml.safe_load((new / "config.yaml").read_text())["platforms"]["chatlytics"]["extra"]
    assert extra["allow_admin_from"] == "15550001111@c.us,123456789012345@lid"
    from chatlytics_hermes.owner import is_owner

    assert is_owner("15550001111@c.us", "dm", extra) and is_owner("123456789012345@lid", "dm", extra)
    assert is_owner("15550001111@c.us", "group", extra) and is_owner("123456789012345@lid", "group", extra)
    assert "sk_bot_new" not in said and "WARN" not in said
    assert "hermes config set approvals.timeout 300" in said and "approvals" not in (new / "config.yaml").read_text()


def test_running_it_again_changes_nothing(new: Path) -> None:
    _run(new, "15550001111", "yes")
    before = (_env(new), (new / "config.yaml").read_text())
    code, said = _run(new)  # it has nothing to ask
    assert code == 0 and said.count("already set") == 3
    assert (_env(new), (new / "config.yaml").read_text()) == before


@pytest.mark.parametrize("me", [
    httpx.Response(200, json={"name": "Bot", "webhook_url": "https://gw.example/chatlytics/webhook"}),
    httpx.Response(200, json={"name": "an older server doesn't say"}),
    httpx.Response(401, json={"error": "bot_token_required"}),
    httpx.Response(502, text="<html>"),
])
def test_a_bot_that_may_use_a_webhook_keeps_its_mode(new: Path, me: httpx.Response) -> None:
    _run(new, "", me=me)
    assert "INBOUND_MODE" not in _env(new)


def _had_a_conversation(home: Path, source: str = "chatlytics") -> None:  # noqa: F811
    with closing(sqlite3.connect(home / "state.db")) as con:
        con.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT NOT NULL)")
        con.execute("INSERT INTO sessions VALUES ('s', ?)", (source,))
        con.commit()


@pytest.mark.parametrize("source", [None, "cli"])
def test_after_the_installer_saved_the_token_only_the_number_is_asked(new: Path, source: Any) -> None:
    (new / ".env").write_text(f"CHATLYTICS_BASE_URL={BASE_URL}\nCHATLYTICS_BOT_TOKEN=sk_bot_new\n")
    if source:
        _had_a_conversation(new, source)
    code, said = _run(new, "15550001111", "y")
    assert code == 0 and "CHATLYTICS_INBOUND_MODE=longpoll" in _env(new) and "WARN" not in said


def test_when_the_conversations_cant_be_read_it_asks(new: Path) -> None:
    (new / ".env").write_text(f"CHATLYTICS_BASE_URL={BASE_URL}\nCHATLYTICS_BOT_TOKEN=sk_bot_old\n")
    (new / "state.db").write_text("not a database, whatever it is")
    _run(new, "", "")
    assert "INBOUND_MODE" not in _env(new)


def test_the_host_stores_a_conversation_where_the_setup_looks(new: Path) -> None:
    from hermes_state import SessionDB

    db = SessionDB(db_path=new / "state.db")
    assert not _has_received()
    db.create_session(session_id="s", source="chatlytics")
    db.close()
    assert _has_received()


def test_the_restart_is_offered_only_when_something_changed(new: Path) -> None:
    done: List[int] = []
    code, _ = _run(new, "15550001111", "y", "y", restart=lambda: done.append(1) or 7)
    assert code == 7 and done == [1]
    code, said = _run(new)
    assert code == 0 and "hermes gateway restart" in said


def test_the_restart_uses_the_hosts_command_and_this_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    ran: List[Any] = []
    monkeypatch.setattr("chatlytics_hermes.setup.subprocess.call", lambda *a, **k: ran.append((a, k)) or 0)
    assert _restart_gateway() == 0
    assert ran == [(([sys.executable, "-m", "hermes_cli.main", "gateway", "restart"],), {})]  # HERMES_HOME is passed on


def test_an_owner_with_a_second_id_enters_the_pairing_code(new: Path) -> None:
    from gateway.pairing import PairingStore

    from chatlytics_hermes.owner import is_owner

    _run(new, "15550001111", "y")
    code = PairingStore().generate_code("chatlytics", "123456789012345@lid", "Me")
    assert code
    before = (new / "config.yaml").read_text()
    for wrong in ("", "WRONGONE"):
        assert _run(new, wrong)[0] == 0 and (new / "config.yaml").read_text() == before
    assert _run(new, code.lower(), "n")[0] == 0
    extra = yaml.safe_load((new / "config.yaml").read_text())["platforms"]["chatlytics"]["extra"]
    assert is_owner("15550001111@c.us", "dm", extra) and is_owner("123456789012345@lid", "dm", extra)
    assert _run(new)[0] == 0  # nobody waits any more, so it has nothing to ask


PHONE, SECOND = "15550001111@c.us", "123456789012345@lid"


@pytest.mark.parametrize("held", ["15550001111@c.us", ["15550001111@c.us"], 15550001111, [15550001111], ["+15550001111", "4915550001112"]])
@pytest.mark.parametrize("place", _PLACES)
def test_the_code_adds_to_the_owner_wherever_it_is_set(new: Path, place: str, held: Any) -> None:
    from gateway.pairing import PairingStore

    from chatlytics_hermes.owner import is_owner

    settings: Any = {_KEY: held, _GROUP_KEY: copy.copy(held), "keep": "me"}
    for part in reversed(place.split(".")):
        settings = {part: settings}
    (new / "config.yaml").write_text(yaml.safe_dump({"model": {"default": "m"}, **settings}))
    if not doctor.owner_is_set():
        assert importlib.util.find_spec("gateway.config_loader") is None  # 0.14 reads only two of the places
        return
    environment = dict(os.environ)
    assert is_owner(PHONE, "dm", doctor._extra())
    (new / ".env").write_text(f"CHATLYTICS_BASE_URL={BASE_URL}\nCHATLYTICS_BOT_TOKEN=sk_bot_x\nCHATLYTICS_INBOUND_MODE=longpoll\n"
                              "CHATLYTICS_ANSWER_EVERYONE=false\n")
    code = PairingStore().generate_code("chatlytics", SECOND, "Me")
    result, said = _run(new, code, "n", everyone=lambda: pytest.fail("asked again"))
    assert result == 0 and f"Saved. {SECOND} is now you as well." in said, said
    extra = doctor._extra()
    assert is_owner(PHONE, "group", extra) and is_owner(SECOND, "group", extra)
    assert is_owner(PHONE, "dm", extra) and is_owner(SECOND, "dm", extra) and not is_owner("15550002222@c.us", "dm", extra)
    if isinstance(held, list) and len(held) == 2:
        assert is_owner("4915550001112@c.us", "dm", extra)
    raw: Any = yaml.safe_load((new / "config.yaml").read_text())
    assert raw["model"]["default"] == "m"
    for part in place.split("."):
        raw = raw[part]
    assert raw["keep"] == "me"
    assert dict(os.environ) == environment
    assert _run(new)[0] == 0


def test_settings_in_a_block_of_their_own_are_seen(new: Path) -> None:
    (new / ".env").write_text(f"CHATLYTICS_BASE_URL={BASE_URL}\nCHATLYTICS_BOT_TOKEN=sk_bot_x\n")
    (new / "config.yaml").write_text(yaml.safe_dump({"chatlytics": {_KEY: [PHONE], _GROUP_KEY: [PHONE], "inbound_mode": "webhook"}}))
    if doctor._extra().get("inbound_mode") != "webhook":
        pytest.skip("this hermes-agent reads only its own keys there")
    code, said = _run(new)
    assert code == 0 and "already set to webhook" in said and "Owner: already set" in said
    assert "INBOUND_MODE" not in _env(new)


def test_after_five_wrong_codes_it_says_that_codes_are_locked(new: Path) -> None:
    from gateway.pairing import PairingStore

    _run(new, "15550001111", "y")
    code = PairingStore().generate_code("chatlytics", SECOND, "Me")
    said = [_run(new, "WRONGONE")[1] for _ in range(5)]
    assert "isn't valid" in said[0] and "for up to an hour" in said[4] and "isn't valid" not in said[4]
    done, last = _run(new, code)
    assert done == 0 and "for up to an hour" in last and not doctor.owner_setting().count(SECOND)


@pytest.mark.parametrize("error", [SystemExit(1), RuntimeError("broken YAML"), OSError("read-only")])
def test_when_the_host_doesnt_take_the_owner_it_says_what_to_do(
    new: Path, monkeypatch: pytest.MonkeyPatch, error: BaseException
) -> None:
    from gateway.pairing import PairingStore

    _run(new, "15550001111", "y")
    code = PairingStore().generate_code("chatlytics", SECOND, "Me")

    def refuse(*_args: Any) -> None:
        raise error

    monkeypatch.setattr("hermes_cli.config.set_config_value", refuse)
    done, said = _run(new, code)
    assert done == 1 and f"Add {SECOND} to allow_admin_from" in said


def test_a_broken_config_yaml_is_left_as_it_is(new: Path) -> None:
    (new / "config.yaml").write_text("model: [m\n")
    done, said = _run(new, "15550001111", "y")
    assert done == 1 and "Add 15550001111@c.us to allow_admin_from" in said
    assert (new / "config.yaml").read_text() == "model: [m\n"


def test_a_write_that_the_gateway_doesnt_see_is_undone(new: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = "# mine\n" + yaml.safe_dump({
        "platforms": {"chatlytics": {"extra": {_KEY: [PHONE]}}}, "gateway": {"chatlytics": {_KEY: ["15550002222@c.us"]}}})
    (new / "config.yaml").write_text(config)
    monkeypatch.setattr(doctor, "owner_setting", lambda _key=_KEY: [PHONE])
    assert add_owner([SECOND]) is False
    assert (new / "config.yaml").read_text() == config


def test_a_working_gateway_is_only_switched_after_a_yes(new: Path) -> None:
    _had_a_conversation(new)
    (new / ".env").write_text(f"CHATLYTICS_BASE_URL={BASE_URL}\nCHATLYTICS_BOT_TOKEN=sk_bot_old\n")
    for no in ("", "n", "longpoll"):
        code, said = _run(new, no, "")
        assert code == 0 and "If it already receives messages, answer no" in said and "For a new bot, answer yes" in said
        assert "INBOUND_MODE" not in _env(new)
    _run(new, "y", "")
    assert "CHATLYTICS_INBOUND_MODE=longpoll" in _env(new)


def test_the_owner_is_shown_and_saved_only_after_a_yes(new: Path) -> None:
    asked: List[str] = []
    answers = iter(["5550001111", "", "", ""])
    with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
        router.route().mock(return_value=httpx.Response(200, json={"webhook_url": None}))
        setup(lambda q: asked.append(q) or next(answers), lambda _p: "sk_bot_new", lambda _l: None)
    assert "+5550001111 becomes the owner" in asked[1]  # no country code: the "+" shows the mistake
    config = new / "config.yaml"
    assert not config.exists() or "allow_admin_from" not in config.read_text()


def test_what_isnt_a_bot_token_is_not_saved(new: Path) -> None:
    code, _ = _run(new, secret="my password")
    assert code == 1 and "password" not in _env(new) and "BOT_TOKEN" not in _env(new)


def test_without_a_terminal_it_stops_with_an_explanation(new: Path) -> None:
    code, said = _run(new)
    assert code == 1 and "Run it in a terminal" in said


@pytest.mark.parametrize(("typed", "ids"), [
    ("", []), ("15550001111", ["15550001111@c.us"]), ("+1 555-000-1111", ["15550001111@c.us"]),
    ("123456789012345@LID", ["123456789012345@lid"]), ("0501234567", None), ("5550001", None), ("1555000111122223", None), ("1234567@c.us", None), ("me", None), ("120363000000000000@g.us", None),
])
def test_owner_ids(typed: str, ids: Any) -> None:
    assert owner_ids(typed) == ids


# --- what a new customer runs into (#137) ---


def _refuses(*bad: str) -> Any:
    def answer(request: httpx.Request) -> httpx.Response:
        if request.headers["authorization"].removeprefix("Bearer ") in bad:
            return httpx.Response(401, json={"error": "bot_token_required"})
        return httpx.Response(200, json={"name": "Bot", "webhook_url": None})
    return answer


def test_a_token_that_is_wrong_or_refused_is_asked_again(new: Path) -> None:
    typed = iter(["my password", "sk_bot_cut", "sk_bot_good"])
    code, said = _run(new, "15550001111", "y", secret=lambda _p: next(typed), me=_refuses("sk_bot_cut"))
    assert code == 0 and "must start with sk_bot_" in said and "The server refuses that token" in said
    assert "CHATLYTICS_BOT_TOKEN=sk_bot_good" in _env(new) and "CHATLYTICS_INBOUND_MODE=longpoll" in _env(new)


def test_a_refused_token_is_never_saved(new: Path) -> None:
    code, said = _run(new, secret="sk_bot_cut", me=_refuses("sk_bot_cut"))
    assert code == 1 and "Nothing was saved" in said and "BOT_TOKEN" not in _env(new)


def test_a_saved_token_that_the_server_refuses_can_be_replaced(new: Path) -> None:
    (new / ".env").write_text(f"CHATLYTICS_BASE_URL={BASE_URL}\nCHATLYTICS_BOT_TOKEN=sk_bot_old\n")
    code, said = _run(new, "15550001111", "y", me=_refuses("sk_bot_old"))
    assert code == 0 and "The server refuses the one that is set" in said, said
    assert "CHATLYTICS_BOT_TOKEN=sk_bot_new" in _env(new) and "sk_bot_old" not in _env(new)


@pytest.mark.parametrize("me", [httpx.Response(503), httpx.Response(200, text="<html>"), httpx.ConnectError("no network")])
def test_a_token_is_saved_when_the_server_cant_be_asked(new: Path, me: Any) -> None:
    def answer(_request: httpx.Request) -> httpx.Response:
        if isinstance(me, Exception):
            raise me
        return me
    _run(new, "", me=answer)
    assert "CHATLYTICS_BOT_TOKEN=sk_bot_new" in _env(new) and "INBOUND_MODE" not in _env(new)


def test_an_operator_key_isnt_called_refused(new: Path) -> None:
    (new / ".env").write_text(f"CHATLYTICS_BASE_URL={BASE_URL}\nCHATLYTICS_API_KEY=operator\n")
    _, said = _run(new, "", me=_refuses("operator"))
    assert "Bot token: already set" in said and "BOT_TOKEN" not in _env(new)


def test_a_number_without_its_country_code_is_asked_again(new: Path) -> None:
    code, said = _run(new, "0501234567", "5550001111", "n", "15550001111", "y")
    assert code == 0 and "such as +1 555 000 1111" in said
    assert doctor.owner_setting() == PHONE == doctor.owner_setting(_GROUP_KEY)


def test_an_owner_from_before_is_offered_the_groups(new: Path) -> None:
    from chatlytics_hermes.owner import is_owner

    (new / ".env").write_text(f"CHATLYTICS_BASE_URL={BASE_URL}\nCHATLYTICS_BOT_TOKEN=sk_bot_x\nCHATLYTICS_INBOUND_MODE=longpoll\n")
    (new / "config.yaml").write_text(yaml.safe_dump({"platforms": {"chatlytics": {"extra": {_KEY: [PHONE, SECOND]}}}}))
    before = (new / "config.yaml").read_text()
    code, said = _run(new, "")
    assert code == 0 and "INFO — groups" in said and (new / "config.yaml").read_text() == before
    code, said = _run(new, "y", "n")
    assert code == 0 and "INFO — groups" not in said
    assert is_owner(PHONE, "group", doctor._extra()) and is_owner(SECOND, "group", doctor._extra())
    code, said = _run(new)
    assert code == 0 and "in groups?" not in said


def test_an_owner_who_let_the_second_id_in_can_still_become_the_owner(new: Path) -> None:
    """The bot's own message says `hermes pairing approve`, which lets the id in, but not as the owner."""
    from gateway.pairing import PairingStore

    from chatlytics_hermes.owner import is_owner

    _run(new, "15550001111", "y")
    store = PairingStore()
    for person, name in (("222222222222222@lid", "A friend"), (SECOND, "Me")):
        assert store.approve_code("chatlytics", store.generate_code("chatlytics", person, name))
    for none in ("", "0", "3", "me"):
        code, said = _run(new, none)
        assert code == 0 and "A friend" in said and not is_owner(SECOND, "dm", doctor._extra())
    mine = next(line for line in said.splitlines() if SECOND in line).split(".")[0].strip()
    code, said = _run(new, mine, "n")
    extra = doctor._extra()
    assert code == 0 and all(is_owner(SECOND, scope, extra) for scope in ("dm", "group"))
    assert not is_owner("222222222222222@lid", "dm", extra)
    code, said = _run(new)
    assert code == 0 and "A friend" not in said


def _lets_in(chat_type: str, chat: str) -> bool:
    """The host's own answer for a stranger, with the platform as the plugin registers it."""
    from types import SimpleNamespace

    from gateway.config import GatewayConfig, Platform
    from gateway.platform_registry import PlatformEntry, platform_registry
    from gateway.run import GatewayRunner
    from gateway.session import SessionSource

    from chatlytics_hermes import adapter

    said: dict = {}
    adapter.register(SimpleNamespace(register_platform=lambda **kw: said.update(kw), register_tool=lambda **_: None))
    before = platform_registry.get("chatlytics")
    known = PlatformEntry.__dataclass_fields__
    platform_registry.register(PlatformEntry(**{k: v for k, v in said.items() if k in known}))
    runner = object.__new__(GatewayRunner)
    runner.config, runner.adapters = GatewayConfig(), {}
    runner.pairing_store = SimpleNamespace(is_approved=lambda *_: False)
    try:
        return runner._is_user_authorized(
            SessionSource(platform=Platform("chatlytics"), chat_id=chat, chat_type=chat_type, user_id="15550009999@c.us"))
    finally:
        platform_registry.unregister("chatlytics")
        if before is not None:  # the whole run's, see conftest.py
            platform_registry.register(before)


@pytest.mark.parametrize("answer", ["", "n", "y"])
def test_answering_everyone_is_asked_once_and_the_host_does_it(new: Path, monkeypatch: pytest.MonkeyPatch, answer: str) -> None:
    monkeypatch.setenv("CHATLYTICS_ALLOW_ALL_USERS", "true")  # a line from the beta's guide must not do it
    code, said = _run(new, "15550001111", "y", everyone=answer)
    yes = answer == "y"
    assert code == 0 and "Chatlytics decides who gets through to the bot at all" in said
    assert f"CHATLYTICS_ANSWER_EVERYONE={'true' if yes else 'false'}" in _env(new)
    assert ("get a pairing code first" in said) is not yes
    for chat_type, chat in (("dm", "15550009999@c.us"), ("group", "120363000000000001@g.us")):
        assert _lets_in(chat_type, chat) is yes
    before = _env(new)
    code, said = _run(new, everyone=lambda: pytest.fail("asked twice"))
    assert code == 0 and _env(new) == before and ("everyone that Chatlytics lets through (CHATLYTICS_ANSWER_EVERYONE)" in said) is yes


def test_who_answers_everyone_already_isnt_asked(new: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GATEWAY_ALLOW_ALL_USERS", "true")
    code, said = _run(new, "", everyone=lambda: pytest.fail("asked"))
    assert "lets through (GATEWAY_ALLOW_ALL_USERS)" in said and "ANSWER_EVERYONE" not in _env(new)


def test_without_an_answer_a_stranger_isnt_let_in(new: Path) -> None:
    assert not _lets_in("dm", "15550009999@c.us")


def test_the_installer_hides_the_token_and_says_where_to_get_one() -> None:
    token = next(v for v in MANIFEST["requires_env"] if isinstance(v, dict) and v["name"] == "CHATLYTICS_BOT_TOKEN")
    assert token["secret"] is True and token["url"].startswith("https://app.chatlytics.ai")


# --- the docs ---

MANIFEST = yaml.safe_load((ROOT / "plugin.yaml").read_text(encoding="utf-8"))
SETUP_DOCS = ["README.md", "after-install.md", "docs/install.md", "docs/configuration.md", "docs/features.md",
              "docs/troubleshooting.md", "docs/BETA-INSTALL.md"]


def test_the_docs_name_this_version_and_number_of_tools() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert f"**Stable v{MANIFEST['version']}.**" in readme
    assert f"plugin **v{MANIFEST['version']}**" in (ROOT / "docs/install.md").read_text(encoding="utf-8")
    counts = set(re.findall(r"\*?\*?(\S+) (?:Hermes )?tools(?: are registered|, the full)", readme))
    assert counts == {str(len(MANIFEST["provides_tools"]))}


@pytest.mark.parametrize("name", SETUP_DOCS)
def test_the_docs_dont_contradict_the_plugin(name: str) -> None:
    text = (ROOT / name).read_text(encoding="utf-8")
    assert not re.search(r"hermes-agent>=[\d.]+,<", text), "plugin.yaml has no upper limit"
    assert "/api/v1/upload" not in text, "the server has no such route"
    assert "export CHATLYTICS_BOT_TOKEN" not in text, "it doesn't reach a gateway that runs as a service"
    assert not re.search(r"removed\s+in\s+(plugin\s+)?v5\.0", text), "it is still there"
