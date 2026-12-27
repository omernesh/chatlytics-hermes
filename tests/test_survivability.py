"""v4.2.0 P3 plugin-survivability tests.

Covers the four survivability surfaces added in v4.2.0:

1. **No-downgrade guard** — ``diagnostics.check_hermes_agent_version`` flags
   a hermes-agent OLDER than the plugin floor (the v4.1.1 ``==0.14.0`` pin
   once downgraded production 0.15.1 → 0.14.0 via a plain pip install) and
   ``register()`` logs it at ERROR without breaking the load.
2. **base_url error mapping** — ``diagnostics.map_connect_error`` classifies
   the recurring misconfigurations (dead Tailscale-style IP → timeout, wrong
   host/port → refused, rotated token → 401, proxy/tunnel cannot
   reach the gateway → 502) into actionable messages.
3. **Dead-inbound surfacing** — the inbound task's done-callback. Reconnect
   and backoff behaviour of the bot stream is in ``test_stream.py``.
4. **Doctor self-check + boot loud-failure** — ``chatlytics_hermes.doctor``
   PASS/FAIL checks against a respx-mocked gateway, and the unmissable
   ``CHATLYTICS PLUGIN FAILED TO LOAD:`` ERROR lines from ``register()`` /
   ``connect()``.

No network calls — gateway responses are scripted or mocked (respx).
"""

from __future__ import annotations

import asyncio
import logging
import re
from pathlib import Path
from typing import Any, Dict, List

import httpx
import pytest
import respx

from chatlytics_hermes import diagnostics
from chatlytics_hermes import doctor as doctor_mod
from chatlytics_hermes.adapter import (
    _LOAD_FAIL_PREFIX,
    ChatlyticsAdapter,
    ChatlyticsConnectError,
    register,
)
from chatlytics_hermes.diagnostics import (
    check_hermes_agent_version,
    extract_bot_name,
    map_connect_error,
    parse_version,
)
from tests._fixtures import FakePlatformConfig

BASE_URL = "https://gateway.test.chatlytics.ai"
BOT_TOKEN = "sk_bot_" + "A" * 43


# --- 1. No-downgrade guard ------------------------------------------------


def test_parse_version_shapes() -> None:
    assert parse_version("0.15.1") == (0, 15, 1)
    assert parse_version("0.14.0") == (0, 14, 0)
    assert parse_version("0.15.1rc1") == (0, 15, 1)
    assert parse_version("1.0") == (1, 0)
    assert parse_version("weird") == ()
    assert parse_version("") == ()


def test_version_guard_flags_downgrade() -> None:
    msg = check_hermes_agent_version("0.13.9")
    assert msg is not None
    # The message must carry the operator fix: --no-deps install discipline.
    assert "--no-deps" in msg
    assert "DOWNGRADED" in msg
    assert "0.13.9" in msg


def test_version_guard_passes_floor_and_above() -> None:
    assert check_hermes_agent_version("0.14.0") is None
    assert check_hermes_agent_version("0.14") is None
    assert check_hermes_agent_version("0.15.1") is None
    assert check_hermes_agent_version("1.0.0") is None


def test_version_guard_tolerates_unknown_version() -> None:
    # Unknown / undeterminable versions must NEVER flag (no false alarms
    # that scare an otherwise-working load).
    assert check_hermes_agent_version("") is None
    assert check_hermes_agent_version("garbage") is None


def test_version_guard_tolerates_missing_dist(monkeypatch) -> None:
    monkeypatch.setattr(
        diagnostics, "installed_hermes_agent_version", lambda: None
    )
    assert check_hermes_agent_version() is None


def test_register_logs_downgrade_error_but_still_registers(
    monkeypatch, caplog
) -> None:
    """A downgraded hermes-agent logs ERROR yet the platform still registers."""
    monkeypatch.setattr(
        diagnostics, "installed_hermes_agent_version", lambda: "0.13.0"
    )

    class MockCtx:
        def __init__(self) -> None:
            self.platforms: List[Dict[str, Any]] = []

        def register_platform(self, **kwargs: Any) -> None:
            self.platforms.append(kwargs)

    ctx = MockCtx()
    with caplog.at_level(logging.ERROR, logger="chatlytics_hermes.adapter"):
        register(ctx)

    assert len(ctx.platforms) == 1, "downgrade guard must not block the load"
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert any("DOWNGRADED" in r.getMessage() for r in errors)


