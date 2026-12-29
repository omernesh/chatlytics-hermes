"""HERMES-01 acceptance tests for the chatlytics-hermes plugin contract.

These tests cover ROADMAP Phase 1 acceptance criteria 1, 2, 3, 5 in
pytest form.  Acceptance criterion 4 (clean-venv install with
hermes-agent installed) runs out-of-process via the dockerized smoke
documented in PLAN.md Task 3 and is exercised in HERMES-06 CI.

The tests deliberately avoid invoking ``adapter_factory`` so that the
suite runs without ``hermes-agent`` installed -- the import shim in
``chatlytics_hermes.adapter`` lets the bare-import smoke (criterion 1)
pass in any env.  HERMES-02 will add the first hermes-required
integration test once ``connect()`` is implemented.
"""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Any, Dict, List

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]


class MockCtx:
    """Minimal stand-in for the Hermes plugin registration context.

    HERMES-01 only exercises ``register_platform``; later phases extend
    this mock as additional ``ctx`` methods (``register_tool``,
    ``register_route``, etc.) become required.
    """

    def __init__(self) -> None:
        self.platforms: List[Dict[str, Any]] = []

    def register_platform(self, **kwargs: Any) -> None:
        self.platforms.append(kwargs)


def test_register_is_callable() -> None:
    """Acceptance criterion 1: the package exposes a callable ``register``."""
    from chatlytics_hermes import register

    assert callable(register)
    assert register.__name__ == "register"


def test_register_adds_chatlytics_platform() -> None:
    """Acceptance criterion 2 (the ROADMAP-named test)."""
    from chatlytics_hermes import register

    ctx = MockCtx()
    register(ctx)

    assert len(ctx.platforms) == 1, (
        "register() must call ctx.register_platform exactly once"
    )

    entry = ctx.platforms[0]
    assert entry["name"] == "chatlytics"
    assert entry["label"] == "Chatlytics WhatsApp"
    assert callable(entry["adapter_factory"])
    # v4.1.0: base_url is optional (DNS default) and the auth token is a
    # "one-of" (BOT_TOKEN or API_KEY) enforced at connect() time, so
    # required_env is empty. See adapter._auth_token guard.
    assert entry["required_env"] == []
    assert entry["install_hint"].startswith("hermes plugins install omernesh/chatlytics-hermes")
    assert "platform_hint" in entry
    hint = entry["platform_hint"]
    assert "Chatlytics" in hint or "WhatsApp" in hint


def test_register_declares_hermes_04_hooks() -> None:
    """HERMES-04 register() must declare the cron + env-enablement hooks.

    Originally written for HERMES-01 as a scope-discipline guard ("no
    deferred hooks present yet").  HERMES-04 now legitimately registers
    ``cron_deliver_env_var``, ``standalone_sender_fn``,
    ``env_enablement_fn``, and ``check_fn`` -- so this test flips
    polarity and asserts they ARE present.

    Hooks still owned by later phases (HERMES-05 tool surface) must
    remain absent.
    """
    from chatlytics_hermes import register

    ctx = MockCtx()
    register(ctx)
    entry = ctx.platforms[0]

    # HERMES-04 hooks MUST be present.
    assert entry.get("cron_deliver_env_var") == "CHATLYTICS_HOME_CHANNEL"
    assert callable(entry.get("standalone_sender_fn"))
    assert callable(entry.get("env_enablement_fn"))
    assert callable(entry.get("check_fn"))
    assert callable(entry.get("setup_fn"))  # `hermes gateway setup` (issue #107)
    # check_fn should be safe to call and return True (deps are pre-imported).
    assert entry["check_fn"]() is True

    # Hooks owned by later phases (HERMES-05 / HERMES-06) MUST stay absent.
    deferred_hooks = {
        "apply_yaml_config_fn",
        "validate_config",
        "is_connected",
        "allowed_users_env",
        "allow_all_env",
    }
    leaked = deferred_hooks & set(entry)
    assert not leaked, f"HERMES-04 leaked hooks owned by later phases: {leaked}"


