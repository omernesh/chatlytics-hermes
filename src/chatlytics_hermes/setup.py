"""``hermes chatlytics setup``: what a new user must set, asked once (issues #107 and #109).

It only fills in what is missing. DO NOT let it change a setting that is there, or switch a gateway that may
already receive by webhook to pull mode without a yes: running it on a working gateway must be harmless.
"""

from __future__ import annotations

import contextlib
import io
import json
import logging
import re
import sqlite3
import subprocess
import sys
from contextlib import closing
from typing import Any, Callable, Dict, List, Optional

import httpx

from . import doctor
from .owner import _coerce_ids

_ID = re.compile(r"[1-9]\d{7,14}(@(c\.us|s\.whatsapp\.net))?|\d{5,20}@lid")  # a phone number has 8 to 15 digits


logger = logging.getLogger(__name__)


def owner_ids(answer: str) -> Optional[List[str]]:
    """WhatsApp ids from what was typed: phone numbers become ``@c.us``. None when a part can't be one."""
    found = []
    for part in answer.split(","):
        part = re.sub(r"[\s()+-]", "", part).lower()
        if not part:
            continue
        if not _ID.fullmatch(part):
            return None
        found.append(part if "@" in part else f"{part}@c.us")
    return found


def _has_webhook_address(token: str) -> bool:
    """Whether the server sends this bot's messages to an address. True when it can't say: then change nothing."""
    headers = {"Authorization": f"Bearer {token}", "User-Agent": "chatlytics-hermes-setup"}
    try:
        with httpx.Client(base_url=doctor.resolve_base_url().rstrip("/"), timeout=15.0, headers=headers) as client:
            me = client.get("/api/v1/bot/me").json()
        return "webhook_url" not in me or bool(me["webhook_url"])
    except Exception:  # noqa: BLE001 -- no connection or no JSON; the check at the end says why
        return True


def _has_received() -> bool:
    """Whether this profile ever had a WhatsApp conversation. True when that can't be read: then ask first."""
    try:
        from hermes_constants import get_hermes_home

        db = get_hermes_home() / "state.db"
        if not db.exists():
            return False
        with closing(sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True, timeout=5)) as con:
            return con.execute("SELECT 1 FROM sessions WHERE source = 'chatlytics' LIMIT 1").fetchone() is not None
    except Exception:  # noqa: BLE001 -- another host's table, or a locked file
        return True


def _pairing() -> Any:
    """The host's pairing store when somebody waits with a code for this bot, else None."""
    try:
        from gateway.pairing import PairingStore

        store = PairingStore()
        return store if store.list_pending("chatlytics") else None
    except Exception:  # noqa: BLE001 -- the setup works without it
        return None


def _locked(store: Any) -> bool:
    """hermes-agent takes no code at all for an hour after five wrong ones."""
    try:
        return bool(store._is_locked_out("chatlytics"))
    except Exception:  # noqa: BLE001 -- another host's store
        return False


_KEY = "allow_admin_from"
_PLACES = ("platforms.chatlytics.extra", "platforms.chatlytics", "gateway.chatlytics.extra", "gateway.chatlytics",
           "chatlytics.extra", "chatlytics", "gateway.platforms.chatlytics.extra", "gateway.platforms.chatlytics")


def _owner_places(config: Any) -> Dict[str, Any]:
    """Each place in ``config.yaml`` that names an owner, with what it holds."""
    found = {}
    for place in _PLACES:
        block: Any = config
        for part in place.split("."):
            block = block.get(part) if isinstance(block, dict) else None
        if isinstance(block, dict) and block.get(_KEY):
            found[place] = block[_KEY]
    return found


def add_owner(new: List[str]) -> bool:
    """Add ``new`` to the owner's ids, where they are already set. Whether the gateway will know them afterwards.

    hermes-agent reads several places. DO NOT write only to ``platforms.chatlytics.extra``: another one can win.
    """
    try:
        return _add_owner(new)
    except Exception as exc:  # noqa: BLE001 -- broken YAML, a locked or read-only file; the caller says what to do
        logger.warning("could not save the owner: %s", exc)
        return False


def _add_owner(new: List[str]) -> bool:
    import yaml
    from hermes_cli.config import get_config_path, set_config_value

    path = get_config_path()
    before = path.read_bytes() if path.exists() else None
    # DO NOT leave a broken file to the host: 0.14 would replace it with the one setting.
    places = _owner_places(yaml.safe_load(before or b""))
    now = doctor.owner_setting()
    old = now.split(",") if isinstance(now, str) else list(now) if isinstance(now, (list, tuple)) else [now]
    ids = list(dict.fromkeys(i for i in (str(o).strip() for o in old if o) if i))
    ids += [i for i in new if i not in ids]

    def known() -> bool:
        return _coerce_ids(ids) <= _coerce_ids(doctor.owner_setting())

    used = [place for place, value in places.items() if _coerce_ids(value) == _coerce_ids(now)]
    for place in dict.fromkeys([*used, *_PLACES[:1]]):
        # The host refuses text where a list is. 0.14 stores a list as text, so there it becomes text.
        for value in ([json.dumps(ids)] if isinstance(places.get(place), list) else []) + [",".join(ids)]:
            # Its notices would only confuse: it says "may not read it" of places that it reads, checked below.
            quiet = io.StringIO()
            with contextlib.suppress(SystemExit, ValueError, TypeError), contextlib.redirect_stdout(quiet), \
                    contextlib.redirect_stderr(quiet):
                set_config_value(f"{place}.{_KEY}", value)
            if known():
                return True
            # The gateway doesn't read this place, or another one wins. What was here before stays.
            if before is None:
                path.unlink(missing_ok=True)
            elif path.read_bytes() != before:
                path.write_bytes(before)
    return False


