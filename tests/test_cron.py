"""HERMES-04 acceptance test for the out-of-process cron sender.

The ``_standalone_send`` coroutine is the hook Hermes invokes when
``hermes cron`` runs in a separate process from ``hermes gateway`` --
without this hook, ``deliver=chatlytics`` cron jobs fail with "No live
adapter for platform chatlytics".

This test does not require an adapter instance; the coroutine is a
top-level module function that takes the host's ``(pconfig, chat_id, text)`` or ``text`` and a free-form
``**kwargs`` for forward-compat with the Hermes cron call shape.
"""

from __future__ import annotations

import importlib
import json as _json

import httpx
import pytest
import respx

from chatlytics_hermes import read_scope
from chatlytics_hermes.adapter import _parse_send_target, _standalone_send

BASE_URL = "https://gateway.test.chatlytics.ai"
API_KEY = "test-api-key-abc123"
BOT_TOKEN = "sk_bot_test_cron_token_0000000000000000000000"
HOME = "120363100000000000@g.us"


async def test_cron_deliver_env_var_routes_to_standalone_sender(monkeypatch) -> None:
    """AC-8: standalone_sender_fn posts to /api/v1/send with HOME_CHANNEL chatId."""
    monkeypatch.delenv("CHATLYTICS_BOT_TOKEN", raising=False)
    monkeypatch.setenv("CHATLYTICS_BASE_URL", BASE_URL)
    monkeypatch.setenv("CHATLYTICS_API_KEY", API_KEY)
    monkeypatch.setenv("CHATLYTICS_HOME_CHANNEL", HOME)

    with respx.mock(base_url=BASE_URL, assert_all_called=True) as router:
        send_route = router.post("/api/v1/send").mock(
            return_value=httpx.Response(
                200, json={"success": True, "messageId": "m-cron"}
            )
        )
        result = await _standalone_send("cron payload")

    assert result["success"] is True
    assert result.get("messageId") == "m-cron"

    body = _json.loads(send_route.calls.last.request.content)
    assert body == {"chatId": HOME, "text": "cron payload"}

    # Bearer auth was injected by the fresh httpx client.
    assert send_route.calls.last.request.headers["authorization"] == f"Bearer {API_KEY}"


async def test_standalone_send_prefers_bot_token_over_api_key(monkeypatch) -> None:
    """v4.1.3 MD-01: CHATLYTICS_BOT_TOKEN wins over legacy CHATLYTICS_API_KEY.

    A token-only cron deployment (sk_bot_* set, api_key absent) must send;
    when both are present the per-bot token is the Bearer carried to the
    gateway's gated /api/v1/send.
    """
    monkeypatch.setenv("CHATLYTICS_BASE_URL", BASE_URL)
    monkeypatch.setenv("CHATLYTICS_BOT_TOKEN", BOT_TOKEN)
    monkeypatch.setenv("CHATLYTICS_API_KEY", API_KEY)
    monkeypatch.setenv("CHATLYTICS_HOME_CHANNEL", HOME)

    with respx.mock(base_url=BASE_URL, assert_all_called=True) as router:
        send_route = router.post("/api/v1/send").mock(
            return_value=httpx.Response(200, json={"success": True, "messageId": "m-bot"})
        )
        result = await _standalone_send("cron payload")

    assert result["success"] is True
    assert send_route.calls.last.request.headers["authorization"] == f"Bearer {BOT_TOKEN}"


async def test_standalone_send_bot_token_only(monkeypatch) -> None:
    """v4.1.3 MD-01: api_key absent + bot_token present still sends (no guard trip)."""
    monkeypatch.setenv("CHATLYTICS_BASE_URL", BASE_URL)
    monkeypatch.setenv("CHATLYTICS_BOT_TOKEN", BOT_TOKEN)
    monkeypatch.delenv("CHATLYTICS_API_KEY", raising=False)
    monkeypatch.setenv("CHATLYTICS_HOME_CHANNEL", HOME)

    with respx.mock(base_url=BASE_URL, assert_all_called=True) as router:
        send_route = router.post("/api/v1/send").mock(
            return_value=httpx.Response(200, json={"success": True})
        )
        result = await _standalone_send("hi")

    assert result["success"] is True
    assert send_route.calls.last.request.headers["authorization"] == f"Bearer {BOT_TOKEN}"


