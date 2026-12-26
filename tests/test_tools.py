"""HERMES-05 acceptance tests for the Chatlytics tool handlers.

Covers ROADMAP Phase 5 acceptance criteria:

- AC-3: ``chatlytics_send`` POSTs to ``/api/v1/send`` and returns
        ``{"success": True, "messageId": ...}``
- AC-4: ``chatlytics_react`` POSTs to ``/api/v1/actions`` with
        ``{"action": "react", "messageId", "emoji"}``
- AC-5: ``chatlytics_search`` POSTs to ``/api/v1/actions`` with
        ``{"action": "search", "params": {"query": ...}}`` and returns
        a ``results`` list
- AC-6: gateway 400 yields ``{"success": False, "error": ...}``
- AC-7: ``len(TOOLS) >= 13`` (duplicated from test_tool_schemas so
        the count guard fires in either file)
"""

from __future__ import annotations

import json as _json
from typing import Any, Dict

import httpx
import pytest
import respx

from chatlytics_hermes.client import ChatlyticsClient
from chatlytics_hermes.tools import (
    TOOLS,
    chatlytics_access,
    chatlytics_delete,
    chatlytics_dispatch,
    chatlytics_edit,
    chatlytics_forward_message,
    chatlytics_gates,
    chatlytics_pin,
    chatlytics_poll,
    chatlytics_react,
    chatlytics_resolve_entity,
    chatlytics_search,
    chatlytics_send,
    chatlytics_unpin,
    chatlytics_unsend,
)


BASE_URL = "https://gateway.test.chatlytics.ai"
API_KEY = "test-api-key-abc123"
CHAT_ID = "120363100000000000@g.us"
EXPECTED_AUTH = f"Bearer {API_KEY}"


@pytest.fixture
async def client() -> ChatlyticsClient:
    """Real ChatlyticsClient bound to a respx-mocked base URL."""
    c = ChatlyticsClient(base_url=BASE_URL, api_key=API_KEY)
    try:
        yield c
    finally:
        await c.aclose()


@pytest.fixture
def mock_router():
    with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
        yield router


# --- AC-3: chatlytics_send calls /api/v1/send -------------------------


async def test_chatlytics_send_calls_send_endpoint(
    client: ChatlyticsClient, mock_router: respx.MockRouter
) -> None:
    route = mock_router.post("/api/v1/send").mock(
        return_value=httpx.Response(
            200, json={"success": True, "messageId": "m-001"}
        )
    )
    result = await chatlytics_send(client, chatId=CHAT_ID, text="hello")
    assert result["success"] is True
    assert result["messageId"] == "m-001"

    body = _json.loads(route.calls.last.request.content)
    assert body == {"chatId": CHAT_ID, "text": "hello"}
    assert (
        route.calls.last.request.headers.get("authorization") == EXPECTED_AUTH
    )


async def test_chatlytics_send_passes_optional_fields(
    client: ChatlyticsClient, mock_router: respx.MockRouter
) -> None:
    """Optional replyTo/accountId land in the body iff provided."""
    route = mock_router.post("/api/v1/send").mock(
        return_value=httpx.Response(
            200, json={"success": True, "messageId": "m-002"}
        )
    )
    await chatlytics_send(
        client,
        chatId=CHAT_ID,
        text="threaded reply",
        replyTo="msg-orig",
        accountId="acct-7",
    )
    body = _json.loads(route.calls.last.request.content)
    assert body["replyTo"] == "msg-orig"
    assert body["accountId"] == "acct-7"


# --- AC-4: chatlytics_react calls /api/v1/actions with action=react ---


async def test_chatlytics_react_calls_react_action(
    client: ChatlyticsClient, mock_router: respx.MockRouter
) -> None:
    route = mock_router.post("/api/v1/actions").mock(
        return_value=httpx.Response(200, json={"success": True})
    )
    result = await chatlytics_react(client, messageId="m-001", emoji="\U0001f44d")
    assert result["success"] is True

    body = _json.loads(route.calls.last.request.content)
    assert body["action"] == "react"
    assert body["params"]["messageId"] == "m-001"
    assert body["params"]["emoji"] == "\U0001f44d"


# --- AC-5: chatlytics_search returns results list ---------------------


async def test_chatlytics_search_returns_results_list(
    client: ChatlyticsClient, mock_router: respx.MockRouter
) -> None:
    route = mock_router.post("/api/v1/actions").mock(
        return_value=httpx.Response(
            200,
            json={
                "success": True,
                "results": [
                    {"jid": "9725001@c.us", "name": "Alice"},
                    {"jid": "9725002@c.us", "name": "Alicia"},
                ],
            },
        )
    )
    result = await chatlytics_search(client, query="ali")
    assert result["success"] is True
    assert isinstance(result["results"], list)
    assert result["results"][0]["name"] == "Alice"

    body = _json.loads(route.calls.last.request.content)
    assert body == {"action": "search", "params": {"query": "ali"}}


# --- AC-6: tool returns {success: False, error} on 4xx ----------------


async def test_tool_returns_success_false_on_400(
    client: ChatlyticsClient, mock_router: respx.MockRouter
) -> None:
    mock_router.post("/api/v1/send").mock(
        return_value=httpx.Response(400, json={"error": "invalid chatId"})
    )
    # v3.0 schema tightening (HERMES-14): in production, "not-a-jid"
    # would be rejected at the Hermes framework's schema-validation
    # layer BEFORE reaching this handler. This test calls the handler
    # directly to exercise its 4xx error-shape contract, simulating a
    # gateway-side rejection (which can still happen even with valid
    # JIDs -- e.g. unknown chat).
    result = await chatlytics_send(client, chatId="not-a-jid", text="hi")
    assert result["success"] is False
    assert result["error"] == "invalid chatId"
    assert result["status_code"] == 400
    # raw_response is preserved for caller-side debugging.
    assert result["raw_response"] == {"error": "invalid chatId"}


