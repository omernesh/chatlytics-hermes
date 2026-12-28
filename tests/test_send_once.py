"""A message reaches the chat once: lost answers (issue #2) and replies cut off halfway (issue #1)."""

from __future__ import annotations

import asyncio
import json as _json
from typing import Any, Dict, List

import httpx
import pytest
import respx

from chatlytics_hermes import adapter as adapter_mod
from chatlytics_hermes import send_once, tools
from chatlytics_hermes.adapter import ChatlyticsAdapter
from chatlytics_hermes.client import ChatlyticsClient
from tests._fixtures import FakePlatformConfig

BASE = "https://hub.example"
CHAT = "120363000000000000@g.us"
OK = httpx.Response(200, json={"ok": True, "message_id": "m-1"})
IN_PROGRESS = httpx.Response(409, json={"code": "idempotency_in_progress"}, headers={"Retry-After": "5"})
UNKNOWN = httpx.Response(502, json={"success": False, "code": "send_outcome_unknown", "error": "send_outcome_unknown"})
ERROR_PAGE = httpx.Response(502, text="<html>error code: 502</html>")


def partial(*rest: str, ids: tuple = ("p-1",), unconfirmed: bool = False) -> httpx.Response:
    body: Dict[str, Any] = {
        "ok": False, "partial": True, "error": "partial_delivery", "message": "Only part was delivered.",
        "chunks": len(ids) + len(rest), "chunks_sent": len(ids), "chunks_remaining": len(rest),
        "message_id": ids[0], "message_ids": list(ids),
    }
    if rest:
        body["remaining_chunks"] = list(rest)
    if unconfirmed:
        body["unconfirmed_chunk"] = len(ids) + 1
    return httpx.Response(207, json=body)


@pytest.fixture
def waits(monkeypatch) -> List[float]:
    slept: List[float] = []

    async def fake(seconds: float) -> None:
        slept.append(seconds)

    monkeypatch.setattr(send_once, "_sleep", fake)
    return slept


@pytest.fixture
def router():
    with respx.mock(base_url=BASE, assert_all_called=False) as r:
        r.get("/health").mock(return_value=httpx.Response(200, json={}))
        yield r


@pytest.fixture
async def adapter(router, waits):
    made = ChatlyticsAdapter(FakePlatformConfig(extra={"base_url": BASE, "api_key": "k", "session": "s"}))
    await made.connect()
    yield made
    await made.disconnect()


def sends(route: respx.Route) -> List[Dict[str, Any]]:
    return [_json.loads(c.request.content) for c in route.calls]


def keys(route: respx.Route) -> List[str]:
    return [c.request.headers["Idempotency-Key"] for c in route.calls]


# --- a lost answer ---------------------------------------------------------


@pytest.mark.parametrize("lost", [httpx.ReadError(""), httpx.ReadTimeout(""), httpx.RemoteProtocolError("gone")])
async def test_a_lost_answer_is_asked_for_again_with_the_same_id(adapter, router, waits, lost) -> None:
    route = router.post("/api/v1/send").mock(side_effect=[lost, OK])
    result = await adapter.send(CHAT, "hello")
    assert result.success and result.message_id == "m-1"
    assert len(set(keys(route))) == 1 and len(route.calls) == 2
    assert sends(route)[0] == sends(route)[1]
    assert waits == [1.0]


async def test_two_messages_have_two_ids(adapter, router) -> None:
    route = router.post("/api/v1/send").mock(return_value=OK)
    await adapter.send(CHAT, "same")
    await adapter.send(CHAT, "same")
    assert len(set(keys(route))) == 2


def assert_never_sent_again(adapter, result) -> None:
    """What each hermes-agent version reads before it sends a failed message again."""
    assert not result.success and not result.retryable
    assert result.raw_response["delivery_uncertain"] is True
    assert "may have been delivered" in result.error
    assert not adapter._is_retryable_error(result.error)
    assert adapter._is_timeout_error(result.error)


@pytest.mark.parametrize("why", ["", "network is unreachable", "[Errno 32] Broken pipe"])
async def test_an_answer_that_never_comes_is_not_sent_again(adapter, router, why) -> None:
    route = router.post("/api/v1/send").mock(side_effect=httpx.ReadError(why))
    result = await adapter.send(CHAT, "hello")
    assert_never_sent_again(adapter, result)
    assert "ReadError" in result.error
    assert len(route.calls) == 3 and len(set(keys(route))) == 1