async def test_standalone_send_returns_error_when_env_unset(monkeypatch) -> None:
    """Forward-compat: missing env vars yield {error:...} -- never raise.

    Hermes's cron pipeline interprets the return dict directly; raising
    would crash the whole cron tick.
    """
    monkeypatch.delenv("CHATLYTICS_BASE_URL", raising=False)
    monkeypatch.delenv("CHATLYTICS_BOT_TOKEN", raising=False)
    monkeypatch.delenv("CHATLYTICS_API_KEY", raising=False)
    monkeypatch.delenv("CHATLYTICS_HOME_CHANNEL", raising=False)
    result = await _standalone_send("anything")
    assert "error" in result
    assert "CHATLYTICS_HOME_CHANNEL" in result["error"] or "BASE_URL" in result["error"]


async def test_standalone_send_accepts_extra_kwargs(monkeypatch) -> None:
    """Hermes may call with thread_id / media_files; signature must accept."""
    monkeypatch.delenv("CHATLYTICS_BOT_TOKEN", raising=False)
    monkeypatch.setenv("CHATLYTICS_BASE_URL", BASE_URL)
    monkeypatch.setenv("CHATLYTICS_API_KEY", API_KEY)
    monkeypatch.setenv("CHATLYTICS_HOME_CHANNEL", HOME)
    with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
        router.post("/api/v1/send").mock(
            return_value=httpx.Response(200, json={"success": True})
        )
        # Should not raise on unknown kwargs.
        result = await _standalone_send(
            "hi",
            thread_id="t-1",
            media_files=["/tmp/x.png"],
            force_document=True,
        )
    assert result["success"] is True


# --- Issue #67: the host calls (pconfig, chat_id, text, ...) -----------------

TARGET = "15550001111@lid"


class _PConfig:
    def __init__(self, **extra) -> None:
        self.extra = extra


@pytest.fixture
def cron_env(monkeypatch):
    monkeypatch.setenv("CHATLYTICS_BASE_URL", BASE_URL)
    monkeypatch.setenv("CHATLYTICS_BOT_TOKEN", BOT_TOKEN)
    monkeypatch.delenv("CHATLYTICS_API_KEY", raising=False)
    monkeypatch.setenv("CHATLYTICS_HOME_CHANNEL", HOME)
    return monkeypatch


async def _sent(*args, base=BASE_URL, **kwargs):
    with respx.mock(base_url=base, assert_all_called=True) as router:
        route = router.post("/api/v1/send").mock(
            return_value=httpx.Response(200, json={"success": True, "messageId": "m-1"})
        )
        result = await _standalone_send(*args, **kwargs)
    request = route.calls.last.request
    return result, _json.loads(request.content), request.headers["authorization"]


HOST_KWARGS = {"thread_id": None, "media_files": [], "force_document": False}


async def test_host_call_goes_to_the_named_chat_not_home(cron_env) -> None:
    result, body, _ = await _sent(_PConfig(), TARGET, "cron payload", **HOST_KWARGS)
    assert result["success"] is True
    assert body == {"chatId": TARGET, "text": "cron payload"}


async def test_host_call_needs_no_home_channel(cron_env) -> None:
    cron_env.delenv("CHATLYTICS_HOME_CHANNEL")
    _, body, _ = await _sent(_PConfig(), TARGET, "hi", **HOST_KWARGS)
    assert body["chatId"] == TARGET


@pytest.mark.parametrize("chat_id", [None, "", "  "])
async def test_host_call_without_a_chat_uses_home(cron_env, chat_id) -> None:
    _, body, _ = await _sent(None, chat_id, "hi", **HOST_KWARGS)
    assert body["chatId"] == HOME


async def test_earlier_call_style_takes_chat_id_keyword(cron_env) -> None:
    _, body, _ = await _sent("hi", chat_id=TARGET)
    assert body == {"chatId": TARGET, "text": "hi"}


async def test_config_supplies_what_the_environment_lacks(cron_env) -> None:
    other = "https://other.test.chatlytics.ai"
    pconfig = _PConfig(bot_token="sk_bot_from_config", base_url=other)
    # The environment wins while it is set, as in the adapter.
    _, _, auth = await _sent(pconfig, TARGET, "hi", **HOST_KWARGS)
    assert auth == f"Bearer {BOT_TOKEN}"
    cron_env.delenv("CHATLYTICS_BOT_TOKEN")
    cron_env.delenv("CHATLYTICS_BASE_URL")
    _, _, auth = await _sent(pconfig, TARGET, "hi", base=other, **HOST_KWARGS)
    assert auth == "Bearer sk_bot_from_config"


