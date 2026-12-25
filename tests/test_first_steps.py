"""What a new customer meets after the setup: groups, /sethome, voice notes, a chat that isn't paired (#137)."""

from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Optional

import httpx
import pytest

pytest.importorskip("hermes_cli.config")
from chatlytics_hermes import adapter as adapter_mod  # noqa: E402
from chatlytics_hermes import pictures, read_scope  # noqa: E402
from chatlytics_hermes.owner import report_gateway_refusal  # noqa: E402
from tests.test_media import adapter  # noqa: E402,F401
from tests.test_setup_check import home  # noqa: E402,F401

CHAT, OTHER, OWN = "15550001111@c.us", "120363000000000001@g.us", "15550009999@c.us"


# --- the home channel ---

@pytest.fixture
def bot(adapter: Any, home: Path, monkeypatch: pytest.MonkeyPatch) -> Any:  # noqa: F811
    for name in ("CHATLYTICS_HOME_CHANNEL", "CHATLYTICS_HOME_CHANNEL_NAME"):
        monkeypatch.setenv(name, "")  # so that it is put back afterwards
        monkeypatch.delenv(name)
    return adapter


def _me(chat: Optional[str]) -> Dict[str, Any]:
    return {"home_channel": {"entity_jid": chat, "chat_type": "dm"} if chat else None}


def _saved(home: Path) -> str:  # noqa: F811
    env = home / ".env"
    return env.read_text() if env.exists() else ""


def _restarted(bot: Any) -> None:
    """The state a new process has: the .env is read again, the server's home isn't known yet."""
    bot._server_home = None
    bot.home_channel = adapter_mod._host_secret("CHATLYTICS_HOME_CHANNEL")


async def test_a_home_set_with_sethome_is_known_to_the_host(bot: Any, home: Path) -> None:  # noqa: F811
    await bot._note_home_channel(_me(None))
    assert "HOME_CHANNEL" not in _saved(home)
    await bot._note_home_channel(_me(CHAT))
    assert bot.home_channel == CHAT == bot.config.home_channel.chat_id  # the first message's notice reads this one
    assert f"CHATLYTICS_HOME_CHANNEL={CHAT}\n" in _saved(home)  # and scheduled jobs this one
    assert adapter_mod._env_enablement()["home_channel"]["chat_id"] == CHAT
    await bot._note_home_channel(_me(OTHER))
    assert bot.home_channel == OTHER and f"CHATLYTICS_HOME_CHANNEL={OTHER}\n" in _saved(home)


async def test_one_that_changed_just_before_a_restart_is_taken_over(bot: Any, home: Path) -> None:  # noqa: F811
    await bot._note_home_channel(_me(CHAT))
    _restarted(bot)
    await bot._note_home_channel(_me(OTHER))
    assert bot.home_channel == OTHER