async def test_the_real_host_sends_an_unknown_message_once(adapter, router) -> None:
    """Through hermes-agent's own retry: no second id, no plain-text copy, no failure notice."""
    route = router.post("/api/v1/send").mock(return_value=UNKNOWN)
    result = await adapter._send_with_retry(chat_id=CHAT, content="hello", base_delay=0)
    assert not result.success
    assert len(route.calls) == 1


async def test_a_server_that_cannot_be_reached_got_nothing(adapter, router) -> None:
    route = router.post("/api/v1/send").mock(side_effect=httpx.ConnectError(""))
    result = await adapter.send(CHAT, "hello")
    assert result.retryable and "ConnectError" in result.error and "no detail" in result.error
    assert len(route.calls) == 1


async def test_unreachable_after_a_lost_answer_is_still_unknown(adapter, router) -> None:
    router.post("/api/v1/send").mock(side_effect=[httpx.ReadError(""), *[httpx.ConnectError("")] * 2])
    assert_never_sent_again(adapter, await adapter.send(CHAT, "hello"))


async def test_a_send_still_running_is_waited_for(adapter, router, waits) -> None:
    route = router.post("/api/v1/send").mock(side_effect=[httpx.ReadTimeout(""), IN_PROGRESS, IN_PROGRESS, OK])
    assert (await adapter.send(CHAT, "hello")).success
    assert waits == [1.0, 5.0, 5.0] and len(set(keys(route))) == 1


async def test_a_send_that_never_ends_is_given_up_on(adapter, router, waits) -> None:
    router.post("/api/v1/send").mock(return_value=IN_PROGRESS)
    assert_never_sent_again(adapter, await adapter.send(CHAT, "hello"))
    assert sum(waits) == 60.0


async def test_the_edit_of_a_bubble_is_not_sent_as_a_new_message_when_it_may_have_worked(adapter, router) -> None:
    route = router.post("/api/v1/send").mock(side_effect=httpx.ReadError(""))
    adapter._store_progress_bubble(CHAT, "bubble-1")
    assert_never_sent_again(adapter, await adapter.send(CHAT, "hello"))
    assert all(b["edit_message_id"] == "bubble-1" for b in sends(route))


async def test_a_refused_edit_is_sent_plain_under_a_new_id(adapter, router) -> None:
    route = router.post("/api/v1/send").mock(side_effect=[httpx.Response(500, json={"error": "x"}), OK])
    adapter._store_progress_bubble(CHAT, "bubble-1")
    assert (await adapter.send(CHAT, "hello")).success
    assert len(set(keys(route))) == 2


# --- an error page in place of the answer ----------------------------------


@pytest.mark.parametrize(
    "status, outcome",
    [("sent", "success"), ("unknown", "uncertain"), ("not_found", "retry")],
)
async def test_an_error_page_is_settled_by_asking_what_happened(adapter, router, status, outcome) -> None:
    route = router.post("/api/v1/send").mock(return_value=ERROR_PAGE)
    lookup = router.get(url__regex=r"/api/v1/send/\w+").mock(
        return_value=httpx.Response(
            200, json={"success": True, "status": status, "outcome": {"ok": True, "message_id": "m-9"}}
        )
    )
    result = await adapter.send(CHAT, "hello")
    assert lookup.calls[0].request.url.path.endswith(keys(route)[0])
    if outcome == "success":
        assert result.success and result.message_id == "m-9"
    elif outcome == "uncertain":
        assert_never_sent_again(adapter, result)
    else:
        assert not result.success and result.retryable
    assert len(route.calls) == 1


async def test_a_text_the_owner_holds_back_is_a_clear_answer(adapter, router) -> None:
    route = router.post("/api/v1/send").mock(return_value=ERROR_PAGE)
    router.get(url__regex=r"/api/v1/send/\w+").mock(return_value=httpx.Response(
        200, json={"success": True, "status": "not_sent", "outcome": {"ok": True, "not_sent": "text_rule"}}))
    result = await adapter.send(CHAT, "hello")
    assert result.success and result.message_id is None and result.raw_response["not_sent"] == "text_rule"
    assert len(route.calls) == 1


LOOKUP = r"/api/v1/send/\w+"
RATE_LIMITED = httpx.Response(429, json={"error": "rate limited"})


@pytest.mark.parametrize("page", [ERROR_PAGE, RATE_LIMITED, httpx.Response(503, json={"error": "starting"})])
async def test_a_restart_during_a_send_does_not_send_it_twice(adapter, router, waits, page) -> None:
    """Delivered, connection dropped, then nothing but error answers until the server is back."""
    route = router.post("/api/v1/send").mock(side_effect=[httpx.ReadError(""), page, page, page, OK])
    router.get(url__regex=LOOKUP).mock(return_value=page)
    result = await adapter._send_with_retry(chat_id=CHAT, content="hello", base_delay=0)
    assert result.success and result.message_id == "m-1"
    assert len(set(keys(route))) == 1 and waits == [1.0, 2.0, 5.0, 10.0]


