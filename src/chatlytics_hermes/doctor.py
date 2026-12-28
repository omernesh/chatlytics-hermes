"""chatlytics plugin self-check CLI (v4.2.0, P3 survivability).

Run through hermes-agent, which finds the plugin and the profile's settings::

    hermes chatlytics doctor
    hermes -p <profile> chatlytics doctor

When the plugin doesn't load there is no ``hermes chatlytics``. Then run the module with the Python
hermes-agent uses::

    PYTHONPATH=~/.hermes/plugins/chatlytics/src <hermes python> -m chatlytics_hermes.doctor

Prints one ``PASS — ...`` / ``FAIL — ...`` line per check and exits non-zero
if ANY check fails. A ``WARN`` line is something to look at, and doesn't count as a failure. Designed for the "gateway boots with 2 platforms instead
of 3 and nobody notices" failure class: when the bot goes silent, this is the
first command an operator runs.

Checks:

a. plugin directory present (``$HERMES_HOME/plugins/chatlytics`` with the
   root ``__init__.py`` shim) — the durable directory-plugin install channel
b. config readable + auth token present (``CHATLYTICS_BOT_TOKEN`` preferred,
   legacy ``CHATLYTICS_API_KEY`` fallback)
c. base_url reachable — ``GET /health``
d. token valid — ``GET /api/v1/bot/me`` (prints the bot name)
e. bot stream enabled — a NON-consuming probe of ``/api/v1/bot/stream``:
   an upgrade request WITHOUT the subprotocol. The server answers 426 when
   the stream is on (pass) and 404 when it is off (fail: the bot cannot
   receive), before it reads the token, so the probe can never take over
   (4409) the live gateway's socket.
f. hermes-agent version >= plugin floor (no-downgrade guard)

Warnings:

- webhook mode while the bot has no webhook address: it probably gets no messages (issue #107)
- the gateway runs other code than the plugin folder has: see :mod:`.loaded`
- no ``allow_admin_from``: the plugin doesn't know who the owner is (issue #109)

Network checks share one sync ``httpx.Client`` and classify failures through
:func:`chatlytics_hermes.diagnostics.map_connect_error` so the doctor's FAIL
lines carry the same actionable fixes the adapter logs at runtime.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import httpx

from . import loaded
from .diagnostics import (
    DNS_BASE_URL,
    check_hermes_agent_version,
    extract_bot_name,
    inbound_warning,
    installed_hermes_agent_version,
    map_connect_error,
)

# (ok, message) — every check returns this shape so doctor() can render a
# uniform PASS/FAIL report and tests can assert on each check in isolation.
CheckResult = Tuple[bool, str]

# Network-check timeout.
_HTTP_TIMEOUT = httpx.Timeout(connect=10.0, read=30.0, write=10.0, pool=10.0)


def _host_env() -> Dict[str, str]:
    """The profile's ``.env``, read by hermes-agent. Empty without one, or outside its Python."""
    try:
        from hermes_cli.config import load_env

        return dict(load_env())
    except Exception:  # noqa: BLE001 -- the doctor must run when the host can't
        return {}


def _setting(name: str) -> str:
    """An environment setting as the gateway sees it: the profile's ``.env`` wins over the shell."""
    return (_host_env().get(name) or os.getenv(name) or "").strip()


def _host_extra() -> Optional[Dict[str, Any]]:
    """The plugin's settings as the gateway gets them, or None outside a host that has the plugin loaded."""
    before = dict(os.environ)
    try:
        from gateway.config import Platform, load_gateway_config

        found = load_gateway_config().platforms.get(Platform("chatlytics"))
        return None if found is None else dict(found.extra or {})
    except Exception:  # noqa: BLE001 -- see _host_env
        return None
    finally:
        # It writes other platforms' settings into the environment, which a gateway started from here would inherit.
        if dict(os.environ) != before:
            os.environ.clear()
            os.environ.update(before)


def _extra() -> Dict[str, Any]:
    """The plugin's settings in the profile's ``config.yaml``.

    DO NOT merge them here when the host can say it: which of the places count, and which wins, differs between
    hermes-agent versions.
    """
    settings = _host_extra()
    if settings is not None:
        return settings
    try:
        from hermes_cli.config import load_config

        config = load_config()
        gateway = config.get("gateway") or {}
        merged: Dict[str, Any] = {}
        # The places hermes-agent reads (gateway/config_loader.py), a later one wins.
        for places in (gateway.get("platforms"), config.get("platforms"), gateway, config):
            block = (places or {}).get("chatlytics") or {}
            merged.update(block)
            merged.update(block.get("extra") or {})
        return merged
    except Exception:  # noqa: BLE001 -- see _host_env
        return {}