# --- AC-7: tool count guard (duplicated in test_tool_schemas) ---------


def test_tool_count_matches_claude_code_plugin_baseline() -> None:
    """``len(TOOLS) >= 13`` and exactly ``25`` (v5.9.1)."""
    n = len(TOOLS)
    assert n >= 13, f"Expected at least 13 tools; got {n}"
    assert n == 25, f"Tool count is locked at 25 (v5.9.1); got {n}"


# --- issue #35: chatlytics_resolve_entity renders a decisive verdict --


async def test_resolve_entity_calls_resolve_target_action(
    client: ChatlyticsClient, mock_router: respx.MockRouter
) -> None:
    route = mock_router.post("/api/v1/actions").mock(
        return_value=httpx.Response(
            200,
            json={
                "success": True,
                "query": "Example",
                "searchedTypes": ["contact"],
                "matches": [],
                "best": None,
                "ambiguous": False,
                "reason": "no_match",
            },
        )
    )
    result = await chatlytics_resolve_entity(client, query="Example")
    assert result["success"] is True

    body = _json.loads(route.calls.last.request.content)
    assert body == {"action": "resolveTarget", "params": {"query": "Example"}}


async def test_resolve_entity_passes_type_when_given(
    client: ChatlyticsClient, mock_router: respx.MockRouter
) -> None:
    route = mock_router.post("/api/v1/actions").mock(
        return_value=httpx.Response(
            200, json={"success": True, "matches": [], "best": None, "reason": "no_match"}
        )
    )
    await chatlytics_resolve_entity(client, query="Example", type="contact")
    body = _json.loads(route.calls.last.request.content)
    assert body["params"] == {"query": "Example", "type": "contact"}


async def test_resolve_entity_best_match_renders_decisively(
    client: ChatlyticsClient, mock_router: respx.MockRouter
) -> None:
    """``best`` non-null -> the message leads with "Best match" and does
    not tell the caller to ask the user."""
    mock_router.post("/api/v1/actions").mock(
        return_value=httpx.Response(
            200,
            json={
                "success": True,
                "matches": [
                    {
                        "jid": "9725001@c.us",
                        "name": "Alice",
                        "type": "contact",
                        "confidence": 0.95,
                        "phone": "+9725001",
                    }
                ],
                "best": {
                    "jid": "9725001@c.us",
                    "name": "Alice",
                    "type": "contact",
                    "confidence": 0.95,
                    "phone": "+9725001",
                },
                "ambiguous": False,
                "reason": "single_best",
            },
        )
    )
    result = await chatlytics_resolve_entity(client, query="Alice")
    assert result["success"] is True
    assert "Best match: Alice" in result["message"]
    assert "ask the user" not in result["message"]
    # v4.7.2 regression: with only 1 match, best IS that match -- it must
    # not also be listed as an "other candidate" (dedup was by identity,
    # which always failed once the payload round-tripped through JSON).
    assert result["message"].count("Best match") == 1
    assert "other candidate" not in result["message"]


async def test_resolve_entity_best_match_excludes_itself_from_others(
    client: ChatlyticsClient, mock_router: respx.MockRouter
) -> None:
    """v4.7.2 regression: 3 matches, best is one of them -> exactly 2
    "other candidates" listed, and the best is not among them."""
    best_candidate = {
        "jid": "9725001@c.us",
        "name": "Alice",
        "type": "contact",
        "confidence": 0.95,
        "phone": "+9725001",
    }
    mock_router.post("/api/v1/actions").mock(
        return_value=httpx.Response(
            200,
            json={
                "success": True,
                "matches": [
                    dict(best_candidate),  # separate dict, same jid -- the bug case
                    {"jid": "9725002@c.us", "name": "Alicia", "type": "contact", "confidence": 0.4},
                    {"jid": "9725003@c.us", "name": "Alison", "type": "contact", "confidence": 0.3},
                ],
                "best": dict(best_candidate),
                "ambiguous": False,
                "reason": "single_best",
            },
        )
    )
    result = await chatlytics_resolve_entity(client, query="Ali")
    assert result["message"].count("Best match") == 1
    assert "2 other candidate(s)" in result["message"]
    assert "Alicia" in result["message"] and "Alison" in result["message"]
    # The best (Alice) must not appear a second time as an "other".
    others_clause = result["message"].split("other candidate(s):", 1)[1]
    assert "Alice" not in others_clause


async def test_resolve_entity_ambiguous_asks_the_user(
    client: ChatlyticsClient, mock_router: respx.MockRouter
) -> None:
    """``best`` null with candidates -> message must say "ask the user"
    and must NEVER say "Best match" (issue #35's exact failure mode)."""
    mock_router.post("/api/v1/actions").mock(
        return_value=httpx.Response(
            200,
            json={
                "success": True,
                "matches": [
                    {"jid": "9725001@c.us", "name": "Alice", "type": "contact", "confidence": 0.6},
                    {"jid": "9725002@c.us", "name": "Alicia", "type": "contact", "confidence": 0.55},
                ],
                "best": None,
                "ambiguous": True,
                "reason": "ambiguous",
            },
        )
    )
    result = await chatlytics_resolve_entity(client, query="Ali")
    assert result["success"] is True
    assert "ask the user" in result["message"]
    assert "Best match" not in result["message"]
    assert "Alice" in result["message"] and "Alicia" in result["message"]


async def test_resolve_entity_no_match_suggests_directory(
    client: ChatlyticsClient, mock_router: respx.MockRouter
) -> None:
    mock_router.post("/api/v1/actions").mock(
        return_value=httpx.Response(
            200,
            json={
                "success": True,
                "matches": [],
                "best": None,
                "ambiguous": False,
                "reason": "no_match",
            },
        )
    )
    result = await chatlytics_resolve_entity(client, query="Nobody")
    assert result["success"] is True
    assert "chatlytics_directory" in result["message"]
    assert "Best match" not in result["message"]