@pytest.mark.parametrize("first", [httpx.ReadError(""), ERROR_PAGE])
@pytest.mark.parametrize("bubble", [False, True])
async def test_a_server_that_stays_away_after_a_lost_answer_leaves_it_unknown(adapter, router, waits, first, bubble):
    route = router.post("/api/v1/send").mock(side_effect=[first, *[ERROR_PAGE] * 20])
    router.get(url__regex=LOOKUP).mock(return_value=ERROR_PAGE)
    if bubble:
        adapter._store_progress_bubble(CHAT, "bubble-1")
    result = await adapter._send_with_retry(chat_id=CHAT, content="hello", base_delay=0)
    assert_never_sent_again(adapter, result)
    assert len(set(keys(route))) == 1 and sum(waits) <= 70.0


async def test_an_error_after_a_lost_answer_with_no_record_may_be_sent_again(adapter, router) -> None:
    route = router.post("/api/v1/send").mock(side_effect=[httpx.ReadError(""), ERROR_PAGE])
    router.get(url__regex=LOOKUP).mock(return_value=httpx.Response(200, json={"status": "not_found"}))
    result = await adapter.send(CHAT, "hello")
    assert result.retryable and len(route.calls) == 2


async def test_a_proxy_without_a_server_behind_it_got_nothing(adapter, router) -> None:
    page = httpx.Response(503, text="<html>no server</html>")
    route = router.post("/api/v1/send").mock(return_value=page)
    router.get(url__regex=LOOKUP).mock(return_value=page)
    assert (await adapter.send(CHAT, "hello")).retryable
    assert len(set(keys(route))) == 1


# --- media, cron and tools -------------------------------------------------


async def test_media_is_not_sent_twice(adapter, router) -> None:
    route = router.post("/api/v1/send").mock(side_effect=httpx.ReadError(""))
    result = await adapter.send_document(CHAT, "https://files.example/a.pdf")
    assert_never_sent_again(adapter, result)
    files = [key for key, body in zip(keys(route), sends(route)) if "file" in body]
    assert len(files) == 3 and len(set(files)) == 1  # what follows is the notice in the chat
    assert route.calls[0].request.extensions["timeout"]["read"] == 90.0


async def test_a_slow_file_by_link_gets_minutes_too(adapter, router, waits) -> None:
    # chatlytics#2021: the server downloads the file, converts it and uploads it to WhatsApp under one request id.
    route = router.post("/api/v1/send").mock(side_effect=[IN_PROGRESS] * 40 + [OK])
    assert (await adapter.send_video(CHAT, "https://files.example/a.mp4")).success
    assert sum(waits) == 200 and len(set(keys(route))) == 1


async def test_a_dispatched_file_answers_before_hermes_agent_gives_it_up(router, monkeypatch) -> None:
    # chatlytics#2021: after the host's own timeout the agent would send the file again, under a new id.
    client = ChatlyticsClient(base_url=BASE, api_key="k")
    monkeypatch.setattr(tools, "_tool_times", lambda: (0.0, 0.1), raising=False)
    route = router.post("/api/v1/send").mock(side_effect=[IN_PROGRESS, OK])
    call = tools.chatlytics_dispatch(
        client, action="sendVideo", target=CHAT, parameters={"video": "https://files.example/a.mp4"}
    )
    out = await asyncio.wait_for(call, 3)
    assert not out["success"] and "still being sent" in out["error"] and "do not send it again" in out["error"]
    assert len(route.calls) == 1
    await client.aclose()


async def test_a_cron_message_keeps_its_id(router, waits, monkeypatch) -> None:
    monkeypatch.setenv("CHATLYTICS_BASE_URL", BASE)
    monkeypatch.setenv("CHATLYTICS_BOT_TOKEN", "sk_bot_x")
    route = router.post("/api/v1/send").mock(side_effect=[httpx.ReadError(""), OK])
    assert (await adapter_mod._standalone_send(None, CHAT, "hello"))["success"]
    assert len(set(keys(route))) == 1 and len(route.calls) == 2


