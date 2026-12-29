"""A summon's ``get_media_url`` puts the file on this machine.

The owner answers a file in a chat with "!bot tldr this". The archive names the file's address, and a shell
command with that address is refused, so the agent could not open a file it had found. Placeholders only: this
repo is public. The result shapes are those of the archive's MCP server.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

import httpx
import pytest

from chatlytics_hermes import archive_files, pictures, read_scope
from tests.test_picture_as_file import JPEG
from tests.test_read_scope import GROUP, LM, SID, _mcp, _open, _post, _pre, _reason, _row
from tests.test_read_scope_real_agent import Provider, _call, _scope, _text, _tool_rows, _tools, host  # noqa: F401

URL_TOOL = "mcp__lextrove_limited__get_media_url"
ADDRESS = "https://media.lextrove.example/whatsapp-media/a/b.pdf?X-Amz-Date=1&X-Amz-Signature=5e%2Fc"
PDF = b"%PDF-1.7 the text of the document"


class Storage:
    """The archive's storage. ``answers``: a response, an exception, or something to call, by address."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.asked: List[str] = []
        self.headers: List[httpx.Headers] = []
        self.answers: Dict[str, List[Any]] = {ADDRESS: [httpx.Response(200, content=PDF)]}
        client = httpx.Client(transport=httpx.MockTransport(self._answer))
        monkeypatch.setattr(archive_files.httpx, "stream", client.stream)

    def _answer(self, request: httpx.Request) -> httpx.Response:
        self.asked.append(str(request.url))
        self.headers.append(request.headers)
        queue = self.answers[str(request.url)]
        answer = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(answer, Exception):
            raise answer
        return answer


@pytest.fixture
def storage(monkeypatch: pytest.MonkeyPatch) -> Storage:
    monkeypatch.setattr(pictures, "_RETRY_AFTER_S", 0.0)
    return Storage(monkeypatch)


def _media(url: Any = ADDRESS, **over: Any) -> Dict[str, Any]:
    return {
        "id": "f1", "message_id": "m1", "mime_type": "application/pdf", "file_size": len(PDF),
        "original_filename": "report.pdf", "download_status": "uploaded", "media_url": url, **over,
    }


def _files(result: Any, tool: str = URL_TOOL, session: str = SID) -> Optional[str]:
    return archive_files.transform_tool_result(
        tool_name=tool, result=result, args={}, session_id=session, task_id=session, turn_id="t")


def _data(result: Optional[str]) -> Any:
    assert result is not None
    return json.loads(json.loads(result)["result"])["data"]


def test_the_file_is_saved_and_the_result_says_where(storage: Storage) -> None:
    _open("from_me_group")
    result = _files(_mcp(_media(), durable=False))
    row = _data(result)
    path = Path(row["local_path"])
    assert path.read_bytes() == PDF and path.suffix == ".pdf"
    assert {k: v for k, v in row.items() if k != "local_path"} == _media()  # nothing the archive said is lost
    payload = json.loads(json.loads(result or "")["result"])
    assert payload["durable"] is False and "local_path" in payload["note_on_files"]
    assert storage.asked == [ADDRESS] and "authorization" not in storage.headers[0]


def test_the_agent_may_open_the_saved_file_and_still_not_the_address(storage: Storage) -> None:
    _open("from_me_group")
    path = _data(_files(_mcp(_media(original_filename="state.db lextrove $(id).pdf"))))["local_path"]
    assert _pre("terminal", {"command": f"pdftotext '{path}' -"}) is None
    assert _pre("read_file", {"path": path}) is None
    verdict = _pre("terminal", {"command": f"curl -o x.pdf '{ADDRESS}'"})
    assert _reason(verdict) == "names_the_archive_or_host_store"


def test_a_refused_download_says_how_to_open_a_file_of_this_chat() -> None:
    _open("from_me_group")
    message = (_pre("terminal", {"command": f"curl '{ADDRESS}'"}) or {})["message"]
    assert URL_TOOL in message and "local_path" in message
    assert "Do not try another tool" not in message and "say that you cannot read" not in message