async def test_resolve_entity_older_server_missing_new_fields_single_high_confidence(
    client: ChatlyticsClient, mock_router: respx.MockRouter
) -> None:
    """Older server: no best/ambiguous/reason fields at all. Exactly one
    match with confidence >= 0.85 is still safe to call "best"."""
    mock_router.post("/api/v1/actions").mock(
        return_value=httpx.Response(
            200,
            json={
                "success": True,
                "matches": [
                    {"jid": "9725001@c.us", "name": "Alice", "type": "contact", "confidence": 0.9}
                ],
            },
        )
    )
    result = await chatlytics_resolve_entity(client, query="Alice")
    assert "Best match: Alice" in result["message"]


async def test_resolve_entity_older_server_low_confidence_is_ambiguous(
    client: ChatlyticsClient, mock_router: respx.MockRouter
) -> None:
    """Older server, single match but confidence below the 0.85 bar ->
    still treated as ambiguous, never guessed."""
    mock_router.post("/api/v1/actions").mock(
        return_value=httpx.Response(
            200,
            json={
                "success": True,
                "matches": [
                    {"jid": "9725001@c.us", "name": "Alice", "type": "contact", "confidence": 0.5}
                ],
            },
        )
    )
    result = await chatlytics_resolve_entity(client, query="Alice")
    assert "ask the user" in result["message"]
    assert "Best match" not in result["message"]


async def test_resolve_entity_older_server_multiple_matches_is_ambiguous(
    client: ChatlyticsClient, mock_router: respx.MockRouter
) -> None:
    """Older server, multiple matches, no confidence contract -> ambiguous."""
    mock_router.post("/api/v1/actions").mock(
        return_value=httpx.Response(
            200,
            json={
                "success": True,
                "matches": [
                    {"jid": "9725001@c.us", "name": "Alice", "type": "contact"},
                    {"jid": "9725002@c.us", "name": "Alicia", "type": "contact"},
                ],
            },
        )
    )
    result = await chatlytics_resolve_entity(client, query="Ali")
    assert "ask the user" in result["message"]
    assert "Best match" not in result["message"]


# --- live-bug regression (found on a production host, 2026-09-07): the real server -----
# --- wraps the resolveTarget payload in a dispatch envelope --------------


def _wrapped_response(inner: Dict[str, Any]) -> httpx.Response:
    """Build the real server's dispatch-envelope response shape."""
    return httpx.Response(
        200,
        json={
            "success": True,
            "session_used": "1a2b3c4d_mybot",
            "result": {
                "content": [{"type": "text", "text": _json.dumps(inner)}],
                "details": {},
            },
        },
    )


async def test_resolve_entity_unwraps_dispatch_envelope_ambiguous(
    client: ChatlyticsClient, mock_router: respx.MockRouter
) -> None:
    """2 matches at confidence 0.8 inside the envelope -> ambiguous render."""
    mock_router.post("/api/v1/actions").mock(
        return_value=_wrapped_response(
            {
                "query": "Example",
                "searchedTypes": ["contact"],
                "matches": [
                    {"jid": "9725001@c.us", "name": "Example A", "type": "contact", "confidence": 0.8},
                    {"jid": "9725002@c.us", "name": "Example B", "type": "contact", "confidence": 0.8},
                ],
                "best": None,
                "ambiguous": True,
                "reason": "ambiguous",
            }
        )
    )
    result = await chatlytics_resolve_entity(client, query="Example")
    assert result["success"] is True
    assert "ask the user" in result["message"]
    assert "Best match" not in result["message"]
    assert len(result["matches"]) == 2


async def test_resolve_entity_unwraps_dispatch_envelope_best_match(
    client: ChatlyticsClient, mock_router: respx.MockRouter
) -> None:
    """``best`` set inside the envelope -> "Best match" render."""
    mock_router.post("/api/v1/actions").mock(
        return_value=_wrapped_response(
            {
                "query": "Example",
                "matches": [
                    {"jid": "9725001@c.us", "name": "Example A", "type": "contact", "confidence": 0.95}
                ],
                "best": {"jid": "9725001@c.us", "name": "Example A", "type": "contact", "confidence": 0.95},
                "ambiguous": False,
                "reason": "single_best",
            }
        )
    )
    result = await chatlytics_resolve_entity(client, query="Example")
    assert result["success"] is True
    assert "Best match: Example A" in result["message"]
    assert result["best"]["name"] == "Example A"


async def test_resolve_entity_envelope_with_non_json_text_does_not_crash(
    client: ChatlyticsClient, mock_router: respx.MockRouter
) -> None:
    """Envelope present but content[0].text is not valid JSON -> a clear
    diagnostic message, never a raised exception."""
    mock_router.post("/api/v1/actions").mock(
        return_value=httpx.Response(
            200,
            json={
                "success": True,
                "session_used": "1a2b3c4d_mybot",
                "result": {
                    "content": [{"type": "text", "text": "not json at all"}],
                    "details": {},
                },
            },
        )
    )
    result = await chatlytics_resolve_entity(client, query="Example")
    assert result["success"] is True
    assert "Could not read" in result["message"]
    assert "Best match" not in result["message"]


# --- hub /api/v1/actions is .strict(): only action/params/parameters/session ---

_HUB_ACTION_KEYS = {"action", "params", "parameters", "session"}


def _strict_hub(request):
    body = _json.loads(request.content)
    extra = sorted(set(body) - _HUB_ACTION_KEYS)
    if extra:
        return httpx.Response(
            400,
            json={
                "success": False,
                "code": "UNKNOWN_FIELD",
                "error": f"Unknown field: {', '.join(extra)}",
            },
        )
    return httpx.Response(200, json={"success": True})