async def test_a_tools_send_keeps_its_id_and_says_what_is_unknown(router, waits) -> None:
    client = ChatlyticsClient(base_url=BASE, api_key="k")
    route = router.post("/api/v1/send").mock(side_effect=[httpx.ReadError(""), OK, UNKNOWN])
    assert (await tools._post(client, "/api/v1/send", {"chatId": CHAT, "text": "x"}))["success"]
    assert len(set(keys(route))) == 1
    out = await tools._post(client, "/api/v1/send", {"chatId": CHAT, "text": "y"})
    assert not out["success"] and "do not send it again" in out["error"]
    await client.aclose()


async def test_a_tool_is_told_which_text_is_missing(router, waits) -> None:
    client = ChatlyticsClient(base_url=BASE, api_key="k")
    router.post("/api/v1/send").mock(return_value=partial("two", "three"))
    out = await tools._post(client, "/api/v1/send", {"chatId": CHAT, "text": "onetwothree"})
    assert not out["success"] and "1 of 3" in out["error"]
    assert out["raw_response"]["remaining_chunks"] == ["two", "three"]
    await client.aclose()


# --- a reply cut off halfway -----------------------------------------------


async def test_only_the_rest_of_a_cut_off_reply_is_sent(adapter, router) -> None:
    route = router.post("/api/v1/send").mock(
        side_effect=[partial("two ", "three"), httpx.Response(200, json={"ok": True, "message_id": "p-2"})]
    )
    result = await adapter.send(CHAT, "one two three", reply_to="q-1")
    assert result.success and result.message_id == "p-2"
    assert tuple(getattr(result, "continuation_message_ids", ("p-1",))) == ("p-1",)
    first, rest = sends(route)
    assert rest["text"] == "two three" and "replyTo" not in rest
    assert rest["chatId"] == first["chatId"] and rest["session"] == first["session"]
    assert len(set(keys(route))) == 2


async def test_a_bubble_edited_into_part_of_a_reply_is_not_followed_by_all_of_it(adapter, router) -> None:
    route = router.post("/api/v1/send").mock(side_effect=[partial("two"), OK])
    adapter._store_progress_bubble(CHAT, "bubble-1")
    assert (await adapter.send(CHAT, "one two")).success
    assert sends(route)[1]["text"] == "two" and "edit_message_id" not in sends(route)[1]


async def test_the_rest_can_be_cut_off_too(adapter, router) -> None:
    route = router.post("/api/v1/send").mock(side_effect=[partial("b", "c"), partial("c", ids=("p-2",)), OK])
    assert (await adapter.send(CHAT, "abc")).success
    assert [b["text"] for b in sends(route)] == ["abc", "bc", "c"]


async def test_the_rest_waits_for_the_burst_cap(adapter, router, monkeypatch) -> None:
    slept: List[float] = []

    async def fake(seconds: float) -> None:
        slept.append(seconds)

    refused = httpx.Response(403, json={"error": "[mimicry] Send blocked: Burst cap reached (5/5 in 60s)"})
    route = router.post("/api/v1/send").mock(side_effect=[partial("b"), refused, OK])
    monkeypatch.setattr(adapter_mod.asyncio, "sleep", fake)
    assert (await adapter.send(CHAT, "ab")).success
    assert 60.0 in slept and [b["text"] for b in sends(route)] == ["ab", "b", "b"]


async def test_a_rest_that_is_refused_never_brings_the_whole_reply_back(adapter, router) -> None:
    route = router.post("/api/v1/send").mock(
        side_effect=[partial("two"), *[httpx.Response(400, json={"error": "no"})] * 5]
    )
    result = await adapter._send_with_retry(chat_id=CHAT, content="one two", base_delay=0)
    assert not result.success and "1 of 2" in result.error
    assert result.raw_response["partial_overflow"] and result.raw_response["delivered_prefix"] == "one "
    assert [b["text"] for b in sends(route)] == ["one two", "two"]


async def test_a_cut_off_reply_whose_rest_is_not_known_is_not_sent_again(adapter, router) -> None:
    """The server's repeated answer leaves the missing text out."""
    route = router.post("/api/v1/send").mock(side_effect=[httpx.ReadError(""), partial()])
    result = await adapter._send_with_retry(chat_id=CHAT, content="one two", base_delay=0)
    assert not result.success and result.raw_response["delivery_uncertain"]
    assert len(route.calls) == 2


async def test_a_rest_whose_answer_is_lost_is_unknown(adapter, router) -> None:
    router.post("/api/v1/send").mock(side_effect=[partial("two"), UNKNOWN])
    assert_never_sent_again(adapter, await adapter.send(CHAT, "one two"))


# --- a part that may have arrived (chatlytics#2415) --------------------------


