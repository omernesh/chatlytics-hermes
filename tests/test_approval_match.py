"""An approval answers the request the person was shown, or none.

These run against hermes-agent's own queue and resolver, whichever version is installed. Versions before 0.22.6 don't
pass an id. Those from 0.18 on hide a command's secrets in the prompt, but not in their queue.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, Iterator, List

import httpx
import pytest

from chatlytics_hermes.host_names import APPROVAL, host_attr
from tests.test_questions import (
    CHAT_ID, OWNER_DM, SESSION_KEY, FakeQuestionsClient, _adapter_with_client, _resolved_envelope,
)


@pytest.fixture
def queue() -> Iterator[List[Any]]:
    queues = host_attr(APPROVAL, "_gateway_queues")
    queues[SESSION_KEY] = []
    yield queues[SESSION_KEY]
    queues.pop(SESSION_KEY, None)


@pytest.fixture(params=["as this host does", "without an id", "without an id, secrets hidden"])
def ask(request: pytest.FixtureRequest, queue: List[Any]) -> Any:
    """What the host does when a command needs approval: queue it, then ask."""
    adapter, fake = _adapter_with_client()

    async def _ask(command: str) -> Any:
        item = _entry_class()({"command": command, "description": "dangerous", "pattern_keys": []})
        queue.append(item)
        extra: Dict[str, Any] = {}
        if request.param == "as this host does" and "request_id" in item.data:
            extra["request_id"] = item.data["request_id"]
        result = await adapter.send_exec_approval(
            chat_id=CHAT_ID, command=_hidden(command) if request.param.endswith("hidden") else command, session_key=SESSION_KEY, description="dangerous", **extra)
        return item, result.message_id

    _ask.adapter, _ask.fake = adapter, fake  # type: ignore[attr-defined]
    return _ask


def _entry_class() -> Any:
    try:
        return host_attr(("approval.gateway_wait", "tools.approval_gateway_wait", "tools.approval"), "_ApprovalEntry")
    except ImportError:
        pytest.fail("this hermes-agent keeps its approvals elsewhere: look at _shown_approval")


def _hidden(command: str) -> str:
    from agent.redact import redact_sensitive_text

    return redact_sensitive_text(command, force=True)


def _with_secret(letter: str) -> str:
    return f"curl -H 'Authorization: Bearer {'x' * 12}{letter * 20}{'x' * 12}' https://example.com"


def _notices(fake: FakeQuestionsClient) -> List[Dict[str, Any]]:
    return [c["json"] for c in fake.post_calls if c["path"] == "/api/v1/send"]


def _patch_send(ask: Any) -> None:
    real = ask.fake.post

    async def post(path: str, *, json: Any = None, timeout: Any = None, headers: Any = None) -> Any:
        return await real(path, json=json)

    ask.fake.post = post


async def _answer(ask: Any, question: str, resolution: str) -> None:
    _patch_send(ask)
    await ask.adapter._handle_control_envelope(_resolved_envelope(question, resolution))


@pytest.mark.parametrize("resolution", ["approved", "denied"])
@pytest.mark.parametrize("asked", [True, False])
async def test_a_late_answer_does_not_reach_another_request(
    ask: Any, queue: List[Any], resolution: str, asked: bool
) -> None:
    first, question = await ask("rm -r /tmp/a")
    queue.remove(first)  # timed out
    if asked:
        second, _ = await ask("rm -r /srv/b")
    else:
        second = _entry_class()({"command": "rm -r /srv/b", "description": "dangerous"})
        queue.append(second)
    await _answer(ask, question, resolution)
    assert second.result is None and not second.event.is_set() and queue == [second]
    notices = _notices(ask.fake)
    if resolution == "approved":
        assert [n["chatId"] for n in notices] == [OWNER_DM] and "Nothing was approved" in notices[0]["text"]
    else:
        assert notices == []


@pytest.mark.parametrize("resolution, result", [("approved", "once"), ("denied", "deny")])
async def test_the_newer_request_is_answered_and_the_older_one_waits(
    ask: Any, queue: List[Any], resolution: str, result: str
) -> None:
    first, _ = await ask("rm -r /tmp/a")
    second, question = await ask("rm -r /srv/b")
    await _answer(ask, question, resolution)
    assert (second.result, second.event.is_set(), first.result) == (result, True, None)
    assert queue == [first] and _notices(ask.fake) == []


async def test_the_same_command_twice(ask: Any, queue: List[Any]) -> None:
    first, one = await ask("make deploy")
    second, two = await ask("make deploy")
    await _answer(ask, one, "approved")
    assert (first.result, second.result) == ("once", None)
    queue[:] = []  # the second one timed out
    third, _ = await ask("make deploy")
    await ask.adapter._handle_control_envelope(_resolved_envelope(two, "approved"))
    assert second.result is None and third.result is None and len(_notices(ask.fake)) == 1


async def test_a_command_with_a_secret_can_be_approved(ask: Any, queue: List[Any]) -> None:
    command = _with_secret("a")
    assert _hidden(command) != command
    item, question = await ask(command)
    await _answer(ask, question, "approved")
    assert item.result == "once" and queue == [] and _notices(ask.fake) == []


async def test_two_commands_that_look_the_same_are_not_mixed_up(queue: List[Any]) -> None:
    """Both are queued before the first prompt goes out, and they differ only in the hidden secret."""
    adapter, fake = _adapter_with_client()
    items = [_entry_class()({"command": _with_secret(x), "description": "dangerous"}) for x in "ab"]
    for item in items:
        item.data.pop("request_id", None)
    queue.extend(items)
    result = await adapter.send_exec_approval(
        chat_id=CHAT_ID, command=_hidden(_with_secret("a")), session_key=SESSION_KEY, description="dangerous")
    await _answer(SimpleNamespace(adapter=adapter, fake=fake), result.message_id, "approved")
    assert [i.result for i in items] == [None, None] and len(_notices(fake)) == 1


@pytest.mark.parametrize(
    "resolution, text", [("approved", "Nothing was approved"), ("answered", "didn't reach me"), ("denied", None)])
async def test_an_answer_to_a_question_from_before_a_restart(resolution: str, text: Any) -> None:
    adapter, fake = _adapter_with_client()
    for _ in range(2):  # delivered twice, told once
        await _answer(SimpleNamespace(adapter=adapter, fake=fake), "deadbeefdeadbeef", resolution)
    notices = _notices(fake)
    assert len(notices) == (1 if text else 0)
    if text:
        assert notices[0]["chatId"] == OWNER_DM and text in notices[0]["text"]


async def test_an_approval_that_comes_twice_is_not_called_too_late(ask: Any, queue: List[Any]) -> None:
    item, question = await ask("make deploy")
    await _answer(ask, question, "approved")
    await _answer(ask, question, "approved")
    assert item.result == "once" and _notices(ask.fake) == []


async def test_a_request_the_host_never_queued_is_refused(queue: List[Any]) -> None:
    """A host that sends no id, and keeps its requests where the plugin doesn't know them."""
    adapter, fake = _adapter_with_client()
    other = _entry_class()({"command": "rm -r /srv/b", "description": "dangerous"})
    queue.append(other)
    result = await adapter.send_exec_approval(chat_id=CHAT_ID, command="echo", session_key=SESSION_KEY)
    ask = SimpleNamespace(adapter=adapter, fake=fake)
    await _answer(ask, result.message_id, "approved")
    assert other.result is None and len(_notices(fake)) == 1


@pytest.mark.parametrize("answer, logged", [(None, "RuntimeError"), (403, "HTTP 403")])
async def test_a_notice_that_fails_does_no_harm(
    ask: Any, queue: List[Any], answer: Any, logged: str, caplog: pytest.LogCaptureFixture
) -> None:
    first, question = await ask("rm -r /tmp/a")
    queue.remove(first)

    async def broken(*_a: Any, **_k: Any) -> Any:
        if answer is None:
            raise RuntimeError("no server")
        return httpx.Response(answer, json={"error": "refused"}, request=httpx.Request("POST", "http://x.example"))

    ask.fake.post = broken
    await ask.adapter._handle_control_envelope(_resolved_envelope(question, "approved"))
    assert question not in ask.adapter._pending_questions
    assert f"could not send a notice ({logged})" in caplog.text