def test_a_bot_that_cannot_read_the_archive_is_not_sent_there(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(read_scope, "limited_key_problem", lambda: "limited_key_missing")
    _open("from_me_group")
    assert "local_path" not in (_pre("terminal", {"command": f"curl '{ADDRESS}'"}) or {})["message"]


def test_several_files_and_one_that_is_not_there(storage: Storage) -> None:
    other = ADDRESS.replace("b.pdf", "c.jpg")
    storage.answers[other] = [httpx.Response(200, content=JPEG)]
    _open("from_me_group")
    rows = _data(_files(_mcp([
        _media(), {"message_id": "m2", "error": "not_found"}, _media(other, mime_type="image/jpeg", original_filename=None),
    ])))
    assert Path(rows[0]["local_path"]).read_bytes() == PDF
    assert rows[1] == {"message_id": "m2", "error": "not_found"}
    assert Path(rows[2]["local_path"]).read_bytes() == JPEG and rows[2]["local_path"].endswith(".jpg")


@pytest.mark.parametrize("over, ending", [
    ({"original_filename": "a.docx", "mime_type": "application/x-never-heard-of"}, ".docx"),
    ({"original_filename": None}, ".pdf"),
    ({"original_filename": "no ending; rm -rf"}, ".pdf"),
    ({"original_filename": None, "mime_type": "audio/ogg; codecs=opus"}, None),
    ({"original_filename": None, "mime_type": "video/mp4"}, ".mp4"),
    ({"original_filename": "x.jpg", "mime_type": "image/jpeg"}, ".jpg"),  # not a picture: kept as a document
])
def test_every_kind_of_file_is_saved(storage: Storage, over: Dict[str, Any], ending: Optional[str]) -> None:
    _open("from_me_group")
    path = Path(_data(_files(_mcp(_media(**over))))["local_path"])
    assert path.read_bytes() == PDF
    assert path.suffix and (ending is None or path.suffix == ending)


@pytest.mark.parametrize("result", [
    json.dumps({"data": _media()}),
    json.dumps({"result": {"data": _media()}, "structuredContent": {"x": 1}}),
    {"data": _media()},
])
def test_the_other_shapes_a_host_can_give(storage: Storage, result: Any) -> None:
    _open("from_me_group")
    out = json.loads(_files(result) or "")
    assert Path((out.get("result") or out)["data"]["local_path"]).read_bytes() == PDF
    assert out.get("structuredContent") == ({"x": 1} if "result" in out else None)


# --- when it can't be had -----------------------------------------------------------------------


@pytest.mark.parametrize("answers, over, why", [
    ([httpx.Response(403)], {}, "HTTP 403"),
    ([httpx.Response(503), httpx.Response(503)], {}, "HTTP 503"),
    ([httpx.ConnectError(ADDRESS)], {}, "could not deliver"),
    ([httpx.Response(200, content=b"x" * 65)], {"file_size": None}, "too large"),
    ([httpx.Response(200, content=PDF)], {"file_size": 65}, "too large"),
])
def test_a_file_that_cannot_be_loaded_is_said_and_the_result_stays(
    storage: Storage, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, answers: List[Any],
    over: Dict[str, Any], why: str,
) -> None:
    monkeypatch.setattr(pictures, "MAX_BYTES", 64)
    storage.answers[ADDRESS] = answers
    _open("from_me_group")
    with caplog.at_level(logging.DEBUG, logger="chatlytics_hermes"):
        result = _files(_mcp(_media(**over)))
    row = _data(result)
    assert why in row["local_path_error"] and "local_path" not in row and row["media_url"] == ADDRESS
    assert "note_on_files" not in (result or "")
    assert "lextrove.example" not in caplog.text and "report.pdf" not in caplog.text


def test_a_failure_that_passes_is_tried_again(storage: Storage) -> None:
    storage.answers[ADDRESS] = [httpx.ReadTimeout("slow"), httpx.Response(200, content=PDF)]
    _open("from_me_group")
    assert Path(_data(_files(_mcp(_media())))["local_path"]).read_bytes() == PDF


def test_all_files_together_have_one_time_limit(storage: Storage, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(archive_files, "BUDGET_S", 0.0)
    _open("from_me_group")
    rows = _data(_files(_mcp([_media(), _media()])))
    assert all("too long" in row["local_path_error"] for row in rows) and storage.asked == []


def test_a_full_disk_does_not_cost_the_result(storage: Storage, monkeypatch: pytest.MonkeyPatch) -> None:
    def full(*_a: Any, **_k: Any) -> Any:
        raise OSError("no space")

    monkeypatch.setattr(pictures, "store", full)
    _open("from_me_group")
    assert "could not be stored" in _data(_files(_mcp(_media())))["local_path_error"]


def test_a_sandboxed_agent_gets_the_path_it_can_see(storage: Storage, monkeypatch: pytest.MonkeyPatch) -> None:
    _open("from_me_group")
    monkeypatch.setattr(archive_files, "host_attr", lambda *_a: lambda _path: "/root/.hermes/cache/documents/x.pdf")
    assert _data(_files(_mcp(_media())))["local_path"] == "/root/.hermes/cache/documents/x.pdf"
    monkeypatch.setattr(archive_files, "host_attr", lambda *_a: lambda _path: None)
    assert "sandbox" in _data(_files(_mcp(_media())))["local_path_error"]


# --- nothing else changes -----------------------------------------------------------------------


@pytest.mark.parametrize("tool", [LM, "mcp__lextrove_limited__get_message", "mcp__lextrove__get_media_url", "terminal"])
def test_no_other_tool_loads_anything(storage: Storage, tool: str) -> None:
    _open("from_me_group")
    assert _files(_mcp(_media()), tool=tool) is None and storage.asked == []


@pytest.mark.parametrize("result", [
    "not json", None, _mcp(_media(None)), _mcp(_media("file:///etc/passwd")), _mcp(_media("http://[bad")),
    json.dumps({"error": "nope"}), _mcp({**_media(), "chat_id": "999@g.us"}),
])
def test_a_result_without_a_file_of_this_chat_is_left_alone(storage: Storage, result: Any) -> None:
    _open("from_me_group")
    assert _files(result) is None and storage.asked == []


def test_an_ordinary_turn_loads_nothing(storage: Storage) -> None:
    _open("from_me_group")
    assert _files(_mcp(_media()), session="another") is None and storage.asked == []


def test_a_limited_chat_turn_loads_nothing(storage: Storage) -> None:
    scope = read_scope.SummonScope(key="chat-" + "0" * 16, session="s", chat_id=GROUP, kind=read_scope.KIND_CHAT)
    read_scope._bound[SID] = scope
    assert _files(_mcp(_media())) is None and storage.asked == []


def test_a_file_of_another_chat_stays_out_of_reach() -> None:
    _open("from_me_group")
    _post(LM, _mcp({"items": [_row(GROUP)]}))
    assert _pre(URL_TOOL, {"message_id": "m1"}) is None
    assert _reason(_pre(URL_TOOL, {"message_id": "m9"})) == "id_not_from_this_chat"


# --- through the installed hermes-agent ---------------------------------------------------------


@pytest.fixture
def web() -> Iterator[str]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            pass

        def do_GET(self) -> None:  # noqa: N802
            if self.path.startswith("/slow"):
                time.sleep(2)
            self.send_response(200)
            self.send_header("Content-Length", str(len(PDF)))
            self.end_headers()
            self.wfile.write(PDF)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


@pytest.mark.parametrize("wrapped", [False, True])
def test_the_real_agent_gets_the_file(host: Any, web: str, wrapped: bool) -> None:  # noqa: F811
    host.manager._hooks["transform_tool_result"].append(archive_files.transform_tool_result)
    host.tool(LM, lambda _a: {"data": {"items": [_row(GROUP)]}})
    host.tool(URL_TOOL, lambda _a: {"data": _media(f"{web}/lextrove/b.pdf?a=1&b=2")})
    scope, line = _scope("from_me_group")

    def step(name: str, args: Dict[str, Any], call_id: str) -> Dict[str, Any]:
        if wrapped:
            return _tools(_call("tool_call", {"calls": [{"name": name, "arguments": args}]}, call_id))
        return _tools(_call(name, args, call_id))

    provider: Provider = host.provider(
        step(LM, {"chat_id": GROUP, "session": scope.session}, "c1"), step(URL_TOOL, {"message_id": "m1"}, "c2"), _text("ok"))
    agent = host.agent(provider, prompt=line, session_id="20260101_000000_file", visible=not wrapped)
    row = _tool_rows(agent.run_conversation("tldr this", conversation_history=[]))[-1]
    path = row.split("local_path", 1)[1].split(": ", 1)[1].split(".pdf", 1)[0].strip('\\" ') + ".pdf"
    assert Path(path.replace("\\\\", "\\").replace("\\\\", "\\")).read_bytes() == PDF


def test_a_download_the_host_gives_up_on_leaves_the_check_running(
    host: Any, web: str, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    if not hasattr(host.plugins, "_resolve_hook_callback_timeout"):
        pytest.skip("this host has no time limit for hooks")
    monkeypatch.setattr(host.plugins, "_resolve_hook_callback_timeout", lambda: 0.5)
    host.manager._hooks["transform_tool_result"].append(archive_files.transform_tool_result)
    _open("from_me_group")

    def run(tool: str, result: str, call: str) -> List[Any]:
        return host.manager.invoke_hook(
            "transform_tool_result", tool_name=tool, args={}, result=result, session_id=SID, task_id=SID, tool_call_id=call)

    assert run(URL_TOOL, _mcp(_media(f"{web}/slow")), "c1") == []
    answers = run(LM, _mcp({"items": [_row("999@g.us")]}), "c2")
    assert len(answers) == 1 and "result_row_other_chat" in answers[0]