def assert_one_part_is_unclear(adapter, result, part: str, shown: str) -> None:
    assert not result.success and not result.retryable
    assert "may have arrived" in result.error
    assert adapter._is_timeout_error(result.error) and not adapter._is_retryable_error(result.error)
    raw = result.raw_response
    assert raw["partial_overflow"] and raw["delivery_uncertain"] is True
    assert raw["unconfirmed_text"] == [part] and raw["delivered_prefix"] == shown


async def test_a_part_that_may_have_arrived_is_left_out_and_the_later_ones_are_sent(adapter, router) -> None:
    done = httpx.Response(200, json={"ok": True, "message_id": "p-3"})
    route = router.post("/api/v1/send").mock(side_effect=[partial("two ", "three", unconfirmed=True), done])
    result = await adapter._send_with_retry(chat_id=CHAT, content="one two three", base_delay=0)
    assert [b["text"] for b in sends(route)] == ["one two three", "three"]
    assert_one_part_is_unclear(adapter, result, "two ", "one two three")
    assert "Everything else was delivered" in result.error and result.message_id == "p-3"


async def test_nothing_is_sent_when_only_the_last_part_is_unclear(adapter, router) -> None:
    route = router.post("/api/v1/send").mock(return_value=partial("three", ids=("p-1", "p-2"), unconfirmed=True))
    result = await adapter._send_with_retry(chat_id=CHAT, content="one two three", base_delay=0)
    assert len(route.calls) == 1 and result.message_id == "p-2"
    assert_one_part_is_unclear(adapter, result, "three", "one two three")


async def test_a_repeated_answer_with_an_unclear_part_sends_nothing(adapter, router) -> None:
    """The repeat has the number of the part, but no text."""
    route = router.post("/api/v1/send").mock(side_effect=[httpx.ReadError(""), partial(unconfirmed=True)])
    result = await adapter._send_with_retry(chat_id=CHAT, content="one two three", base_delay=0)
    assert not result.success and not result.retryable and result.raw_response["delivery_uncertain"]
    assert "part 2 may have arrived" in result.error and "delivered_prefix" not in result.raw_response
    assert len(route.calls) == 2 and len(set(keys(route))) == 1


async def test_an_unclear_part_stays_out_while_the_rest_waits_for_the_burst_cap(adapter, router, monkeypatch) -> None:
    async def fake(seconds: float) -> None:
        pass

    refused = httpx.Response(403, json={"error": "[mimicry] Send blocked: Burst cap reached (5/5 in 60s)"})
    route = router.post("/api/v1/send").mock(side_effect=[partial("b", "c", unconfirmed=True), refused, OK])
    monkeypatch.setattr(adapter_mod.asyncio, "sleep", fake)
    result = await adapter.send(CHAT, "abc")
    assert [b["text"] for b in sends(route)] == ["abc", "c", "c"]
    assert_one_part_is_unclear(adapter, result, "b", "abc")


async def test_an_unclear_part_and_a_refused_rest(adapter, router) -> None:
    route = router.post("/api/v1/send").mock(
        side_effect=[partial("b", "c", unconfirmed=True), *[httpx.Response(400, json={"error": "no"})] * 5]
    )
    result = await adapter._send_with_retry(chat_id=CHAT, content="abc", base_delay=0)
    assert [b["text"] for b in sends(route)] == ["abc", "c"]
    assert_one_part_is_unclear(adapter, result, "b", "ab")
    assert "after that was not sent" in result.error


async def test_a_reply_that_is_cut_off_each_time_names_only_what_is_really_missing(adapter, router) -> None:
    answers = [partial(*"bcde"), partial(*"cde"), partial(*"de"), partial("e")]
    route = router.post("/api/v1/send").mock(side_effect=answers)
    result = await adapter.send(CHAT, "abcde")
    assert [b["text"] for b in sends(route)] == ["abcde", "bcde", "cde", "de"]
    assert not result.success and result.raw_response["delivered_prefix"] == "abcd"


async def test_a_tool_is_told_to_check_the_chat_for_an_unclear_part(router, waits) -> None:
    client = ChatlyticsClient(base_url=BASE, api_key="k")
    router.post("/api/v1/send").mock(return_value=partial("two", "three", unconfirmed=True))
    out = await tools._post(client, "/api/v1/send", {"chatId": CHAT, "text": "onetwothree"})
    assert not out["success"] and "part 2 may have arrived" in out["error"] and "check the chat" in out["error"]
    assert out["raw_response"]["remaining_chunks"] == ["two", "three"]
    await client.aclose()
