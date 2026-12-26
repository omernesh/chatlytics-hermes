"""``hermes chatlytics setup``: what a new user must set, asked once (issues #107 and #109).

It only fills in what is missing. DO NOT let it change a setting that is there, or switch a gateway that may
already receive by webhook to pull mode without a yes: running it on a working gateway must be harmless.
"""

from __future__ import annotations

import re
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


def _yes(answer: str) -> bool:
    return answer.strip().lower() in ("y", "yes")


def _shown(owner_id: str) -> str:
    number, _, domain = owner_id.partition("@")
    return owner_id if domain == "lid" else f"+{number}"


def setup(ask: Callable[[str], str] = input, ask_secret: Callable[[str], str] = doctor.ask_secret, say: Callable[[str], Any] = print) -> int:
    from hermes_cli.config import save_env_value, set_config_value

    say("Chatlytics setup. Settings that are already there stay as they are.\n")
    try:
        token = doctor.resolve_token()
        new = not token
        if token:
            say("1. Bot token: already set.")
        else:
            say("1. Bot token. Create one at https://app.chatlytics.ai (Bots, Create Bot). It is shown only once.")
            token = ask_secret("   Token (sk_bot_...): ").strip()
            if not token.startswith("sk_bot_"):
                say("   That isn't a bot token: it must start with sk_bot_. Nothing was saved. Run the setup again.")
                return 1
            save_env_value("CHATLYTICS_BOT_TOKEN", token)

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
                say(f"{'2. Receiving messages:' if new else '  '} set to longpoll, so the gateway opens the connection itself.")
            else:
                say("   Not changed.")

        if doctor.owner_is_set():
            say("3. Owner: already set.")
        else:
            say("3. Owner. The bot reads all your chats and uses your memory only in your own chat with it.")
            say("   Your phone number with country code. If you know your @lid id, add it after a comma.")
            ids = owner_ids(ask("   Number (Enter to skip): "))
            if ids and not _yes(ask(f"   Whoever has {' and '.join(map(_shown, ids))} becomes the owner. Correct? (y/N): ")):
                ids = []
            if ids:
                set_config_value("platforms.chatlytics.extra.allow_admin_from", ",".join(ids))
            else:
                say("   Not set." if ids == [] else "   That isn't a phone number with country code (8 to 15 digits). Not set.")
    except (EOFError, KeyboardInterrupt):
        say("\nStopped. What was already answered is saved. Run it in a terminal to finish: hermes chatlytics setup")
        return 1

    say("")
    code = doctor.doctor(print_fn=say)
    say("\nNow start or restart the gateway: hermes gateway restart (as a service) or hermes gateway run (without one).")
    say("Other people who write to the bot get a pairing code first. See docs/install.md, \"Who may talk to the bot\".")
    say("When a command needs your OK, the bot asks you on WhatsApp. Allow yourself some minutes for the answer: 60 seconds")
    say("are too short. To change it (seconds): hermes config set approvals.timeout 300")
    return code