@pytest.mark.parametrize(
    "call, action, expected",
    [
        (
            lambda c: chatlytics_react(c, messageId="m1", emoji="x", chatId=CHAT_ID),
            "react",
            {"messageId": "m1", "emoji": "x", "chatId": CHAT_ID},
        ),
        (
            lambda c: chatlytics_unsend(c, messageId="m1", chatId=CHAT_ID),
            "unsend",
            {"messageId": "m1", "chatId": CHAT_ID},
        ),
        (
            lambda c: chatlytics_pin(c, messageId="m1", chatId=CHAT_ID, duration=5),
            "pin",
            {"messageId": "m1", "chatId": CHAT_ID, "duration": 5},
        ),
        (
            lambda c: chatlytics_unpin(c, messageId="m1", chatId=CHAT_ID),
            "unpin",
            {"messageId": "m1", "chatId": CHAT_ID},
        ),
        (
            lambda c: chatlytics_delete(c, messageId="m1", chatId=CHAT_ID),
            "delete",
            {"messageId": "m1", "chatId": CHAT_ID, "forEveryone": False},
        ),
        (
            lambda c: chatlytics_dispatch(
                c, action="kick", target="t@g.us", parameters={"x": 1}
            ),
            "kick",
            {"chatId": "t@g.us", "x": 1},
        ),
    ],
)
async def test_actions_tools_post_hub_strict_shape(
    client: ChatlyticsClient, mock_router: respx.MockRouter, call, action, expected
) -> None:
    route = mock_router.post("/api/v1/actions").mock(side_effect=_strict_hub)
    result = await call(client)
    assert result["success"] is True, result
    body = _json.loads(route.calls.last.request.content)
    assert body["action"] == action
    assert body["params"] == expected


# chatlytics.ai#1102: an edit is NOT an /api/v1/actions call. The hub refuses `edit` on that
# route for a bubble sent from another session; /send's edit_message_id edits through the
# session that sent it.
FULL_MID = f"true_{CHAT_ID}_ABC123"


def _send_ok(**extra):
    return httpx.Response(200, json={"ok": True, "message_id": "m1", **extra})


FORWARD_TO = "15550001111@c.us"
FORWARDED = {"chatId": FORWARD_TO, "type": "forward", "messageId": FULL_MID}


async def test_a_forward_is_a_send_with_the_message_id(client: ChatlyticsClient, mock_router: respx.MockRouter) -> None:
    send = mock_router.post("/api/v1/send").mock(return_value=_send_ok(forwarded_as="copy"))
    result = await chatlytics_forward_message(client, chatId=FORWARD_TO, messageId=FULL_MID)
    assert result["success"] is True and result["forwarded_as"] == "copy"
    assert _json.loads(send.calls.last.request.content) == FORWARDED


@pytest.mark.parametrize("params", [
    {"target": FORWARD_TO, "parameters": {"messageId": FULL_MID, "session": "theirs", "text": "x"}},
    {"parameters": {"to": FORWARD_TO, "messageId": FULL_MID}},
])
async def test_a_dispatched_forward_is_the_same_send(client: ChatlyticsClient, mock_router: respx.MockRouter, params: dict) -> None:
    send = mock_router.post("/api/v1/send").mock(return_value=_send_ok())
    assert (await chatlytics_dispatch(client, action="forwardMessage", session="s", **params))["success"]
    assert _json.loads(send.calls.last.request.content) == FORWARDED


async def test_a_forward_without_a_full_id_or_a_chat_sends_nothing(
    client: ChatlyticsClient, mock_router: respx.MockRouter
) -> None:
    send = mock_router.post("/api/v1/send").mock(return_value=_send_ok())
    short = await chatlytics_forward_message(client, chatId=FORWARD_TO, messageId="ABC123")
    nowhere = await chatlytics_dispatch(client, action="forwardMessage", parameters={"messageId": FULL_MID})
    nothing = await chatlytics_dispatch(client, action="forwardMessage", target=FORWARD_TO)
    assert "full message id" in short["error"] and "chatId" in nowhere["error"] and "full message id" in nothing["error"]
    assert not send.called


async def test_a_refused_forward_says_why(client: ChatlyticsClient, mock_router: respx.MockRouter) -> None:
    mock_router.post("/api/v1/send").mock(return_value=httpx.Response(422, json={
        "success": False, "code": "forward_not_supported", "kind": "view_once", "error": "This message can't be forwarded."}))
    result = await chatlytics_forward_message(client, chatId=FORWARD_TO, messageId=FULL_MID)
    assert result["success"] is False and "can't be forwarded" in result["error"]
    assert result["raw_response"]["kind"] == "view_once"


async def test_edit_posts_send_with_edit_message_id(
    client: ChatlyticsClient, mock_router: respx.MockRouter
) -> None:
    send = mock_router.post("/api/v1/send").mock(return_value=_send_ok(edited=True))
    actions = mock_router.post("/api/v1/actions").mock(return_value=httpx.Response(200, json={"success": True}))
    result = await chatlytics_edit(client, messageId=FULL_MID, text="t", chatId=CHAT_ID)
    assert result["success"] is True and result["edited"] is True, result
    assert _json.loads(send.calls.last.request.content) == {
        "chatId": CHAT_ID, "text": "t", "edit_message_id": FULL_MID,
    }
    assert not actions.called


async def test_edit_takes_the_chat_from_the_full_message_id(
    client: ChatlyticsClient, mock_router: respx.MockRouter
) -> None:
    send = mock_router.post("/api/v1/send").mock(return_value=_send_ok(edited=True))
    assert (await chatlytics_edit(client, messageId=FULL_MID, text="t"))["success"] is True
    assert _json.loads(send.calls.last.request.content)["chatId"] == CHAT_ID


