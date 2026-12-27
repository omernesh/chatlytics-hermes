"""Shared pytest fixtures for chatlytics-hermes tests.

The HERMES-02 test suite instantiates ``ChatlyticsAdapter`` directly,
which calls ``Platform("chatlytics")`` in ``BasePlatformAdapter.__init__``.
The v0.14.0 ``Platform`` enum accepts unknown values via ``_missing_()``
only when the name is either (a) a bundled plugin under
``plugins/platforms/`` (we are not bundled) or (b) registered in
``gateway.platform_registry.platform_registry``.

We seed the registry once per test session so all ``Platform("chatlytics")``
lookups succeed. HERMES-11 adds idempotent teardown so the registration
does not leak when the suite is embedded in a larger cross-plugin
pytest run (closes 02-MED-02 / IN-03).
"""

from __future__ import annotations

import asyncio

import pytest

from chatlytics_hermes import adapter as adapter_mod

# Env vars the adapter resolves via os.getenv() — see ChatlyticsAdapter
# _auth_token precedence and _standalone_send.
_CHATLYTICS_ENV_VARS = (
    "CHATLYTICS_BOT_TOKEN",
    "CHATLYTICS_API_KEY",
    "CHATLYTICS_BASE_URL",
    "CHATLYTICS_HOME_CHANNEL",
    "CHATLYTICS_ACCOUNT_ID",
    "CHATLYTICS_SESSION",  # deprecated v4.5.8 — no-op when CHATLYTICS_BOT_TOKEN set
    "CHATLYTICS_WEBHOOK_PORT",
    "CHATLYTICS_WEBHOOK_SECRET",
    "CHATLYTICS_LEXTROVE_LIMITED_SERVER",
    "CHATLYTICS_LEXTROVE_LIMITED_KEY_NAME",
)


@pytest.fixture(autouse=True)
def _memory_strip_ready(monkeypatch):
    """chatlytics#952 refuses summoned turns on a host that can't strip memory, and the
    test host is too old to. test_memory_strip.py restores the real check where it's tested."""
    from chatlytics_hermes import memory_strip

    monkeypatch.setattr(memory_strip, "strip_ready", lambda: None)
    monkeypatch.setattr(memory_strip.read_scope, "scope_ready", lambda: None)
    # chatlytics-hermes#31: a summon reads only with its limited key. test_limited_key.py tests the real check.
    monkeypatch.setattr(memory_strip.read_scope, "limited_key_problem", lambda: None)
    monkeypatch.setattr(memory_strip.read_scope, "limited_server_problem", lambda: None)
    # chatlytics#952: listing memory-provider tools needs hermes-agent's MemoryManager, which the test host
    # may not have. test_memory_strip.py tests the real one.
    monkeypatch.setattr(memory_strip, "track_memory_managers", lambda: None)


@pytest.fixture(autouse=True)
def _summon_delivery_ledger(monkeypatch, tmp_path):
    """chatlytics#956: the delivered-summons file stays per test and out of the real home."""
    from chatlytics_hermes import read_scope

    monkeypatch.setattr(read_scope, "_seen_path", lambda: tmp_path / read_scope._SEEN_FILE)
    read_scope._seen.clear()
    yield
    read_scope._seen.clear()


@pytest.fixture(autouse=True)
def _no_turn_left_over():
    """Many tests use the same made-up turn ids, so one test's limited turn must not limit the next test's."""
    from chatlytics_hermes import read_scope

    yield
    for turns in (read_scope._scopes, read_scope._chat_scopes, read_scope._chat_turns, read_scope._bound):
        turns.clear()


@pytest.fixture(autouse=True)
def _unacked_file(monkeypatch, tmp_path):
    """The same for the files of messages that wait for their acknowledgement, and of the loaded code."""
    from chatlytics_hermes import loaded, unacked

    monkeypatch.setattr(loaded, "_folders", lambda: [tmp_path])

    monkeypatch.setattr(unacked, "path_for", lambda bot: tmp_path / f"chatlytics-unacked-{bot}.json")