async def _job(monkeypatch, tmp_path, text, names, answers, **kwargs):
    """Send ``text`` and one file per name: the result and what the server got. ``answers`` are for each send, in order."""
    files = []
    for name in names:
        path = tmp_path / name
        path.write_bytes(b"data of " + name.encode())
        files.append((str(path), kwargs.get("is_voice", False)))
    with respx.mock(base_url=BASE_URL) as router:
        route = router.post("/api/v1/send").mock(side_effect=answers)
        result = await _standalone_send(
            _PConfig(), TARGET, text, thread_id=None, media_files=files, force_document=kwargs.get("force_document", False))
    return result, [_json.loads(call.request.content) for call in route.calls]


def _ok(message_id="m-1"):
    return httpx.Response(200, json={"success": True, "messageId": message_id})


_FULL = {"error": "[mimicry] Send blocked: Burst cap reached (5/5 in 60s)", "blocked": True}


async def test_a_job_sends_its_text_and_then_its_files(cron_env, tmp_path) -> None:
    names = ["report.pdf", "chart.png", "clip.mp4", "song.mp3", "tts_1.mp3"]
    result, bodies = await _job(cron_env, tmp_path, "report", names, [_ok(f"m-{n}") for n in range(6)])
    assert bodies[0] == {"chatId": TARGET, "text": "report"}
    assert [body["type"] for body in bodies[1:]] == ["file", "image", "video", "file", "voice"]
    assert [body["file"]["filename"] for body in bodies[1:]] == names
    assert all(body["chatId"] == TARGET and "text" not in body for body in bodies[1:])
    # The id of the text: a reply to it is about the job.
    assert result["success"] and result["message_id"] == "m-0" and result["media_delivered"] and "warnings" not in result


async def test_a_job_can_send_only_a_file(cron_env, tmp_path) -> None:
    result, bodies = await _job(cron_env, tmp_path, " ", ["chart.png"], [_ok("m-7")])
    assert [body["type"] for body in bodies] == ["image"]
    assert result == {"success": True, "media_delivered": True, "message_id": "m-7"}
    _, bodies = await _job(cron_env, tmp_path, "", ["chart.png"], [_ok()], force_document=True)
    assert bodies[0]["type"] == "file"


async def test_a_file_that_was_not_sent_is_named(cron_env, tmp_path) -> None:
    refused = httpx.Response(403, json=_FULL)
    result, _ = await _job(cron_env, tmp_path, "report", ["a.pdf", "b.pdf"], [_ok(), _ok(), refused])
    assert result["success"] and result["media_delivered"]
    assert len(result["warnings"]) == 1 and result["warnings"][0].startswith("b.pdf was not sent: ")
    # None arrived: hermes-agent must not hear that files were delivered.
    result = await _standalone_missing(cron_env, "report", _ok())
    assert result["success"] and "media_delivered" not in result
    assert "gone.pdf was not sent" in result["warnings"][0]


async def _standalone_missing(monkeypatch, text, *answers):
    with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
        router.post("/api/v1/send").mock(side_effect=answers)
        return await _standalone_send(_PConfig(), TARGET, text, media_files=[("/nowhere/gone.pdf", False)])


async def test_when_nothing_was_sent_the_job_failed(cron_env, tmp_path) -> None:
    result = await _standalone_missing(cron_env, "")
    assert not result["success"] and "gone.pdf was not sent" in result["error"]
    assert "retryable" not in result and "delivery" not in result


@pytest.mark.parametrize(
    "answer, mark",
    [
        (httpx.ConnectError("no route"), {"retryable": True}),  # the request never left
        (httpx.Response(403, json=_FULL), {"retryable": True}),
        (httpx.ReadTimeout("late"), {"delivery": "uncertain"}),
        (httpx.Response(403, json={"error": "bot_unpaired"}), {}),
        (httpx.Response(207, json={"partial": True, "chunks": 3, "chunks_sent": 1}), {"delivery": "partial"}),
    ],
)
async def test_the_host_hears_whether_it_may_send_again(cron_env, tmp_path, monkeypatch, answer, mark) -> None:
    from chatlytics_hermes import client

    monkeypatch.setattr(client.asyncio, "sleep", _no_wait)
    for text, names in (("report", []), ("", ["a.pdf"])):
        result, _ = await _job(cron_env, tmp_path, text, names, lambda request: _give(answer))
        assert not result["success"] and result["error"]
        if names and mark == {"delivery": "partial"}:
            continue  # only a text has parts
        assert {k: result[k] for k in ("retryable", "delivery") if k in result} == mark


async def _no_wait(*_args) -> None:
    return None


def _give(answer):
    if isinstance(answer, Exception):
        raise answer
    return httpx.Response(answer.status_code, content=answer.content, headers={"content-type": "application/json"})