# --- 2. base_url error mapping ---------------------------------------------


def test_map_timeout_points_at_dead_tailscale_ip() -> None:
    msg = map_connect_error(exc=httpx.ConnectTimeout("connect timed out after 30s"))
    assert "Tailscale" in msg
    assert "https://node.chatlytics.ai" in msg


def test_map_refused_points_at_wrong_host_port() -> None:
    msg = map_connect_error(exc=httpx.ConnectError("[Errno 111] Connection refused"))
    assert "host/port" in msg


def test_map_reset_is_transient_restart() -> None:
    msg = map_connect_error(exc=httpx.ReadError("Connection reset by peer"))
    assert "restart" in msg.lower()


def test_map_401_points_at_token_rotation() -> None:
    msg = map_connect_error(status_code=401)
    assert "401" in msg
    assert "Rotate" in msg or "rotate" in msg
    assert "CHATLYTICS_BOT_TOKEN" in msg


def test_map_502_points_at_the_proxy_in_front_of_the_gateway() -> None:
    msg = map_connect_error(status_code=502)
    assert "proxy or tunnel" in msg
    assert "poll" not in msg


@pytest.mark.parametrize(
    "symptom",
    [
        {"status_code": 502}, {"status_code": 500}, {"status_code": 401},
        {"exc": httpx.ReadError("")}, {"exc": httpx.ConnectTimeout("")}, {"exc": httpx.ConnectError("refused")},
    ],
)
def test_no_hint_names_a_private_address(symptom: dict) -> None:
    """Issue #9: a cloud gateway was told to use an address on a home network."""
    msg = map_connect_error(**symptom)
    assert not re.search(r"\b(?:10|127|192\.168|172\.(?:1[6-9]|2\d|3[01])|100)\.\d", msg)
    assert "LAN" not in msg and "on-prem" not in msg


def test_extract_bot_name_shapes() -> None:
    assert extract_bot_name({"name": "Robin"}) == "Robin"
    assert extract_bot_name({"bot": {"name": "BotDaddy"}}) == "BotDaddy"
    assert extract_bot_name({"bot_name": "Henry "}) == "Henry"
    assert extract_bot_name({"success": True}) is None
    assert extract_bot_name(None) is None
    assert extract_bot_name([1, 2]) is None


# --- 3. Dead-inbound surfacing ----------------------------------------------


def _make_adapter() -> ChatlyticsAdapter:
    extra: Dict[str, Any] = {
        "base_url": BASE_URL,
        "bot_token": BOT_TOKEN,
        "inbound_mode": "longpoll",
    }
    return ChatlyticsAdapter(FakePlatformConfig(extra=extra))


async def test_inbound_task_done_callback_logs_error_on_noncancelled_exit(
    caplog,
) -> None:
    """v4.5.1 (review-d3 X1 belt+suspenders): if the inbound task EVER completes
    without being cancelled, the done-callback logs an unmissable ERROR."""
    adapter = _make_adapter()
    adapter._running = True

    async def _boom() -> None:
        raise RuntimeError("loop contract violated")

    task = asyncio.get_running_loop().create_task(_boom())
    try:
        await task
    except RuntimeError:
        pass

    with caplog.at_level(logging.ERROR, logger="chatlytics_hermes.adapter"):
        adapter._on_poll_task_done(task)

    assert any(
        "inbound task EXITED" in r.getMessage()
        for r in caplog.records
        if r.levelno == logging.ERROR
    )