@pytest.fixture(autouse=True)
def _own_lock_folder(monkeypatch, tmp_path):
    """hermes-agent's token locks are shared by all processes of one user: two test runs would refuse each other."""
    monkeypatch.setenv("HERMES_GATEWAY_LOCK_DIR", str(tmp_path / "gateway-locks"))


@pytest.fixture(autouse=True)
def _isolate_chatlytics_env(monkeypatch):
    """Hermetic env: clear ambient ``CHATLYTICS_*`` before every test.

    Closes review LOW-01 (test env isolation). Without this, a developer
    running the suite with a real operator credential exported for the live
    MCP (``CHATLYTICS_API_KEY`` / ``CHATLYTICS_BOT_TOKEN``) leaks it into the
    adapter's ``os.getenv``-based ``_auth_token`` resolution — shadowing a
    fixture's ``extra.api_key`` and failing the Bearer-header assertions in
    test_outbound / test_media with the live key instead of the test key.
    Tests that need a credential ``monkeypatch.setenv`` it themselves after
    this autouse fixture has run.
    """
    for var in _CHATLYTICS_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.delenv("CHATLYTICS_TRANSPORT", raising=False)


@pytest.fixture(autouse=True)
def _no_real_bot_stream(request, monkeypatch):
    """Pull mode receives over a WebSocket. Only tests/test_stream*.py stand up a
    server for it; elsewhere a ``connect()`` in pull mode would dial the network,
    so the stream attempt just waits until it is cancelled.
    """
    if request.module.__name__.rsplit(".", 1)[-1].startswith("test_stream"):
        return

    async def _idle(**_kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr(adapter_mod, "run_stream_once", _idle)

@pytest.fixture(autouse=True)
def _clear_live_adapter_registry():
    """v4.5.2: hermetic live-adapter registry between tests.

    ``ChatlyticsAdapter.connect()`` registers the instance in the
    module-level ``_LIVE_ADAPTERS`` fallback (the BotDaddy
    "adapter is not connected" fix). Tests that connect() without a
    matching disconnect() must not leak a live adapter into the next
    test's ``_make_tool_handler`` lookup.
    """
    from chatlytics_hermes import adapter as _adapter_mod

    registries = (_adapter_mod._LIVE_ADAPTERS, _adapter_mod._LIVE_BY_PROFILE, _adapter_mod._SUMMON_ADAPTERS)
    for registry in registries:
        registry.clear()
    yield
    for registry in registries:
        registry.clear()


@pytest.fixture(scope="session", autouse=True)
def _register_chatlytics_platform():
    """Register the chatlytics platform in gateway.platform_registry.

    Required so ``Platform("chatlytics")`` resolves to a pseudo-member
    inside ``BasePlatformAdapter.__init__``. Hermes-side this is done
    by ``PluginContext.register_platform``; we replicate the minimum
    surface here for the unit-test environment.

    Teardown unregisters the entry **only if this fixture registered
    it** (idempotency guard). When embedded in a larger run where
    another fixture already registered chatlytics, leave the existing
    registration untouched.
    """
    try:
        from gateway.platform_registry import platform_registry, PlatformEntry
    except ImportError:
        # hermes-agent not installed -- tests that need it will fail
        # with a clearer error than ImportError on import of the
        # fixture itself.
        yield
        return

    # Idempotency guard: if chatlytics is already registered (embedded
    # run, prior session leak), leave the existing entry alone and
    # skip teardown so we don't yank state another consumer owns.
    if platform_registry.is_registered("chatlytics"):
        yield
        return

    entry = PlatformEntry(
        name="chatlytics",
        label="Chatlytics WhatsApp",
        adapter_factory=lambda cfg: None,  # tests instantiate the adapter directly
        check_fn=lambda: True,
        required_env=["CHATLYTICS_BASE_URL", "CHATLYTICS_API_KEY"],
        install_hint="pip install chatlytics-hermes",
        source="plugin",
    )
    platform_registry.register(entry)
    try:
        yield
    finally:
        try:
            platform_registry.unregister("chatlytics")
        except Exception:
            # Cleanup must never fail the test session. Swallow
            # whatever the registry raises (missing entry, repeated
            # teardown, etc.) and move on.
            pass