async def test_a_job_keeps_to_the_folders_files_may_come_from(cron_env, tmp_path) -> None:
    cron_env.setenv("CHATLYTICS_UPLOAD_ALLOWED_ROOTS", str(tmp_path / "other"))
    result, bodies = await _job(cron_env, tmp_path, "report", ["a.pdf"], [_ok()])
    assert len(bodies) == 1 and "a.pdf was not sent: Permission denied" in result["warnings"][0]


async def test_unknown_call_shape_is_an_error_not_a_send(cron_env) -> None:
    with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
        route = router.post("/api/v1/send")
        assert "error" in await _standalone_send(_PConfig(), TARGET)
    assert not route.called


async def test_the_host_gets_the_message_id(cron_env) -> None:
    result, _, _ = await _sent(_PConfig(), TARGET, "hi", **HOST_KWARGS)
    assert result["message_id"] == "m-1"


async def test_an_operator_key_names_its_session_and_a_bot_token_does_not(cron_env) -> None:
    pconfig = _PConfig(api_key=API_KEY, session="s1", account_id="a1")
    _, body, _ = await _sent(pconfig, TARGET, "hi", **HOST_KWARGS)
    assert body == {"chatId": TARGET, "text": "hi", "accountId": "a1"}
    cron_env.delenv("CHATLYTICS_BOT_TOKEN")
    _, body, _ = await _sent(pconfig, TARGET, "hi", **HOST_KWARGS)
    assert body == {"chatId": TARGET, "text": "hi", "session": "s1", "accountId": "a1"}


@pytest.mark.parametrize("where", ["thread_id", "running turn"])
async def test_a_summoned_turns_target_is_refused_and_nothing_is_sent(cron_env, where) -> None:
    """chatlytics#956: only the running gateway knows the summon's route and number."""
    kwargs = dict(HOST_KWARGS)
    if where == "thread_id":
        cron_env.setattr(read_scope, "is_scope_key", lambda value: value == "a-summon")
        kwargs["thread_id"] = "a-summon"
    else:
        cron_env.setattr(read_scope, "current_turn_key", lambda: "a-summon")
    with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
        route = router.post("/api/v1/send")
        result = await _standalone_send(_PConfig(), TARGET, "hi", **kwargs)
    assert "summoned turn" in result["error"] and "success" not in result
    assert not route.called


@pytest.mark.parametrize(
    "ref", ["15550001111@c.us", "15550001111@lid", "120363100000000000@g.us", "1@newsletter", "1@s.whatsapp.net"]
)
def test_whatsapp_ids_are_complete_targets(ref) -> None:
    assert _parse_send_target(f" {ref} ") == (ref, None)


@pytest.mark.parametrize("ref", ["Family", "a@example.com", "two words@g.us", "1@c.us,2@c.us", "@g.us", ""])
def test_other_targets_are_left_to_the_host(ref) -> None:
    assert _parse_send_target(ref) is None


def _host_module(*names):
    """The first of ``names`` this hermes-agent has: 1.0 moved the send code to ``gateway.outbound``."""
    for name in names:
        try:
            return importlib.import_module(name)
        except ImportError:
            continue
    pytest.skip("this hermes-agent has none of " + ", ".join(names))


async def test_through_the_real_host(cron_env) -> None:
    """The installed hermes-agent registers the plugin and makes the call itself."""
    registry = pytest.importorskip("gateway.platform_registry")
    send_tool = _host_module("gateway.outbound.send", "tools.send_message_tool")
    from types import SimpleNamespace

    from chatlytics_hermes import register

    captured = {}
    register(SimpleNamespace(register_platform=lambda **kw: captured.update(kw)))
    # Raises on a field this host does not know.
    entry = registry.PlatformEntry(source="plugin", **captured)
    previous = registry.platform_registry.get("chatlytics")
    registry.platform_registry.register(entry)
    try:
        with respx.mock(base_url=BASE_URL, assert_all_called=True) as router:
            route = router.post("/api/v1/send").mock(
                return_value=httpx.Response(200, json={"success": True, "messageId": "m-1"})
            )
            result = await send_tool._send_via_adapter(
                SimpleNamespace(value="chatlytics"), _PConfig(), TARGET, "from the host"
            )
        assert result.get("success") is True, result
        assert _json.loads(route.calls.last.request.content) == {"chatId": TARGET, "text": "from the host"}
        if "target_ref_syntax_fn" in captured:
            targets = _host_module("gateway.outbound.targets", "tools.send_message_targets")
            assert targets.resolve_send_target("chatlytics", TARGET) == (TARGET, None, None)
    finally:
        registry.platform_registry.unregister("chatlytics")
        if previous is not None:
            registry.platform_registry.register(previous)