async def test_inbound_task_done_callback_silent_on_cancel_and_clean_shutdown(
    caplog,
) -> None:
    adapter = _make_adapter()

    # Cancellation (disconnect path) — silent.
    async def _forever() -> None:
        await asyncio.Event().wait()

    task = asyncio.get_running_loop().create_task(_forever())
    await asyncio.sleep(0)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass

    # Normal return while NOT running (teardown race) — silent.
    async def _noop() -> None:
        return None

    adapter._running = False
    done = asyncio.get_running_loop().create_task(_noop())
    await done

    with caplog.at_level(logging.ERROR, logger="chatlytics_hermes.adapter"):
        adapter._on_poll_task_done(task)
        adapter._on_poll_task_done(done)

    assert not any(
        "inbound task EXITED" in r.getMessage() for r in caplog.records
    )


async def test_connect_wires_done_callback_that_surfaces_inbound_death(
    caplog, monkeypatch
) -> None:
    """End-to-end wiring check: connect() attaches the done-callback, so a
    (contract-violating) inbound-loop death surfaces as the EXITED ERROR."""
    adapter = _make_adapter()

    # The stub must mirror the real signature — a zero-arg double would fail here
    # for the wrong reason (TypeError at spawn) instead of exercising the
    # done-callback path this test is about.
    async def _dying_loop(conn: Any) -> None:
        raise RuntimeError("escaped the catch-all somehow")

    monkeypatch.setattr(adapter, "_inbound_loop", _dying_loop)

    class _HealthyClient:
        base_url = BASE_URL

        async def get(self, path: str, **kwargs: Any) -> httpx.Response:
            return httpx.Response(
                200, json={"name": "TestBot"}, request=httpx.Request("GET", BASE_URL + path)
            )

        async def aclose(self) -> None:
            return None

    adapter._client = _HealthyClient()  # type: ignore[assignment]

    with caplog.at_level(logging.ERROR, logger="chatlytics_hermes.adapter"):
        assert await adapter.connect() is True
        # Let the task die and the done-callback fire.
        for _ in range(5):
            await asyncio.sleep(0)

    assert any(
        "inbound task EXITED" in r.getMessage()
        for r in caplog.records
        if r.levelno == logging.ERROR
    )


# --- 4. Boot loud-failure + doctor ------------------------------------------


def _adapter_with_token() -> ChatlyticsAdapter:
    return ChatlyticsAdapter(
        FakePlatformConfig(extra={"base_url": BASE_URL, "bot_token": BOT_TOKEN})
    )


async def test_connect_logs_identity_info_line(caplog) -> None:
    adapter = _adapter_with_token()
    with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
        router.get("/health").mock(return_value=httpx.Response(200, json={}))
        router.get("/api/v1/bot/me").mock(
            return_value=httpx.Response(200, json={"bot": {"name": "Robin"}})
        )
        with caplog.at_level(logging.INFO, logger="chatlytics_hermes.adapter"):
            assert await adapter.connect() is True
        await adapter.disconnect()

    identity = [
        r
        for r in caplog.records
        if "registered, authenticated as Robin" in r.getMessage()
    ]
    assert len(identity) == 1


async def test_connect_identity_probe_401_logs_unmissable_error(caplog) -> None:
    adapter = _adapter_with_token()
    with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
        router.get("/health").mock(return_value=httpx.Response(200, json={}))
        router.get("/api/v1/bot/me").mock(
            return_value=httpx.Response(401, json={"error": "bot_token_required"})
        )
        with caplog.at_level(logging.ERROR, logger="chatlytics_hermes.adapter"):
            # Probe failure must NOT fail connect() (control flow unchanged).
            assert await adapter.connect() is True
        await adapter.disconnect()

    errors = [r for r in caplog.records if _LOAD_FAIL_PREFIX in r.getMessage()]
    assert len(errors) == 1
    assert "rotate" in errors[0].getMessage().lower()