def resolve_base_url(base_url: Optional[str] = None) -> str:
    """CLI arg > env > config.yaml > the cloud default."""
    return (
        (base_url or "").strip()
        or _setting("CHATLYTICS_BASE_URL")
        or str(_extra().get("base_url") or "").strip()
        # Default mirrors ChatlyticsAdapter / _standalone_send (v4.1.2
        # token-only onboarding). Override it only for a self-hosted gateway.
        or DNS_BASE_URL
    )


def resolve_token(token: Optional[str] = None) -> str:
    """CLI arg, then the adapter's order: bot token (env, config.yaml), then the legacy key (env, config.yaml)."""
    extra = _extra()
    return (
        (token or "").strip()
        or _setting("CHATLYTICS_BOT_TOKEN")
        or str(extra.get("bot_token") or "").strip()
        or _setting("CHATLYTICS_API_KEY")
        or str(extra.get("api_key") or "").strip()
    )


def inbound_mode_is_set() -> bool:
    return bool(_setting("CHATLYTICS_INBOUND_MODE") or _extra().get("inbound_mode"))


# DO NOT rename it to CHATLYTICS_ALLOW_ALL_USERS: the beta's guide named that one, and an old line would open the bot.
ANSWER_EVERYONE = "CHATLYTICS_ANSWER_EVERYONE"


def answers_everyone() -> Optional[str]:
    """The setting that lets everybody in, else None. hermes-agent reads both and takes the same words for yes."""
    on = ("true", "1", "yes")
    return next((name for name in (ANSWER_EVERYONE, "GATEWAY_ALLOW_ALL_USERS") if _setting(name).lower() in on), None)


def answer_everyone_is_set() -> bool:
    return bool(_setting(ANSWER_EVERYONE))


def owner_setting(key: str = "allow_admin_from") -> Any:
    return _extra().get(key)


def owner_is_set() -> bool:
    return bool(owner_setting())


def resolve_inbound_mode() -> str:
    """Env > config.yaml > ``webhook``, as in the adapter."""
    return (_setting("CHATLYTICS_INBOUND_MODE") or str(_extra().get("inbound_mode") or "") or "webhook").strip().lower()


def default_plugins_dir() -> Path:
    """``$HERMES_HOME/plugins/chatlytics`` (``~/.hermes`` when HERMES_HOME unset)."""
    home = os.getenv("HERMES_HOME")
    base = Path(home).expanduser() if home else Path.home() / ".hermes"
    return base / "plugins" / "chatlytics"


def check_plugin_dir(plugin_dir: Optional[Path] = None) -> CheckResult:
    """(a) Directory-plugin install present (the update-survivable channel)."""
    target = plugin_dir if plugin_dir is not None else default_plugins_dir()
    shim = target / "__init__.py"
    if target.is_dir() and shim.is_file():
        return True, f"plugin dir present: {target} (directory-plugin shim found)"
    # Fallback: a pip entry-point install also works — it just does NOT
    # survive a hermes-agent update (setup-hermes.sh rm -rf venv).
    try:
        from importlib.metadata import PackageNotFoundError, version

        pip_version = version("chatlytics-hermes")
    except Exception:  # noqa: BLE001 — PackageNotFoundError + metadata quirks
        pip_version = None
    if pip_version:
        return True, (
            f"plugin dir {target} missing, but pip install chatlytics-hermes "
            f"{pip_version} found. WARNING: pip installs do NOT survive "
            "hermes-agent updates — prefer `hermes plugins install "
            "omernesh/chatlytics-hermes` (directory plugin)."
        )
    return False, (
        f"plugin dir {target} missing (no __init__.py shim) and no pip "
        "install found. Fix: `hermes plugins install "
        "omernesh/chatlytics-hermes && hermes plugins enable chatlytics`."
    )


def check_config(token: str) -> CheckResult:
    """(b) Auth token present in config/env."""
    if not token:
        return False, (
            "no auth token: set CHATLYTICS_BOT_TOKEN (sk_bot_..., create via "
            "app.chatlytics.ai → Bots) in the gateway profile config/.env. "
            "Legacy CHATLYTICS_API_KEY also accepted."
        )
    if token.startswith("sk_bot_"):
        return True, "auth token present (bot token, sk_bot_*)"
    return True, (
        "auth token present (legacy operator api_key shape — migrate to a "
        "per-bot CHATLYTICS_BOT_TOKEN)"
    )