async def test_a_home_that_was_set_here_stays_at_a_start(bot: Any, home: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    await bot._note_home_channel(_me(CHAT))
    monkeypatch.setenv("CHATLYTICS_HOME_CHANNEL", OWN)  # edited by hand after an earlier /sethome
    _restarted(bot)
    before = _saved(home)
    for _ in range(3):
        await bot._note_home_channel(_me(CHAT))
    assert bot.home_channel == OWN and _saved(home) == before
    await bot._note_home_channel(_me(OTHER))  # /sethome while the gateway runs is newer
    assert bot.home_channel == OTHER


async def test_a_home_the_server_could_not_look_up_at_first_is_not_a_new_one(
    bot: Any, home: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture  # noqa: F811
) -> None:
    monkeypatch.setenv("CHATLYTICS_HOME_CHANNEL", OWN)
    _restarted(bot)
    caplog.set_level("INFO")
    for me in (_me(None), _me(None), _me(CHAT), _me(None), _me(CHAT)):
        await bot._note_home_channel(me)
    assert bot.home_channel == OWN and CHAT not in _saved(home)
    assert caplog.text.count("keeping the one set in CHATLYTICS_HOME_CHANNEL") == 1 and CHAT not in caplog.text
    await bot._note_home_channel(_me(OTHER))
    assert bot.home_channel == OTHER


@pytest.mark.parametrize("me", [
    None, [], {}, _me(None), {"home_channel": "x"}, {"home_channel": {"entity_jid": 5}}, _me("not an id"), _me(CHAT + "\nX=1"),
])
async def test_an_answer_without_a_usable_home_changes_nothing(bot: Any, home: Path, me: Any) -> None:  # noqa: F811
    await bot._note_home_channel(_me(CHAT))
    before = _saved(home)
    await bot._note_home_channel(me)
    await bot._note_home_channel(_me(CHAT))
    assert bot.home_channel == CHAT and _saved(home) == before


async def test_an_env_file_that_cant_be_written_doesnt_hurt(
    bot: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def refuse(*_a: Any) -> None:
        raise OSError("read-only")

    monkeypatch.setattr("hermes_cli.config.save_env_value", refuse)
    await bot._note_home_channel(_me(CHAT))
    assert "could not save the home channel" in caplog.text and CHAT not in caplog.text


async def test_the_start_and_the_regular_check_both_look(bot: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    answers = [CHAT, OTHER]

    async def get(_path: str, **_k: Any) -> httpx.Response:
        return httpx.Response(200, json=_me(answers[0] if len(answers) == 1 else answers.pop(0)))

    conn = SimpleNamespace(client=SimpleNamespace(get=get), is_primary=True, down_from=None, label="b", fp="f",
                           own_session=None, own_session_confirmed=False)
    bot._client, bot._conns = conn.client, [conn]
    await bot._log_boot_identity()
    assert bot.home_channel == CHAT
    monkeypatch.setattr(adapter_mod, "_SESSION_CHECK_S", 0.01)
    task = asyncio.ensure_future(bot._watch_session(conn))
    for _ in range(200):
        await asyncio.sleep(0.01)
        if bot.home_channel == OTHER:
            break
    task.cancel()
    assert bot.home_channel == OTHER


# --- what the plugin doesn't open ---

MID = "false_15550001111@c.us_AAA"
URL = f"https://node.example/api/v1/bot/media/{pictures.quote(MID, safe=chr(39) + '!()*~')}"


@pytest.mark.parametrize(("kind", "text", "want"), [
    ("audio", f"[media] mime=audio/ogg url={URL}", "[media] mime=audio/ogg (the voice note or audio itself can't be opened here)"),
    ("audio", "", "(the voice note or audio itself can't be opened here)"),
    ("sticker", f"[image] mime=image/webp url={URL}", "[image] mime=image/webp (the sticker itself can't be opened here)"),
    ("audio", "Transcript: call me", "Transcript: call me"),
])
def test_the_agent_is_told_what_it_cant_open(kind: str, text: str, want: str) -> None:
    env = {"has_media": True, "media_type": kind, "message_id": MID}
    assert pictures.is_unopened(env) and not pictures.is_file(env)
    assert pictures.say_unopened(SimpleNamespace(text=text), env).text == want


@pytest.mark.parametrize("env", [{}, {"has_media": False, "media_type": "audio"}, {"has_media": True, "media_type": "image"}])
def test_other_messages_get_no_such_note(env: Dict[str, Any]) -> None:
    assert not pictures.is_unopened(env)


# --- messages that say what to do ---

def test_a_chat_that_isnt_paired_says_what_to_do() -> None:
    body = {"error": "bot_unpaired", "hint": "Pair this chat with the bot."}
    assert adapter_mod._coerce_success_payload(403, body) == (False, "bot_unpaired. Pair this chat with the bot.")
    assert adapter_mod._coerce_success_payload(403, {"error": "bot_unpaired"}) == (False, "bot_unpaired")
    assert adapter_mod._coerce_success_payload(403, {"error": "other", "hint": "x"}) == (False, "other")


@pytest.mark.parametrize(("sender", "extra", "said"), [
    (CHAT, {"allow_admin_from": CHAT}, "group_allow_admin_from"),
    ("15550002222@c.us", {"allow_admin_from": CHAT}, "group_allowed_chats"),
])
def test_a_refusal_in_a_group_names_the_groups_setting(
    caplog: pytest.LogCaptureFixture, sender: str, extra: Dict[str, Any], said: str
) -> None:
    from chatlytics_hermes import owner

    owner._REFUSAL_WARNED.clear()
    source = SimpleNamespace(user_id=sender, chat_type="group", chat_id=OTHER)
    adapter_ = SimpleNamespace(gateway_runner=SimpleNamespace(_is_user_authorized_for_source=lambda _s: False))
    with caplog.at_level(logging.WARNING):
        assert report_gateway_refusal(
            adapter_, SimpleNamespace(source=source), extra, sender_authenticated=True, pinned=False) is False
    assert said in caplog.text and "unauthorized_dm_behavior" not in caplog.text


@pytest.mark.parametrize(("turn", "level"), [(read_scope._PROBE_ID, logging.DEBUG), ("a-turn", logging.WARNING)])
def test_the_plugins_own_check_isnt_a_warning(caplog: pytest.LogCaptureFixture, turn: str, level: int) -> None:
    with caplog.at_level(logging.DEBUG):
        read_scope._log_refused(SimpleNamespace(tool="t", reason="r"), read_scope._NO_SCOPE, turn)
    assert [r.levelno for r in caplog.records if "refused" in r.message] == [level]
