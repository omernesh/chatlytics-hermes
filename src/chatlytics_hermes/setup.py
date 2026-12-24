"""``hermes chatlytics setup``: what a new user must set, asked once (issues #107 and #109).

It only fills in what is missing. DO NOT let it change a setting that is there, or switch a gateway that may
already receive by webhook to pull mode without a yes: running it on a working gateway must be harmless.
"""

from __future__ import annotations

import re
import sqlite3
import subprocess
import sys
from contextlib import closing
from typing import Any, Callable, List, Optional

import httpx

from . import doctor

_ID = re.compile(r"[1-9]\d{7,14}(@(c\.us|s\.whatsapp\.net))?|\d{5,20}@lid")  # a phone number has 8 to 15 digits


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


def _restart_gateway() -> int:
    """``hermes gateway restart`` for this profile. Without a service it runs the gateway in this terminal."""
    return subprocess.call([sys.executable, "-m", "hermes_cli.main", "gateway", "restart"])


def _yes(answer: str) -> bool:
    return answer.strip().lower() in ("y", "yes")


def _shown(owner_id: str) -> str:
    number, _, domain = owner_id.partition("@")
    return owner_id if domain == "lid" else f"+{number}"


def setup(ask: Callable[[str], str] = input, ask_secret: Callable[[str], str] = doctor.ask_secret, say: Callable[[str], Any] = print,
          restart: Callable[[], int] = _restart_gateway) -> int:
    from hermes_cli.config import save_env_value, set_config_value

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
            if waiting:
                # WhatsApp can deliver the owner under an @lid id. `hermes pairing approve` lets that id in, but only
                # allow_admin_from makes it the owner.
                say("   Someone wrote to the bot and got a pairing code. If that was you, WhatsApp uses a second id for you.")
                code = ask("   The code, only if the bot sent it to you (Enter to skip): ").strip()
                person = waiting.approve_code("chatlytics", code) if code else None
                if person:
                    known = doctor.owner_setting()
                    known = known.split(",") if isinstance(known, str) else list(known)
                    ids = [str(k).strip() for k in known if str(k).strip()] + [person["user_id"]]
                    set_config_value("platforms.chatlytics.extra.allow_admin_from", ",".join(dict.fromkeys(ids)))
                    changed = True
                elif code:
                    say("   That code isn't valid, or it has expired. Write to the bot again to get a new one.")
        else:
            say("3. Owner. The bot reads all your chats and uses your memory only in your own chat with it.")
            say("   Your phone number with country code. If the bot sends you a pairing code later, run this setup again.")
            ids = owner_ids(ask("   Number (Enter to skip): "))
            if ids and not _yes(ask(f"   Whoever has {' and '.join(map(_shown, ids))} becomes the owner. Correct? (y/N): ")):
                ids = []
            if ids:
                set_config_value("platforms.chatlytics.extra.allow_admin_from", ",".join(ids))
                changed = True
            else:
                say("   Not set." if ids == [] else "   That isn't a phone number with country code (8 to 15 digits). Not set.")
    except (EOFError, KeyboardInterrupt):
        say("\nStopped. What was already answered is saved. Run it in a terminal to finish: hermes chatlytics setup")
        return 1

    say("")
    code = doctor.doctor(print_fn=say)
    say("\nOther people who write to the bot get a pairing code first. See docs/install.md, \"Who may talk to the bot\".")
    if changed and code == 0:
        try:
            say("\nThe settings work after a restart of the gateway. Without a service it then runs in this terminal.")
            if _yes(ask("Restart it now? (y/N): ")):
                return restart()
        except (EOFError, KeyboardInterrupt):
            say("")
    say("Start or restart the gateway yourself: hermes gateway restart")
    return code