def check_hermes_agent() -> CheckResult:
    """(f) hermes-agent meets the plugin floor (no-downgrade guard)."""
    msg = check_hermes_agent_version()
    if msg:
        return False, msg
    installed = installed_hermes_agent_version()
    if installed:
        return True, f"hermes-agent {installed} >= plugin floor"
    return True, "hermes-agent version undeterminable (not installed here?) — skipping floor check"


def check_health(client: httpx.Client) -> CheckResult:
    """(c) base_url reachable — GET /health."""
    try:
        resp = client.get("/health")
    except httpx.RequestError as exc:
        return False, f"GET /health failed: {map_connect_error(exc=exc)}"
    if resp.status_code != 200:
        return False, (
            f"GET /health returned HTTP {resp.status_code}: "
            f"{map_connect_error(status_code=resp.status_code)}"
        )
    return True, "base_url reachable (GET /health 200)"


def check_bot_me(client: httpx.Client, answer: Optional[List[Any]] = None) -> CheckResult:
    """(d) token valid — GET /api/v1/bot/me, prints bot name. ``answer`` gets the server's answer."""
    try:
        resp = client.get("/api/v1/bot/me")
    except httpx.RequestError as exc:
        return False, f"GET /api/v1/bot/me failed: {map_connect_error(exc=exc)}"
    if resp.status_code in (401, 403):
        return False, (
            f"GET /api/v1/bot/me returned HTTP {resp.status_code}: "
            f"{map_connect_error(status_code=401)}"
        )
    if resp.status_code != 200:
        return False, (
            f"GET /api/v1/bot/me returned HTTP {resp.status_code}: "
            f"{map_connect_error(status_code=resp.status_code)}"
        )
    try:
        payload: Any = resp.json()
    except Exception:  # noqa: BLE001
        payload = None
    if answer is not None:
        answer.append(payload)
    name = extract_bot_name(payload)
    if name:
        return True, f"token valid — authenticated as {name}"
    return True, "token valid (200 from /api/v1/bot/me; no bot name in payload)"


def check_stream(client: httpx.Client) -> CheckResult:
    """(e) bot stream on? Non-consuming probe (no subprotocol → 426 / 404)."""
    import base64
    import os as _os

    try:
        resp = client.get(
            "/api/v1/bot/stream",
            headers={
                "Upgrade": "websocket",
                "Connection": "Upgrade",
                "Sec-WebSocket-Version": "13",
                "Sec-WebSocket-Key": base64.b64encode(_os.urandom(16)).decode(),
            },
        )
    except httpx.RequestError as exc:
        return False, f"stream probe failed: {map_connect_error(exc=exc)}"
    if resp.status_code == 426:
        return True, "bot stream enabled — pull mode receives over the WebSocket stream"
    if resp.status_code == 404:
        return False, (
            "bot stream not enabled on this server (404), so the bot cannot "
            "receive messages; enable the stream on the server"
        )
    return False, (
        f"stream probe returned HTTP {resp.status_code} (expected 426 or 404): "
        f"{map_connect_error(status_code=resp.status_code)}"
    )