def test_plugin_yaml_is_valid() -> None:
    """Acceptance criterion 3: ``plugin.yaml`` is valid YAML with the right shape.

    HERMES-V2 (Phase 336): in plugin v4.0 the required-env set changed —
    ``CHATLYTICS_BOT_TOKEN`` (per-bot bearer) is the new required field;
    ``CHATLYTICS_API_KEY`` moved to optional_env as a deprecated fallback.

    v4.1.2: ``CHATLYTICS_BASE_URL`` moved to optional_env (defaults to
    https://node.chatlytics.ai) — ``CHATLYTICS_BOT_TOKEN`` is now the SOLE
    required field (token-only onboarding).
    """
    manifest = yaml.safe_load((REPO_ROOT / "plugin.yaml").read_text(encoding="utf-8"))

    assert manifest["name"] == "chatlytics"
    assert manifest["kind"] == "platform"
    assert manifest["version"] == "5.12.0"

    required = {entry["name"] for entry in manifest["requires_env"]}
    assert required == {"CHATLYTICS_BOT_TOKEN"}

    # Optional env should include the webhook + cron knobs that later
    # phases consume.  Asserting the set keeps the manifest honest.
    # HERMES-V2: CHATLYTICS_API_KEY is now optional (deprecated fallback).
    # v4.1.0: CHATLYTICS_BASE_URL is now optional (DNS default).
    optional = {entry["name"] for entry in manifest["optional_env"]}
    assert {
        "CHATLYTICS_BASE_URL",
        "CHATLYTICS_API_KEY",
        "CHATLYTICS_ACCOUNT_ID",
        "CHATLYTICS_WEBHOOK_PORT",
        "CHATLYTICS_WEBHOOK_SECRET",
        "CHATLYTICS_HOME_CHANNEL",
    } <= optional

    # Bot token + api key + webhook secret must be marked as password fields so the
    # ``hermes config`` wizard masks them on entry.
    by_name = {entry["name"]: entry for entry in (
        manifest["requires_env"] + manifest["optional_env"]
    )}
    assert by_name["CHATLYTICS_BOT_TOKEN"]["password"] is True
    assert by_name["CHATLYTICS_API_KEY"]["password"] is True
    assert by_name["CHATLYTICS_WEBHOOK_SECRET"]["password"] is True


def test_pyproject_declares_hermes_entry_point() -> None:
    """Acceptance criterion 5 + dependency-pin sanity in test form."""
    data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))

    entry_points = data["project"]["entry-points"]["hermes_agent.plugins"]
    # v4.1: bare-module entry point (Hermes-compat fix #1 carried forward
    # from the production host) — NOT the "chatlytics_hermes:register" colon form, which
    # made Hermes' PluginManager fail to load the plugin.
    assert entry_points["chatlytics"] == "chatlytics_hermes"

    project = data["project"]
    assert project["version"] == "5.12.0"  # v5.12.0 (group messages the bot only reads start no turn, chatlytics.ai#2251); v5.11.0 (a contact's /retry doesn't repeat the owner's message, #25); v5.10.0 (large files, a queue for refused files, setup in two commands); v5.9.0 (files in a reply, messages kept across a restart); v5.8.0 (setup and doctor commands, media as files); v5.7.0 (chatlytics_dispatch send verbs go through /send, #45); v5.6.1 (chatlytics_poll sends via /send, #43); v5.6.0 (edits go through /send edit_message_id, omernesh/chatlytics.ai#1102); v5.5.1 (tests run against hermes v0.23.1); v5.5.0 (summon reads through a limited Lextrove key, #31); v5.4.0 (summon read scope, detached conversations, version single-sourced); v5.3.2 (host import retry); v5.3.1 (approval keywords; v5.3.0 memory strip on summoned turns, chatlytics#952); v5.2.0 (fromMe turn context, chatlytics#956); v5.0.3 (gateway instance id, #838); v5.0.2 (hermes 0.22.5 native admission); v5.0.0 (bot stream, chatlytics#793); v4.8.2 (#5); v4.8.1 — hermes-agent dropped from deps (#4).
    assert project["name"] == "chatlytics-hermes"

    deps = project["dependencies"]
    # v4.8.1 (#4): hermes-agent is the host, NOT a dependency. See
    # tests/test_no_host_dependency.py for the full guard.
    assert not any(dep.lower().startswith("hermes") for dep in deps)
    assert any(dep.startswith("httpx>=0.27") for dep in deps)
    assert any(dep.startswith("aiohttp>=3.9") for dep in deps)
    assert all(not dep.startswith("flask") for dep in deps), (
        "flask must be removed; HERMES-03 uses aiohttp for the webhook server"
    )


def test_user_agent_and_log_version_follow_the_package_version() -> None:
    # Both were hand-edited strings that stayed at 5.0.3 for four releases.
    import chatlytics_hermes
    from chatlytics_hermes import adapter
    from chatlytics_hermes.client import USER_AGENT

    assert USER_AGENT == f"chatlytics-hermes/{chatlytics_hermes.__version__}"
    assert adapter._PLUGIN_VERSION == chatlytics_hermes.__version__
