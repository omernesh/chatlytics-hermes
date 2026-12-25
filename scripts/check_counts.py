#!/usr/bin/env python3
"""Check the Lextrove count tools on the live server (chatlytics-hermes#35).

Read-only. It prints PASS, FAIL or EMPTY and field names: no counts, names, ids or message text.
EMPTY means the chat has nothing of that kind, so the check proves nothing there: take another chat.

Run it with the Python of the running gateway (hermes-agent 1.0.8), on the profile whose config.yaml holds the servers.
An older environment left on the host can give a false "FAIL lextrove (no connection: TypeError)".

    HERMES_HOME=<profile folder> <the gateway's python> check_counts.py \\
        --session <bot's session> --group <id> --other-group <id> --dm <phone id> --dm-lid <id@lid> --word <word>
"""

import argparse
import json
import logging
import re
import sys

NO_CHAT = "120363000000000000@g.us"
# tool, endpoint, the field that says how much there is
NEW = (
    ("get_sender_analytics", "reaction-summary", "total_reactions"),
    ("get_domain_analytics", "growth", "data_points"),
    ("get_complex_analytics", "inactivity-gaps", "total_gaps"),
    ("get_complex_analytics", "media-overview", "total_files"),
    ("get_complex_analytics", "search-counts", "match_count"),
)


def amount(data, field):
    value = data[field]
    return sum(point["messages"] for point in value) if isinstance(value, list) else value


async def ask(server, tool, **args):
    """The answer's ``data``, or a short text that says what went wrong. Never the server's own text."""
    try:
        result = await server.session.call_tool(tool, arguments=args)
        text = " ".join(getattr(part, "text", "") for part in result.content)
        failed = getattr(result, "is_error", getattr(result, "isError", False))
    except Exception as exc:  # an MCP error, with the HTTP status in its text
        text, failed = str(exc), True
    if failed:
        status = re.search(r"API error \((\d{3})\)", text)
        return f"HTTP {status[1]}" if status else "error without a status"
    try:
        data = json.loads(text)["data"]
        return data if isinstance(data, dict) else "unexpected answer"
    except (ValueError, KeyError, TypeError):
        return "unexpected answer"


def judge(answer, field, empty):
    """(verdict, why) for an answer that must hold something, or nothing when ``empty``."""
    if isinstance(answer, str):
        return ("PASS" if empty and answer == "HTTP 404" else "FAIL"), answer
    try:
        found = amount(answer, field)
    except (KeyError, TypeError):
        return "FAIL", f"no field {field}"
    fields = "fields: " + ", ".join(sorted(answer))
    if empty:
        return ("FAIL", f"{field} is above 0") if found else ("PASS", fields)
    return ("PASS", fields) if found else ("EMPTY", f"{field} is 0")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    for name in ("session", "group", "other-group", "dm", "dm-lid", "word"):
        parser.add_argument(f"--{name}", required=True)
    parser.add_argument("--period", default="90d")
    parser.add_argument("--server", default="lextrove", help="the main server in config.yaml")
    parser.add_argument("--limited-server", default="lextrove_limited", help="the server with the limited key")
    opt = parser.parse_args()
    logging.disable(logging.CRITICAL)

    from tools.mcp.manager import _connect_server
    from tools.mcp.runtime import _ensure_mcp_loop, _run_on_mcp_loop, _stop_mcp_loop_if_idle
    from tools.mcp.transport import _load_mcp_config

    results = []

    def report(name, verdict, why):
        results.append(verdict)
        print(f"{verdict:5}  {name}  ({why})", flush=True)

    async def with_server(name, checks):
        config = _load_mcp_config().get(name)
        if not config:
            return report(name, "FAIL", "not in mcp_servers of this profile")
        try:
            server = await _connect_server(name, config)
        except Exception as exc:
            return report(name, "FAIL", f"no connection: {type(exc).__name__}")
        try:
            await checks(server)
        finally:
            await server.shutdown()

    async def main_key(server):
        base = {"session": opt.session, "period": opt.period}
        counts = {"endpoint": "counts", **base}
        for label, chat in (("this chat", opt.group), ("another chat", opt.other_group), ("no such chat", NO_CHAT)):
            answer = await ask(server, "get_volume_analytics", chat_id=chat, **counts)
            report(f"counts: {label}", *judge(answer, "total", chat == NO_CHAT))
        for tool, endpoint, field in NEW:
            args = {"endpoint": endpoint, **base, **({"q": opt.word} if endpoint == "search-counts" else {})}
            report(f"{endpoint}: group", *judge(await ask(server, tool, chat_id=opt.group, **args), field, False))
            report(f"{endpoint}: no such chat", *judge(await ask(server, tool, chat_id=NO_CHAT, **args), field, True))
            for last in (False, True):  # a message can arrive between the two calls, so a difference is asked again
                phone = await ask(server, tool, chat_id=opt.dm, **args)
                lid = await ask(server, tool, chat_id=opt.dm_lid, **args)
                if phone == lid or last:
                    break
            verdict, why = judge(phone, field, False)
            if verdict != "FAIL" and phone != lid:
                differ = lid if isinstance(lid, str) else ", ".join(sorted(k for k in phone if phone[k] != lid.get(k)))
                verdict, why = "FAIL", f"by @lid: {differ}"
            report(f"{endpoint}: DM by both ids", verdict, why)

    async def limited_key(server):
        answer = await ask(server, "get_volume_analytics", endpoint="counts", session=opt.session, chat_id=opt.group)
        why = answer if isinstance(answer, str) else "it answered"
        report("counts: limited key gets 403", "PASS" if why == "HTTP 403" else "FAIL", why)

    async def run():
        await with_server(opt.server, main_key)
        await with_server(opt.limited_server, limited_key)

    _ensure_mcp_loop()
    try:
        _run_on_mcp_loop(run, timeout=300)
    finally:
        _stop_mcp_loop_if_idle()
    print(" ".join(f"{verdict}={results.count(verdict)}" for verdict in ("PASS", "FAIL", "EMPTY")))
    return 0 if set(results) == {"PASS"} else 1


if __name__ == "__main__":
    sys.exit(main())