def _restart_gateway() -> int:
    """``hermes gateway restart`` for this profile. Without a service it runs the gateway in this terminal."""
    return subprocess.call([sys.executable, "-m", "hermes_cli.main", "gateway", "restart"])


def _yes(answer: str) -> bool:
    return answer.strip().lower() in ("y", "yes")


def _shown(owner_id: str) -> str:
    number, _, domain = owner_id.partition("@")
    return owner_id if domain == "lid" else f"+{number}"


_LOCKED = ("hermes-agent takes no pairing codes for up to an hour, because five were wrong. After that, write to the bot "
           "again and run this setup with the new code.")
_NOT_SAVED = ("   hermes-agent didn't take the setting. Add {} to allow_admin_from in config.yaml by hand and restart the "
              "gateway.")


def setup(ask: Callable[[str], str] = input, ask_secret: Callable[[str], str] = doctor.ask_secret, say: Callable[[str], Any] = print,
          restart: Callable[[], int] = _restart_gateway) -> int:
    from hermes_cli.config import save_env_value

    say("Chatlytics setup. Settings that are already there stay as they are.\n")
    changed = False
    try:
        token = doctor.resolve_token()
        # DO NOT ask a new user which way messages arrive: a bot nobody has talked to yet has nothing to lose.
        new = not token or not _has_received()
        if token:
            say("1. Bot token: already set.")
        else:
            say("1. Bot token. Create one at https://app.chatlytics.ai (Bots, Create Bot). It is shown only once.")
            token = ask_secret("   Token (sk_bot_...): ").strip()
            if not token.startswith("sk_bot_"):
                say("   That isn't a bot token: it must start with sk_bot_. Nothing was saved. Run the setup again.")
                return 1
            save_env_value("CHATLYTICS_BOT_TOKEN", token)
            changed = True

        if doctor.inbound_mode_is_set():
            say(f"2. Receiving messages: already set to {doctor.resolve_inbound_mode()}.")
        elif _has_webhook_address(token):
            say("2. Receiving messages: not changed. The bot has a webhook address, or the server couldn't be asked.")
        else:
            if not new:
                # A webhook subscription on the server also delivers messages, and the plugin can't see it.
                say("2. Receiving messages. The bot has no webhook address, so it gets messages only in pull mode,")
                say("   unless you made a webhook subscription for it. For a new bot, answer yes.")
                say("   If it already receives messages, answer no.")
            if new or _yes(ask("   Switch to pull mode? (y/N): ")):
                save_env_value("CHATLYTICS_INBOUND_MODE", "longpoll")
                changed = True
                say(f"{'2. Receiving messages:' if new else '  '} set to longpoll, so the gateway opens the connection itself.")
            else:
                say("   Not changed.")

        if doctor.owner_is_set():
            say("3. Owner: already set.")
            waiting = _pairing()
            if waiting and _locked(waiting):
                say(f"   {_LOCKED}")
            elif waiting:
                # WhatsApp can deliver the owner under an @lid id. `hermes pairing approve` lets that id in, but only
                # allow_admin_from makes it the owner.
                say("   Someone wrote to the bot and got a pairing code. If that was you, WhatsApp uses a second id for you.")
                code = ask("   The code, only if the bot sent it to you (Enter to skip): ").strip()
                person = waiting.approve_code("chatlytics", code) if code else None
                if person:
                    if not add_owner([person["user_id"]]):
                        say(_NOT_SAVED.format(person["user_id"]))
                        return 1
                    say(f"   Saved. {person['user_id']} is now you as well.")
                    changed = True
                elif code and _locked(waiting):
                    say(f"   {_LOCKED}")
                elif code:
                    say("   That code isn't valid, or it has expired. Write to the bot again to get a new one.")
        else:
            say("3. Owner. The bot reads all your chats and uses your memory only in your own chat with it.")
            say("   Your phone number with country code. If the bot sends you a pairing code later, run this setup again.")
            ids = owner_ids(ask("   Number (Enter to skip): "))
            if ids and not _yes(ask(f"   Whoever has {' and '.join(map(_shown, ids))} becomes the owner. Correct? (y/N): ")):
                ids = []
            if ids:
                if not add_owner(ids):
                    say(_NOT_SAVED.format(", ".join(ids)))
                    return 1
                say("   Saved.")
                changed = True
            else:
                say("   Not set." if ids == [] else "   That isn't a phone number with country code (8 to 15 digits). Not set.")
    except (EOFError, KeyboardInterrupt):
        say("\nStopped. What was already answered is saved. Run it in a terminal to finish: hermes chatlytics setup")
        return 1

    say("")
    code = doctor.doctor(print_fn=say)
    say("\nOther people who write to the bot get a pairing code first. See docs/install.md, \"Who may talk to the bot\".")
    say("When a command needs your OK, the bot asks you on WhatsApp. Allow yourself some minutes for the answer: 60 seconds")
    say("are too short. To change it (seconds): hermes config set approvals.timeout 300")
    if changed and code == 0:
        try:
            say("\nThe settings work after a restart of the gateway. Without a service it then runs in this terminal.")
            if _yes(ask("Restart it now? (y/N): ")):
                return restart()
        except (EOFError, KeyboardInterrupt):
            say("")
    say("Start or restart the gateway yourself: hermes gateway restart")
    return code
