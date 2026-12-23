"""The reply of a turn that runs out of steps, through a real AIAgent (memory_strip.guard_step_limit).

The host asks the model for a summary then, past every middleware and with the whole system prompt, and that
summary is the chat reply. Skips on a host without ``llm_request`` middleware, where such turns are refused.
"""

from __future__ import annotations

import http.server
import json
import threading
from typing import Any, Dict, Iterator, List

import pytest

from chatlytics_hermes import memory_strip, read_scope
from chatlytics_hermes.memory_strip import STEP_LIMIT_REPLY
from chatlytics_hermes.trigger_context import CHAT_LIMIT_MARKER
from tests.test_memory_strip_real_agent import LINE, host  # noqa: F401 -- ``host`` is a fixture

MEMORY, PROFILE, SUMMARY = "SEC-M1", "SEC-U1", "summary of the turn"
CHAT_KEY = "chat-0123456789abcdef"


class Model:
    """An OpenAI-compatible server whose first answer spends the only step. Later answers are the summary."""

    def __init__(self) -> None:
        self.first: Dict[str, Any] = {}
        self.requests: List[str] = []
        model = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_args: Any) -> None:
                pass

            def do_GET(self) -> None:
                self.send_error(404)

            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers["content-length"])))
                if not self.path.endswith("chat/completions") or "messages" not in body:
                    self.send_error(404)  # The host probes other endpoints.
                    return
                model.requests.append(json.dumps(body["messages"], ensure_ascii=False))
                answer = model.first if len(model.requests) == 1 else {"content": SUMMARY, "finish": "stop"}
                self.reply(answer, bool(body.get("stream")))

            def reply(self, answer: Dict[str, Any], stream: bool) -> None:
                message = {"role": "assistant", "content": answer["content"]}
                if "tool_calls" in answer:
                    message["tool_calls"] = answer["tool_calls"]
                base = {"id": "r", "model": "m"}
                if stream:
                    chunks = [{"index": 0, "delta": message, "finish_reason": None},
                              {"index": 0, "delta": {}, "finish_reason": answer["finish"]}]
                    text = "".join(
                        f"data: {json.dumps({**base, 'object': 'chat.completion.chunk', 'choices': [c]})}\n\n" for c in chunks
                    ) + "data: [DONE]\n\n"
                    kind = "text/event-stream"
                else:
                    choice = {"index": 0, "message": message, "finish_reason": answer["finish"]}
                    text = json.dumps({**base, "object": "chat.completion", "choices": [choice],
                                       "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}})
                    kind = "application/json"
                self.send_response(200)
                self.send_header("content-type", kind)
                self.end_headers()
                self.wfile.write(text.encode())

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/v1"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


TOOL_CALL = {"content": None, "finish": "tool_calls", "tool_calls": [{
    "index": 0, "id": "c1", "type": "function",
    "function": {"name": "memory", "arguments": json.dumps({"action": "add", "target": "memory", "content": "x"})},
}]}
CUT_OFF = {"content": "half an ans", "finish": "length"}  # No tool ran: the step went to a continuation.


@pytest.fixture(autouse=True)
def _release_read_scope() -> Iterator[None]:
    """A real summoned turn binds its ids to a read scope, which would refuse a later test's send."""
    yield
    read_scope._bound.clear()


@pytest.fixture
def model() -> Iterator[Model]:
    server = Model()
    yield server
    server.server.shutdown()
    server.server.server_close()


def _chat_line(shared: bool, monkeypatch: pytest.MonkeyPatch) -> str:
    scope = read_scope.SummonScope(key=CHAT_KEY, kind="chat", owner_memory=shared)
    monkeypatch.setitem(read_scope._chat_scopes, CHAT_KEY, scope)
    line = read_scope.chat_limit_line(scope)
    assert line.startswith(CHAT_LIMIT_MARKER)
    return line


def _run(host: Any, model: Model, prompt: Any) -> Dict[str, Any]:  # noqa: F811
    import run_agent

    host.write([MEMORY], [PROFILE])
    agent = run_agent.AIAgent(
        model="m", base_url=model.url, api_key="x", provider="custom", api_mode="chat_completions",
        platform="whatsapp", quiet_mode=True, skip_context_files=True, enabled_toolsets=["memory"],
        session_id="20260101_000000_9", max_iterations=1, ephemeral_system_prompt=prompt,
    )
    return agent.run_conversation("question")


@pytest.mark.parametrize("first", [TOOL_CALL, CUT_OFF], ids=["after a tool call", "after a cut-off answer"])
@pytest.mark.parametrize("turn", ["summon", "third-party chat"])
def test_a_turn_without_memory_never_sends_or_returns_the_summary(
    host: Any, model: Model, monkeypatch: pytest.MonkeyPatch, turn: str, first: Dict[str, Any]  # noqa: F811
) -> None:
    model.first = first
    result = _run(host, model, LINE if turn == "summon" else _chat_line(False, monkeypatch))
    assert STEP_LIMIT_REPLY in result["final_response"]
    assert SUMMARY not in result["final_response"]
    assert len(model.requests) == 1
    assert MEMORY not in model.requests[0] and PROFILE not in model.requests[0]
    # What the next turn replays: a closed transcript with the text the chat got.
    assert result["messages"][-1]["role"] == "assistant"
    assert STEP_LIMIT_REPLY in result["messages"][-1]["content"]


@pytest.mark.parametrize("turn", ["no Chatlytics line", "the owner shares their memory"])
def test_a_turn_that_keeps_its_memory_still_gets_the_summary(
    host: Any, model: Model, monkeypatch: pytest.MonkeyPatch, turn: str  # noqa: F811
) -> None:
    assert memory_strip.guard_step_limit() is None
    model.first = TOOL_CALL
    result = _run(host, model, None if turn == "no Chatlytics line" else _chat_line(True, monkeypatch))
    assert SUMMARY in result["final_response"]
    assert len(model.requests) == 2 and MEMORY in model.requests[1]


def test_a_turn_that_cannot_be_judged_gets_the_fixed_reply(
    host: Any, model: Model, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    assert memory_strip.guard_step_limit() is None
    model.first = TOOL_CALL
    real = memory_strip._summon_evidence

    def broken(request: Any) -> Any:
        if "model" not in request:  # The guard's own question, not a provider request.
            raise RuntimeError("drift")
        return real(request)

    monkeypatch.setattr(memory_strip, "_summon_evidence", broken)
    assert STEP_LIMIT_REPLY in _run(host, model, LINE)["final_response"]
    assert len(model.requests) == 1


def test_a_host_without_the_method_refuses_these_turns(host: Any, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    import run_agent

    monkeypatch.setattr(memory_strip, "_step_limit_guarded", False)
    monkeypatch.delattr(run_agent.AIAgent, "_handle_max_iterations")
    assert "_handle_max_iterations" in (memory_strip._probe_host() or "")
    out = json.dumps(host.chain({"messages": [{"role": "system", "content": f"{MEMORY}\n\n{LINE}"}]}).payload)
    assert MEMORY not in out and "cannot answer right now" in out


def test_a_reloaded_plugin_replaces_the_wrapper_instead_of_stacking(
    host: Any, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    import run_agent

    assert memory_strip.guard_step_limit() is None
    first = run_agent.AIAgent._handle_max_iterations
    monkeypatch.setattr(run_agent.AIAgent, "_handle_max_iterations", first)  # Put back afterwards.
    monkeypatch.setattr(memory_strip, "_step_limit_guarded", False)
    assert memory_strip.guard_step_limit() is None
    second = run_agent.AIAgent._handle_max_iterations
    assert second is not first and second._chatlytics_original is first._chatlytics_original