async def test_edit_with_a_short_id_sends_nothing(
    client: ChatlyticsClient, mock_router: respx.MockRouter
) -> None:
    send = mock_router.post("/api/v1/send").mock(return_value=_send_ok())
    for kw in ({}, {"chatId": CHAT_ID}):
        result = await chatlytics_edit(client, messageId="ABC123", text="t", **kw)
        assert result["success"] is False and "full message id" in result["error"]
    assert not send.called


async def test_edit_refuses_a_chat_that_disagrees_with_the_message_id(
    client: ChatlyticsClient, mock_router: respx.MockRouter
) -> None:
    send = mock_router.post("/api/v1/send").mock(return_value=_send_ok())
    result = await chatlytics_edit(client, messageId=FULL_MID, text="t", chatId="999@c.us")
    assert result["success"] is False and "Nothing was changed" in result["error"]
    assert not send.called


@pytest.mark.parametrize("marker", [{"edit_fallback": "not-owned"}, {"edit_fallback": "edit-failed"}, {"edit_ignored": True}])
async def test_edit_that_posted_a_new_message_is_not_reported_as_an_edit(
    client: ChatlyticsClient, mock_router: respx.MockRouter, marker
) -> None:
    mock_router.post("/api/v1/send").mock(return_value=_send_ok(message_id="m2", **marker))
    result = await chatlytics_edit(client, messageId=FULL_MID, text="t", chatId=CHAT_ID)
    assert result["success"] is False and result["edited"] is False
    assert "did not apply" in result["error"] and "new message was posted" in result["error"]
    assert result["message_id"] == "m2"


async def test_edit_409_route_expired_is_a_failure(
    client: ChatlyticsClient, mock_router: respx.MockRouter
) -> None:
    mock_router.post("/api/v1/send").mock(
        return_value=httpx.Response(409, json={"success": False, "error": "from_me_route_expired", "code": "from_me_route_expired"})
    )
    result = await chatlytics_edit(client, messageId=FULL_MID, text="t", chatId=CHAT_ID)
    assert result["success"] is False and "edited" not in {k for k, v in result.items() if v is True}


async def test_dispatch_edit_is_routed_to_send_and_ignores_a_model_session(
    client: ChatlyticsClient, mock_router: respx.MockRouter
) -> None:
    send = mock_router.post("/api/v1/send").mock(return_value=_send_ok(edited=True))
    actions = mock_router.post("/api/v1/actions").mock(return_value=httpx.Response(200, json={"success": True}))
    result = await chatlytics_dispatch(
        client, action="edit", target=CHAT_ID, parameters={"messageId": FULL_MID, "text": "t"}, session="model-chose-this"
    )
    assert result["success"] is True
    body = _json.loads(send.calls.last.request.content)
    assert body == {"chatId": CHAT_ID, "text": "t", "edit_message_id": FULL_MID}
    assert "session" not in body
    assert not actions.called


# omernesh/chatlytics-hermes#43: a bot token gets 403 bot_send_via_dispatch_denied for `poll` on
# /api/v1/actions. Polls go through POST /api/v1/send {type:"poll", poll:{name, options,
# multipleAnswers}} (chatlytics.ai src/mcp-server.ts send_poll handler).
async def test_poll_posts_send_with_poll_body(
    client: ChatlyticsClient, mock_router: respx.MockRouter
) -> None:
    send = mock_router.post("/api/v1/send").mock(return_value=_send_ok())
    actions = mock_router.post("/api/v1/actions").mock(return_value=httpx.Response(403, json={"error": "bot_send_via_dispatch_denied"}))
    result = await chatlytics_poll(client, chatId=CHAT_ID, question="q", options=["a", "b"], multiple=True)
    assert result["success"] is True, result
    assert _json.loads(send.calls.last.request.content) == {
        "chatId": CHAT_ID,
        "type": "poll",
        "poll": {"name": "q", "options": ["a", "b"], "multipleAnswers": True},
    }
    assert not actions.called


async def test_poll_name_is_an_alias_of_question(
    client: ChatlyticsClient, mock_router: respx.MockRouter
) -> None:
    send = mock_router.post("/api/v1/send").mock(return_value=_send_ok())
    await chatlytics_poll(client, chatId=CHAT_ID, name="aliased", options=["a", "b"])
    body = _json.loads(send.calls.last.request.content)
    assert body["poll"] == {"name": "aliased", "options": ["a", "b"], "multipleAnswers": False}
    await chatlytics_poll(client, chatId=CHAT_ID, question="q", name="ignored", options=["a", "b"])
    assert _json.loads(send.calls.last.request.content)["poll"]["name"] == "q"


async def test_poll_without_question_or_name_sends_nothing(
    client: ChatlyticsClient, mock_router: respx.MockRouter
) -> None:
    send = mock_router.post("/api/v1/send").mock(return_value=_send_ok())
    result = await chatlytics_poll(client, chatId=CHAT_ID, options=["a", "b"])
    assert result["success"] is False
    assert not send.called


# omernesh/chatlytics-hermes#45: every send-class verb the hub refuses on /api/v1/actions for a bot
# token (chatlytics.ai SEND_CLASS_ALTERNATIVE) goes to /api/v1/send, in the shape that route reads
# (chatlytics.ai src/proxy-send-handler.ts, src/proxy-send-rich-types.ts). Fake ids only.
DM = "15550001234@c.us"
QUOTED = f"false_{CHAT_ID}_Q1"
POLL_MID = f"true_{CHAT_ID}_P1"