async def test_connect_identity_probe_failure_is_silent_besteffort(caplog) -> None:
    """A gateway without /api/v1/bot/me (legacy server) keeps the exact
    pre-v4.2.0 connect() behavior — no ERROR, connect succeeds."""
    adapter = _adapter_with_token()
    with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
        router.get("/health").mock(return_value=httpx.Response(200, json={}))
        router.get("/api/v1/bot/me").mock(
            return_value=httpx.Response(404, json={"error": "not_found"})
        )
        with caplog.at_level(logging.ERROR, logger="chatlytics_hermes.adapter"):
            assert await adapter.connect() is True
        await adapter.disconnect()

    assert not [r for r in caplog.records if _LOAD_FAIL_PREFIX in r.getMessage()]


async def test_connect_health_failure_logs_unmissable_error_with_hint(caplog) -> None:
    adapter = _adapter_with_token()
    with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
        router.get("/health").mock(
            side_effect=httpx.ConnectTimeout("connect timed out after 30s")
        )
        with caplog.at_level(logging.ERROR, logger="chatlytics_hermes.adapter"):
            with pytest.raises(ChatlyticsConnectError):
                await adapter.connect()

    errors = [r for r in caplog.records if _LOAD_FAIL_PREFIX in r.getMessage()]
    assert len(errors) == 1
    assert "Tailscale" in errors[0].getMessage()


async def test_connect_no_token_logs_unmissable_error(caplog) -> None:
    adapter = ChatlyticsAdapter(FakePlatformConfig(extra={"base_url": BASE_URL}))
    with caplog.at_level(logging.WARNING, logger="chatlytics_hermes.adapter"):
        assert await adapter.connect() is True
    await adapter.disconnect()

    errors = [r for r in caplog.records if _LOAD_FAIL_PREFIX in r.getMessage()]
    assert len(errors) == 1
    assert "CHATLYTICS_BOT_TOKEN" in errors[0].getMessage()


def test_register_failure_logs_unmissable_error_and_reraises(caplog) -> None:
    class BoomCtx:
        def register_platform(self, **kwargs: Any) -> None:
            raise RuntimeError("boom: registry exploded")

    with caplog.at_level(logging.ERROR, logger="chatlytics_hermes.adapter"):
        with pytest.raises(RuntimeError, match="registry exploded"):
            register(BoomCtx())

    errors = [r for r in caplog.records if _LOAD_FAIL_PREFIX in r.getMessage()]
    assert len(errors) == 1
    assert "2 platforms" in errors[0].getMessage()
    assert "doctor" in errors[0].getMessage()


def test_register_success_logs_confirmation_info(caplog) -> None:
    class MockCtx:
        def register_platform(self, **kwargs: Any) -> None:
            pass

    with caplog.at_level(logging.INFO, logger="chatlytics_hermes.adapter"):
        register(MockCtx())

    confirmations = [
        r for r in caplog.records if "chatlytics plugin registered" in r.getMessage()
    ]
    assert len(confirmations) == 1


# --- Doctor ------------------------------------------------------------------


def _plugin_dir(tmp_path: Path) -> Path:
    d = tmp_path / "plugins" / "chatlytics"
    d.mkdir(parents=True)
    (d / "__init__.py").write_text("# shim\n", encoding="utf-8")
    return d


@pytest.mark.parametrize(
    ("stream_status", "expected_code", "expected_line"),
    [
        pytest.param(426, 0, "PASS — stream: bot stream enabled", id="stream-on"),
        pytest.param(404, 1, "FAIL — stream: bot stream not enabled", id="stream-off"),
        pytest.param(503, 1, "FAIL — stream: stream probe returned HTTP 503", id="stream-error"),
    ],
)
def test_doctor_stream_check(tmp_path, stream_status, expected_code, expected_line) -> None:
    lines: List[str] = []
    with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
        router.get("/health").mock(return_value=httpx.Response(200, json={}))
        router.get("/api/v1/bot/me").mock(
            return_value=httpx.Response(200, json={"name": "Robin"})
        )
        router.get("/api/v1/bot/stream").mock(
            return_value=httpx.Response(stream_status)
        )
        code = doctor_mod.doctor(
            base_url=BASE_URL,
            token=BOT_TOKEN,
            plugin_dir=_plugin_dir(tmp_path),
            print_fn=lines.append,
        )
        paths = [call.request.url.path for call in router.calls]

    report = "\n".join(lines)
    assert code == expected_code, report
    assert expected_line in report
    assert paths == ["/health", "/api/v1/bot/me", "/api/v1/bot/stream"]


