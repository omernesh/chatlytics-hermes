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

import pytest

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
    # v5.0.0: the default transport is ``auto`` (WebSocket stream first).
    # The pre-5.0 suites mock long-poll with respx (httpx only) and never
    # stand up a WebSocket server, so pin them to long-poll. The stream
    # suites (tests/test_stream*.py) delete or override this themselves.
    monkeypatch.setenv("CHATLYTICS_TRANSPORT", "longpoll")
    monkeypatch.delenv("CHATLYTICS_STREAM_REPROBE_S", raising=False)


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