def doctor(
    base_url: Optional[str] = None,
    token: Optional[str] = None,
    plugin_dir: Optional[Path] = None,
    *,
    print_fn: Callable[[str], Any] = print,
) -> int:
    """Run all checks; print PASS/FAIL per item; return 0 iff all passed."""
    resolved_url = resolve_base_url(base_url)
    resolved_token = resolve_token(token)

    mode = resolve_inbound_mode()

    print_fn(f"chatlytics doctor — base_url={resolved_url}, inbound_mode={mode}")
    warnings: List[Tuple[str, str]] = []
    results: List[Tuple[str, CheckResult]] = [
        ("plugin-dir", check_plugin_dir(plugin_dir)),
        ("config", check_config(resolved_token)),
        ("hermes-agent", check_hermes_agent()),
    ]

    if resolved_token:
        headers = {
            "Authorization": f"Bearer {resolved_token}",
            "Accept": "application/json",
            "User-Agent": "chatlytics-hermes-doctor",
        }
    else:
        headers = {"Accept": "application/json", "User-Agent": "chatlytics-hermes-doctor"}
    with httpx.Client(
        base_url=resolved_url.rstrip("/"), timeout=_HTTP_TIMEOUT, headers=headers
    ) as client:
        results.append(("health", check_health(client)))
        if resolved_token:
            me: List[Any] = []
            results.append(("bot-me", check_bot_me(client, me)))
            inbound = inbound_warning(mode, me[0] if me else None)
            if inbound:
                warnings.append(("inbound", inbound))
            stream_on, about = check_stream(client)
            if stream_on and not results[-1][1][0]:
                # The probe never uses the token, so it can't say that this bot receives.
                about = "the server has the bot stream, but the bot-me check above failed: this bot gets no messages until that is fixed"
            results.append(("stream", (stream_on, about)))
        else:
            results.append(
                ("bot-me", (False, "skipped — no auth token (see config check)"))
            )
            results.append(
                ("stream", (False, "skipped — no auth token (see config check)"))
            )

    failures = 0
    for label, (ok, message) in results:
        status = "PASS" if ok else "FAIL"
        if not ok:
            failures += 1
        print_fn(f"{status} — {label}: {message}")

    code = loaded.compare(plugin_dir if plugin_dir is not None else default_plugins_dir())
    if code is not None and code.ok:
        print_fn(f"PASS — code: {code.message}")
    elif code is not None:
        warnings.append(("code", code.message))
    if not owner_is_set():
        warnings.append(("owner", (
            "no allow_admin_from in config.yaml, so the plugin doesn't know who the owner is: every chat, the owner's "
            "own too, has limited reading and no owner's memory. Fix: hermes chatlytics setup."
        )))
    elif not owner_setting("group_allow_admin_from"):
        # Not a warning: a bot that is only used in direct chats needs nothing.
        print_fn("INFO — groups: no group_allow_admin_from in config.yaml, so in a group the bot answers you only if other "
                 "settings let you in. To be the owner there too: hermes chatlytics setup.")
    for label, message in warnings:
        print_fn(f"WARN — {label}: {message}")

    if failures:
        print_fn(f"doctor: {failures} check(s) FAILED")
        return 1
    print_fn("doctor: all checks passed" + (f", but see the {len(warnings)} warning(s) above" if warnings else ""))
    return 0


def _add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--base-url",
        default=None,
        help=f"Gateway base URL (default: $CHATLYTICS_BASE_URL or {DNS_BASE_URL})",
    )
    parser.add_argument(
        "--token",
        action="store_true",  # never a value: it would show in the process list and the shell history
        help="Ask for a bot token to check, instead of using the one that is set",
    )
    parser.add_argument(
        "--plugins-dir",
        default=None,
        help="Plugin install dir to check (default: $HERMES_HOME/plugins/chatlytics)",
    )


def ask_secret(prompt: str) -> str:
    try:
        from hermes_cli.secret_prompt import masked_secret_prompt as ask
    except ImportError:  # hermes-agent 0.14
        from getpass import getpass as ask
    return ask(prompt)


def _run(args: argparse.Namespace) -> int:
    plugin_dir = Path(args.plugins_dir).expanduser() if args.plugins_dir else None
    token = None
    if args.token:
        try:
            token = ask_secret("Bot token: ").strip()
        except (EOFError, KeyboardInterrupt):
            token = ""
        if not token:
            print("No token given.")
            return 1
    return doctor(base_url=args.base_url, token=token, plugin_dir=plugin_dir)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m chatlytics_hermes.doctor",
        description="Self-check the chatlytics Hermes plugin environment.",
    )
    _add_arguments(parser)
    return _run(parser.parse_args(argv))


def setup_cli(parser: argparse.ArgumentParser) -> None:
    """``hermes chatlytics doctor`` and ``setup``: hermes-agent hands over the parser of ``hermes chatlytics``."""
    commands = parser.add_subparsers(dest="chatlytics_command", metavar="{setup,doctor}", required=True)
    commands.add_parser("setup", help="Ask for the settings that are still missing, and save them")
    _add_arguments(commands.add_parser("doctor", help="Check the plugin's setup and the connection to chatlytics"))


def run_cli(args: argparse.Namespace) -> None:
    # hermes-agent ignores a returned number, so exit with it.
    if args.chatlytics_command == "setup":
        from .setup import setup

        sys.exit(setup())
    sys.exit(_run(args))


if __name__ == "__main__":  # pragma: no cover — exercised via main() tests
    sys.exit(main())