_DISPATCH_SEND_CASES = [
    ("send", {"text": "hi"}, {"chatId": CHAT_ID, "text": "hi"}),
    ("send", {"text": "hi", "replyToId": QUOTED}, {"chatId": CHAT_ID, "text": "hi", "replyTo": QUOTED}),
    ("reply", {"messageId": QUOTED, "text": "re"}, {"chatId": CHAT_ID, "text": "re", "replyTo": QUOTED}),
    ("poll", {"name": "q", "options": ["a", "b"], "multipleAnswers": True},
     {"chatId": CHAT_ID, "type": "poll", "poll": {"name": "q", "options": ["a", "b"], "multipleAnswers": True}}),
    ("sendPoll", {"name": "q", "options": ["a", "b"], "replyToId": QUOTED},
     {"chatId": CHAT_ID, "type": "poll", "poll": {"name": "q", "options": ["a", "b"], "multipleAnswers": False},
      "reply_to": QUOTED}),
    ("sendImage", {"file": "https://cdn.test/a.png", "caption": "c", "replyToId": QUOTED},
     {"chatId": CHAT_ID, "type": "image", "file": {"url": "https://cdn.test/a.png", "mimetype": "image/png", "filename": "a.png"},
      "caption": "c", "reply_to": QUOTED}),
    ("sendVideo", {"url": "https://cdn.test/v.mp4"},
     {"chatId": CHAT_ID, "type": "video", "file": {"url": "https://cdn.test/v.mp4", "mimetype": "video/mp4", "filename": "v.mp4"}}),
    ("sendFile", {"file": "https://cdn.test/dl?id=7", "filename": "report.pdf", "caption": "r"},
     {"chatId": CHAT_ID, "type": "file",
      "file": {"url": "https://cdn.test/dl?id=7", "mimetype": "application/pdf", "filename": "report.pdf"}, "caption": "r"}),
    ("sendVoice", {"voice": {"url": "https://cdn.test/n.ogg", "mimetype": "audio/ogg; codecs=opus"}},
     {"chatId": CHAT_ID, "type": "voice", "file": {"url": "https://cdn.test/n.ogg", "mimetype": "audio/ogg; codecs=opus"}}),
    ("sendPollVote", {"pollMessageId": POLL_MID, "votes": ["a"]},
     {"chatId": CHAT_ID, "type": "poll_vote", "votes": ["a"], "pollMessageId": POLL_MID}),
    ("sendLocation", {"latitude": 32.08, "longitude": 34.78, "title": "Here", "replyToId": QUOTED},
     {"chatId": CHAT_ID, "type": "location", "latitude": 32.08, "longitude": 34.78, "title": "Here", "reply_to": QUOTED}),
    ("sendContactVcard", {"contacts": [{"fullName": "A B", "phoneNumber": "+10000000001"}]},
     {"chatId": CHAT_ID, "type": "vcard", "contacts": [{"fullName": "A B", "phoneNumber": "+10000000001"}]}),
    ("sendEvent", {"name": "Meet", "startTime": 1800000000, "description": "d"},
     {"chatId": CHAT_ID, "type": "event", "name": "Meet", "startTime": 1800000000, "description": "d"}),
    ("sendLinkPreview", {"url": "https://example.test/x", "title": "X", "text": "see https://example.test/x"},
     {"chatId": CHAT_ID, "type": "link_preview", "url": "https://example.test/x", "title": "X",
      "text": "see https://example.test/x"}),
]


@pytest.mark.parametrize("action,params,expected", _DISPATCH_SEND_CASES, ids=[c[0] + str(i) for i, c in enumerate(_DISPATCH_SEND_CASES)])
async def test_dispatch_send_verbs_post_send_in_its_shape(
    client: ChatlyticsClient, mock_router: respx.MockRouter, action, params, expected
) -> None:
    send = mock_router.post("/api/v1/send").mock(return_value=_send_ok())
    actions = mock_router.post("/api/v1/actions").mock(
        return_value=httpx.Response(403, json={"success": False, "error": "bot_send_via_dispatch_denied"})
    )
    # A model-chosen session, inside params or top-level, never reaches /send.
    result = await chatlytics_dispatch(
        client, action=action, target=CHAT_ID, parameters={**params, "session": "theirs"}, session="theirs"
    )
    assert result["success"] is True, result
    assert _json.loads(send.calls.last.request.content) == expected
    assert not actions.called


async def test_dispatch_reply_and_vote_take_the_chat_from_a_full_message_id(
    client: ChatlyticsClient, mock_router: respx.MockRouter
) -> None:
    send = mock_router.post("/api/v1/send").mock(return_value=_send_ok())
    await chatlytics_dispatch(client, action="reply", parameters={"messageId": QUOTED, "text": "re"})
    assert _json.loads(send.calls.last.request.content)["chatId"] == CHAT_ID
    await chatlytics_dispatch(client, action="sendPollVote", parameters={"messageId": POLL_MID, "votes": ["a"]})
    body = _json.loads(send.calls.last.request.content)
    assert body["chatId"] == CHAT_ID and body["pollMessageId"] == POLL_MID and "messageId" not in body


@pytest.mark.parametrize("action,target,params,needle", [
    ("sendImage", CHAT_ID, {"file": "/tmp/a.png"}, "http(s) URL"),
    ("sendFile", CHAT_ID, {}, "http(s) URL"),
    ("reply", CHAT_ID, {"text": "re"}, "messageId"),
    ("send", None, {"text": "hi"}, "chatId"),
    ("sendPoll", CHAT_ID, {"options": ["a", "b"]}, "name"),
    ("sendPollVote", DM, {"pollMessageId": POLL_MID, "votes": ["a"]}, "poll's message id"),
    # The hub's /send refuses an image on link_preview (400); the model is told here, before posting.
    ("sendLinkPreview", CHAT_ID, {"url": "https://example.test/x", "title": "X", "image": "https://cdn.test/i.png"}, "image"),
])
async def test_dispatch_send_verbs_that_cant_be_shaped_send_nothing(
    client: ChatlyticsClient, mock_router: respx.MockRouter, action, target, params, needle
) -> None:
    send = mock_router.post("/api/v1/send").mock(return_value=_send_ok())
    actions = mock_router.post("/api/v1/actions").mock(return_value=httpx.Response(200, json={"success": True}))
    result = await chatlytics_dispatch(client, action=action, target=target, parameters=params)
    assert result["success"] is False and needle in result["error"] and "Nothing was sent" in result["error"]
    assert not send.called and not actions.called