def test_doctor_all_pass(tmp_path) -> None:
    lines: List[str] = []
    with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
        router.get("/health").mock(return_value=httpx.Response(200, json={}))
        router.get("/api/v1/bot/me").mock(
            return_value=httpx.Response(200, json={"name": "Robin"})
        )
        router.get("/api/v1/bot/stream").mock(return_value=httpx.Response(426))
        code = doctor_mod.doctor(
            base_url=BASE_URL,
            token=BOT_TOKEN,
            plugin_dir=_plugin_dir(tmp_path),
            print_fn=lines.append,
        )

    assert code == 0, "\n".join(lines)
    report = "\n".join(lines)
    assert "authenticated as Robin" in report
    assert "FAIL" not in report
    assert "all checks passed" in report


def test_doctor_401_token_fails_with_rotate_hint(tmp_path) -> None:
    lines: List[str] = []
    with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
        router.get("/health").mock(return_value=httpx.Response(200, json={}))
        router.get("/api/v1/bot/me").mock(
            return_value=httpx.Response(401, json={"error": "bot_token_required"})
        )
        router.get("/api/v1/bot/stream").mock(return_value=httpx.Response(426))
        code = doctor_mod.doctor(
            base_url=BASE_URL,
            token=BOT_TOKEN,
            plugin_dir=_plugin_dir(tmp_path),
            print_fn=lines.append,
        )

    assert code == 1
    report = "\n".join(lines)
    assert "FAIL — bot-me" in report
    assert "rotate" in report.lower()
    assert "PASS — stream: the server has the bot stream, but the bot-me check above failed" in report
    assert "pull mode receives" not in report


def test_doctor_unreachable_base_url_maps_symptom(tmp_path) -> None:
    lines: List[str] = []
    with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
        router.get("/health").mock(
            side_effect=httpx.ConnectError("[Errno 111] Connection refused")
        )
        router.get("/api/v1/bot/me").mock(
            side_effect=httpx.ConnectError("[Errno 111] Connection refused")
        )
        router.get("/api/v1/bot/stream").mock(
            side_effect=httpx.ConnectError("[Errno 111] Connection refused")
        )
        code = doctor_mod.doctor(
            base_url=BASE_URL,
            token=BOT_TOKEN,
            plugin_dir=_plugin_dir(tmp_path),
            print_fn=lines.append,
        )

    assert code == 1
    report = "\n".join(lines)
    assert "FAIL — health" in report
    assert "host/port" in report


def test_doctor_no_token_fails_config_and_skips_authed_checks(tmp_path) -> None:
    lines: List[str] = []
    with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
        router.get("/health").mock(return_value=httpx.Response(200, json={}))
        code = doctor_mod.doctor(
            base_url=BASE_URL,
            token="",
            plugin_dir=_plugin_dir(tmp_path),
            print_fn=lines.append,
        )

    assert code == 1
    report = "\n".join(lines)
    assert "FAIL — config" in report
    assert "CHATLYTICS_BOT_TOKEN" in report
    assert "FAIL — bot-me: skipped" in report
    assert "FAIL — stream: skipped" in report
    # Unauthed reachability check still ran.
    assert "PASS — health" in report


def test_doctor_missing_plugin_dir_fails_without_pip_fallback(
    tmp_path, monkeypatch
) -> None:
    # Force the pip fallback to miss so the check is deterministic even in
    # venvs where chatlytics-hermes happens to be pip-installed.
    import importlib.metadata as _ilm

    def _no_dist(name: str) -> str:
        raise _ilm.PackageNotFoundError(name)

    monkeypatch.setattr(_ilm, "version", _no_dist)

    ok, message = doctor_mod.check_plugin_dir(tmp_path / "nope" / "chatlytics")
    assert ok is False
    assert "hermes plugins install" in message