# The /actions `send` aliases (chatlytics.ai channel.ts): `message` is the text, and a `contacts` array
# is sent as vCards. `text` wins over `message`, as there.
@pytest.mark.parametrize("params,expected", [
    ({"message": "hi"}, {"chatId": CHAT_ID, "text": "hi"}),
    ({"text": "t", "message": "m"}, {"chatId": CHAT_ID, "text": "t"}),
    ({"contacts": [{"fullName": "A B", "phoneNumber": "+10000000001"}], "replyToId": QUOTED},
     {"chatId": CHAT_ID, "type": "vcard", "contacts": [{"fullName": "A B", "phoneNumber": "+10000000001"}],
      "reply_to": QUOTED}),
])
async def test_dispatch_send_keeps_the_actions_aliases(
    client: ChatlyticsClient, mock_router: respx.MockRouter, params, expected
) -> None:
    send = mock_router.post("/api/v1/send").mock(return_value=_send_ok())
    assert (await chatlytics_dispatch(client, action="send", target=CHAT_ID, parameters=params))["success"] is True
    assert _json.loads(send.calls.last.request.content) == expected


async def test_dispatch_send_reads_target_inside_parameters(
    client: ChatlyticsClient, mock_router: respx.MockRouter
) -> None:
    send = mock_router.post("/api/v1/send").mock(return_value=_send_ok())
    assert (await chatlytics_dispatch(client, action="send", parameters={"target": CHAT_ID, "text": "hi"}))["success"]
    assert _json.loads(send.calls.last.request.content) == {"chatId": CHAT_ID, "text": "hi"}
    # An explicit chatId still wins, as for the top-level target.
    await chatlytics_dispatch(client, action="send", parameters={"target": DM, "chatId": CHAT_ID, "text": "hi"})
    assert _json.loads(send.calls.last.request.content)["chatId"] == CHAT_ID


def test_dispatch_schema_says_the_session_is_ignored_for_sends() -> None:
    from chatlytics_hermes.tools import DISPATCH_SCHEMA

    text = DISPATCH_SCHEMA["properties"]["session"]["description"]
    assert "Ignored for send verbs and edit" in text


@pytest.mark.parametrize("action", ["sendList", "sendTextStatus", "someNewVerb"])
async def test_dispatch_verbs_send_cant_carry_still_go_to_actions(
    client: ChatlyticsClient, mock_router: respx.MockRouter, action
) -> None:
    send = mock_router.post("/api/v1/send").mock(return_value=_send_ok())
    actions = mock_router.post("/api/v1/actions").mock(side_effect=_strict_hub)
    await chatlytics_dispatch(client, action=action, target=CHAT_ID, parameters={"x": 1}, session="s")
    assert _json.loads(actions.calls.last.request.content) == {
        "action": action, "params": {"chatId": CHAT_ID, "x": 1}, "session": "s",
    }
    assert not send.called


async def test_dispatch_target_maps_to_chatid_never_bare_target(
    client: ChatlyticsClient, mock_router: respx.MockRouter
) -> None:
    route = mock_router.post("/api/v1/actions").mock(side_effect=_strict_hub)
    await chatlytics_dispatch(client, action="sendSeen", target="t@g.us")
    params = _json.loads(route.calls.last.request.content)["params"]
    assert params == {"chatId": "t@g.us"}
    assert "target" not in params


async def test_dispatch_caller_chatid_not_clobbered_by_target(
    client: ChatlyticsClient, mock_router: respx.MockRouter
) -> None:
    route = mock_router.post("/api/v1/actions").mock(side_effect=_strict_hub)
    await chatlytics_dispatch(
        client, action="kick", target="t@g.us", parameters={"chatId": "own@g.us"}
    )
    params = _json.loads(route.calls.last.request.content)["params"]
    assert params["chatId"] == "own@g.us"


# --- #17: chatlytics_access / chatlytics_gates ---


def _resolve_envelope(best: Any) -> Dict[str, Any]:
    payload = {"matches": [best] if best else [], "best": best, "ambiguous": best is None}
    return {
        "success": True,
        "result": {"content": [{"type": "text", "text": _json.dumps(payload)}]},
    }


async def test_access_list_grants(client, mock_router) -> None:
    route = mock_router.get("/api/v1/bot/me/access-grants").mock(
        return_value=httpx.Response(200, json={"grants": []})
    )
    result = await chatlytics_access(client, action="list_grants")
    assert result == {"success": True, "grants": []}
    assert route.calls.last.request.headers["authorization"] == EXPECTED_AUTH


async def test_access_grant_default_hours_jid_passthrough(client, mock_router) -> None:
    route = mock_router.post("/api/v1/bot/me/access-grants").mock(
        return_value=httpx.Response(201, json={"ok": True})
    )
    result = await chatlytics_access(client, action="grant", target=CHAT_ID)
    assert result["success"] is True
    # group JID -> scope group; no hours/expires_at (server default 8h)
    assert _json.loads(route.calls.last.request.content) == {"jid": CHAT_ID, "scope": "group"}


async def test_access_grant_permanent_sends_explicit_null(client, mock_router) -> None:
    route = mock_router.post("/api/v1/bot/me/access-grants").mock(
        return_value=httpx.Response(201, json={"ok": True})
    )
    await chatlytics_access(client, action="grant", target="12025550101@c.us", permanent=True)
    assert _json.loads(route.calls.last.request.content) == {
        "jid": "12025550101@c.us", "scope": "dm", "expires_at": None,
    }


async def test_access_grant_hours_and_permanent_refused(client, mock_router) -> None:
    result = await chatlytics_access(
        client, action="grant", target="12025550101@c.us", permanent=True, hours=2
    )
    assert result["success"] is False
    assert "not both" in result["error"]


async def test_access_grant_resolves_name(client, mock_router) -> None:
    resolve = mock_router.post("/api/v1/actions").mock(
        return_value=httpx.Response(200, json=_resolve_envelope({"jid": "12025550101@c.us", "name": "Dana"}))
    )
    grant = mock_router.post("/api/v1/bot/me/access-grants").mock(
        return_value=httpx.Response(201, json={"ok": True})
    )
    result = await chatlytics_access(client, action="grant", target="Dana", hours=3)
    assert result["success"] is True
    assert _json.loads(resolve.calls.last.request.content)["action"] == "resolveTarget"
    assert _json.loads(grant.calls.last.request.content) == {
        "jid": "12025550101@c.us", "scope": "dm", "hours": 3,
    }


async def test_access_grant_ambiguous_name_refused(client, mock_router) -> None:
    mock_router.post("/api/v1/actions").mock(
        return_value=httpx.Response(200, json=_resolve_envelope(None))
    )
    grant = mock_router.post("/api/v1/bot/me/access-grants")
    result = await chatlytics_access(client, action="grant", target="Dana")
    assert result["success"] is False
    assert not grant.called


async def test_access_revoke_uses_delete_with_query(client, mock_router) -> None:
    route = mock_router.delete("/api/v1/bot/me/access-grants").mock(
        return_value=httpx.Response(200, json={"revoked": 1})
    )
    result = await chatlytics_access(client, action="revoke", target="12025550101@c.us")
    assert result["success"] is True
    q = route.calls.last.request.url.params
    assert q["jid"] == "12025550101@c.us" and q["scope"] == "dm"


async def test_access_grant_needs_target(client, mock_router) -> None:
    result = await chatlytics_access(client, action="grant")
    assert result["success"] is False and "needs target" in result["error"]


async def test_access_get_allowed_groups_passes_session(client, mock_router) -> None:
    route = mock_router.get("/api/v1/bot/me/allowed-groups").mock(
        return_value=httpx.Response(200, json={"allowedGroups": []})
    )
    await chatlytics_access(client, action="get_allowed_groups", session="s1")
    assert route.calls.last.request.url.params["session"] == "s1"


async def test_access_edit_allowed_groups_patch(client, mock_router) -> None:
    route = mock_router.patch("/api/v1/bot/me/allowed-groups").mock(
        return_value=httpx.Response(200, json={"allowedGroups": [CHAT_ID]})
    )
    result = await chatlytics_access(client, action="edit_allowed_groups", add=[CHAT_ID], session="s1")
    assert result["success"] is True
    assert _json.loads(route.calls.last.request.content) == {"session": "s1", "add": [CHAT_ID]}


async def test_access_edit_allowed_groups_needs_add_or_remove(client, mock_router) -> None:
    result = await chatlytics_access(client, action="edit_allowed_groups")
    assert result["success"] is False and "add and/or remove" in result["error"]


async def test_access_scope_denied_maps_to_error(client, mock_router) -> None:
    mock_router.post("/api/v1/bot/me/access-grants").mock(
        return_value=httpx.Response(403, json={"error": "bot_scope_denied"})
    )
    result = await chatlytics_access(client, action="grant", target=CHAT_ID, permanent=True)
    assert result["success"] is False
    assert result["status_code"] == 403 and result["error"] == "bot_scope_denied"


async def test_gates_get_quiet_hours(client, mock_router) -> None:
    mock_router.get("/api/v1/bot/me/quiet-hours").mock(
        return_value=httpx.Response(200, json={"enabled": True})
    )
    result = await chatlytics_gates(client, action="get_quiet_hours")
    assert result == {"success": True, "enabled": True}


async def test_gates_set_quiet_hours_puts_only_supplied_fields(client, mock_router) -> None:
    route = mock_router.put("/api/v1/bot/me/quiet-hours").mock(
        return_value=httpx.Response(200, json={"ok": True})
    )
    await chatlytics_gates(client, action="set_quiet_hours", start="22:00", end="07:00", timezone=None)
    # explicit null timezone is kept; unsupplied jitterMinutes is absent
    assert _json.loads(route.calls.last.request.content) == {
        "start": "22:00", "end": "07:00", "timezone": None,
    }


async def test_gates_reset_and_ban_risk_error(client, mock_router) -> None:
    route = mock_router.put("/api/v1/bot/me/quiet-hours").mock(
        return_value=httpx.Response(400, json={"error": "ban_risk_refused"})
    )
    result = await chatlytics_gates(client, action="set_quiet_hours", enabled=False, reset=True)
    assert _json.loads(route.calls.last.request.content) == {"enabled": False, "reset": True}
    assert result["success"] is False and result["error"] == "ban_risk_refused"


async def test_access_edit_allowed_groups_other_session_rejects_names(client, mock_router) -> None:
    route = mock_router.patch("/api/v1/bot/me/allowed-groups").mock(
        return_value=httpx.Response(200, json={"ok": True})
    )
    result = await chatlytics_access(client, action="edit_allowed_groups", session="other", add=["Family"])
    assert result["success"] is False and "@g.us" in result["error"] and "Family" in result["error"]
    assert not route.called


async def test_access_edit_allowed_groups_other_session_accepts_jids(client, mock_router) -> None:
    route = mock_router.patch("/api/v1/bot/me/allowed-groups").mock(
        return_value=httpx.Response(200, json={"ok": True})
    )
    result = await chatlytics_access(client, action="edit_allowed_groups", session="other", add=[CHAT_ID])
    assert result["success"] is True
    assert _json.loads(route.calls.last.request.content) == {"session": "other", "add": [CHAT_ID]}
