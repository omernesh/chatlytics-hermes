"""Keep the owner's memory out of a turn whose reply reaches a third party.

When the owner summons a bot from their own number (``trigger_source: "from_me"``,
see ``trigger_context.py``), the reply goes into the owner's chat with someone else.
hermes-agent injects memory into every turn regardless of who reads the reply:

- ``<memory-context>`` fences on user messages, one per turn, replayed from history;
- the built-in MEMORY and USER PROFILE blocks, followed by the memory provider's
  block, in the system prompt, which is built once per session and frozen.

hermes-agent (0.22.5 through 0.23.1) has no per-turn switch. ``skip_memory`` is a constructor
option, the gateway never passes it, and the frozen prompt outlives any single turn. The one
supported point that covers the turn is ``llm_request`` middleware, which sees the final provider
request and runs again for every attempt, including after a fallback to another model. So the
rewrite happens here, and only when the request itself says whose turn it is: a context line rides
``channel_prompt`` into the system prompt, after the frozen part, and carries a token random per
process (``SUMMON_TOKEN`` for a summon, ``CHAT_SCOPE_TOKEN`` for any other chat, below). Compaction's
summary call and MoA's reference calls don't go through that middleware, so their input is cleaned where the
host builds it (:func:`guard_side_calls`, chatlytics-hermes#49). The summary the host asks for when a turn runs out of steps skips it too, and its text
is the reply, so a turn that loses its memory gets a fixed sentence instead (:func:`guard_step_limit`).

Detection is that token anywhere in the system strings, and no length is read to decide
it, so a forged block length can only make the cut bigger. A line without the current
token is a "stale line": the gateway pins a channel prompt, persists the pin, and hands
it back to synthetic turns after a restart (``_pinned_channel_inputs``). That still means
a third party may read the reply, so it counts when it sits past the prompt's tail, and it
is logged as an ERROR. An entry quoting the marker sits before the tail and changes nothing.

Memory entries are attacker-influenced text, so nothing here reads them to find where
they end. Each block's header carries the length of its content, computed by the host
(``MemoryStore._render_block``), and the cut is taken from that number. The middleware
can't compare against the store itself: it isn't given one, and a resumed session sends
the prompt frozen when the session began, which differs from the store after any write.
On Anthropic OAuth the host rewrites words in the prompt, so no length means anything:
the cut there runs from the first header to the latest tail anchor (:func:`_tail_start`).
Every entry comes before the host's own anchors, so an entry's copy of one can't be the
latest while a real one exists. The profile line goes with the cut on that route.

Fail closed, because a silent no-op after a hermes-agent upgrade is the main risk:

- middleware errors are swallowed by the host and the request goes out unchanged, so
  nothing here may raise on a summoned request: it falls back to :func:`_lockdown`;
- :func:`strip_ready` runs the real host renderers through the strip, and a probe
  through the host's live middleware chain, once per chain of callbacks. If either
  fails, :func:`summon_refusal` drops the summoned turn before it is dispatched;
- on a prompt the host did not rewrite, a block whose length doesn't check out, or a
  header line that isn't a whole block header, raises :class:`MemoryShapeError`, which
  locks the request down;
- a ``memory`` tool result that can't be parsed is replaced with a fixed error, and the result of
  every memory-provider tool (``MemoryManager.get_all_tool_names``) is replaced outright. A process
  that can't list those tools locks the request down (:func:`provider_tool_names`).

Every other chat on the bot's own number (the owner's decision, 2026-11-03 for direct chats, 2026-12-05 for groups,
chatlytics#952): every turn but the owner's own DM with the bot carries the chat read scope's line
(read_scope.py), and the reply goes to someone else, so the request is stripped the same way, cut at
that line. The owner check is ``owner.is_owner_dm``, the one that lifts the read scope, so a bot with
no ``allow_admin_from`` strips every chat, the owner's DM included.

The owner's per-bot opt-in (the owner's decision, 2026-12-05) is the one way to keep memory on a turn that would lose
it: ``dispatch.owner_memory_sharing`` exactly ``True`` on an authenticated envelope
(``read_scope.owner_memory_shared``), on a bot with an owner list. For a chat it is
``read_scope.owner_memory_applies``; for a summon the summoning number must also be on that list
(``read_scope.summon_shares_owner_memory``). It is recorded on the line's scope when the turn is
dispatched, and the middleware reads it from there, never from the prompt. A line, summon or chat,
counts only when it is the request's own context line (:func:`_opt_in_line`): the LAST marker line,
whatever its token, past the tail and the memory blocks, with its token nowhere else. A whole line can
be copied into a memory entry, and after a restart the real line carries an old token, so the copy
would be the only one with the current token. A line whose scope this process can't name (a restart, an eviction)
has no opt-in. Fail closed here too: :func:`chat_refusal`
drops such a turn before dispatch when the strip can't run or the turn carries no line to find.

DO NOT widen this to other turns without an explicit decision (chatlytics#952).
"""

from __future__ import annotations

import functools
import gc
import inspect
import json
import logging
import re
import threading
import weakref
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, FrozenSet, List, Mapping, Optional, Tuple

from . import read_scope
from .log_ids import log_id
from .owner import is_owner_dm
from .trigger_context import (
    CHAT_LIMIT_MARKER,
    CHAT_SCOPE_TOKEN,
    FROM_ME,
    SUMMON_TOKEN,
    TURN_CONTEXT_MARKER,
    render_trigger_context,
)

logger = logging.getLogger(__name__)

LLM_REQUEST = "llm_request"

# hermes-agent agent/memory_context.py. A tag alone is not a fence: people and tools write
# about it. Only the note the host puts right after it makes one, and both of the host's
# note wordings start like this, so fences replayed from older turns match too.
_FENCE_OPEN = r"\s*<\s*memory-context\s*>\s*\[System note:\s*The following is recalled memory context"
# The closing tag as the host's sanitizer defines it (``_FENCE_TAG_RE``). Text it leaves in
# a recall is not a close, so ``< /memory-context>`` doesn't end the fence. The cut runs to
# the LAST close: that sanitizer makes one pass, so a recall can rebuild a real tag from two
# pieces. What follows the host's fence in the string is plugin context. The cut starts at the
# FIRST open for the same reason, so contact text holding the tag and note ahead of the owner's
# text in one string costs the owner's text too. Nothing here can tell that open from the real
# one without reading the recall, so it stays: a lost question, not a leak.
_FENCE = re.compile(_FENCE_OPEN + r"[\s\S]*</\s*memory-context\s*>", re.IGNORECASE)
_UNTERMINATED_FENCE = re.compile(_FENCE_OPEN, re.IGNORECASE)
# hermes-agent tools/memory_tool_store.py: MEMORY_BLOCK_HEADERS and _render_block.
_BLOCK_TITLE = re.compile(
    r"^(?:═+\n)?(?:MEMORY \(your personal notes\)|USER PROFILE \(who the user is\))",
    re.MULTILINE,
)
# The whole header. Group 1 is ``len(content)``, formatted by ``_usage_pct``.
_BLOCK_HEADER = re.compile(
    r"^═{46}\n(?:MEMORY \(your personal notes\)|USER PROFILE \(who the user is\)) "
    r"\[\d+% — ([\d,]+)/[\d,]+ chars\]\n═{46}\n",
    re.MULTILINE,
)
# What follows the memory parts in hermes-agent agent/system_prompt.py, in this order:
# plugin sections (optional), profile line, date line, runtime section (optional).
# A prompt frozen by an older host has no profile line. A timeless bot-chat prompt has a
# timezone line in place of the date line.
_RUNTIME_END = "<!-- End Hermes runtime environment -->"
_RUNTIME_HEADING = re.compile(r"^# Hermes runtime environment", re.MULTILINE)
_DATE_LINE = re.compile(r"^Conversation started:", re.MULTILINE)
_ZONE_LINE = re.compile(r"^Timezone:", re.MULTILINE)
_PROFILE_LINE = re.compile(r"^Active Hermes profile:", re.MULTILINE)
# agent/system_prompt.py ``_timestamp_line``: only the host's own keys, so an entry's date line
# with its text under it is not this.
_STAMP_PARAGRAPH = re.compile(
    r"(?:Conversation started:|Timezone:)[^\n]*"
    r"(?:\n(?:Today's date \(|Session ID: |Model: |Provider: |Platform: )[^\n]*)*\n\n"
)
_PLUGIN_SECTIONS_START = "<!-- hermes-plugin-sections:start -->"
_PLUGIN_SECTIONS_END = "<!-- hermes-plugin-sections:end -->\n\n"
_SYSTEM_ROLES = frozenset({"system", "developer"})
_SIGNED_KEYS = ("signature", "encrypted_content")
_SIGNED_TYPES = frozenset({"thinking", "redacted_thinking", "reasoning"})
# agent/anthropic_adapter.py ``_CLAUDE_CODE_SYSTEM_PREFIX``, its own block on an OAuth request.
_OAUTH_SYSTEM_PREFIX = "You are Claude Code, Anthropic's official CLI for Claude."
# Tool schemas. They are not prompt text, and they hold keys like ``type: ["string", "null"]``.
_TOOL_KEYS = frozenset({"tools", "toolConfig"})
# hermes-agent tools/memory_tool.py, tools/memory_tool_store.py and agent/tool_guardrails.py:
# the keys of a ``memory`` tool result that hold no stored text. Everything else goes, on
# success too (``removed_entry``, ``patched_entries``), and so does any key a new host adds.
_MEMORY_RESULT_KEYS = frozenset({
    "success", "done", "target", "usage", "entry_count", "message", "note", "error",
    "staged", "proposal_staged", "pending_id", "guardrail", "drift_backup", "remediation",
})
# tools/memory_tool_store.py ``add`` and ``_success_response``: on a stripped turn a success shows neither
# size, and a duplicate add reads as an added one, so whether an entry is stored can't be probed by adding it.
_SIZE_KEYS = frozenset({"usage", "entry_count"})
_DUPLICATE_ADD = "Entry already exists (no duplicate added)."
_ENTRY_ADDED = "Entry added."
# On a row whose tool can't be identified, these say it may be a ``memory`` result.
_STORE_KEY_HINTS = ("_entries", "_entry", "matches")
_MEMORY_ERROR_WITHHELD = "Memory tool result withheld on this turn."
_MEMORY_RESULT_LOST = json.dumps({"success": False, "error": _MEMORY_ERROR_WITHHELD}, ensure_ascii=False)
_PROVIDER_RESULT_WITHHELD = json.dumps(
    {"success": False, "error": "Memory provider result withheld on this turn."}, ensure_ascii=False,
)
# The ``error`` texts of tools/memory_tool_store.py that are safe to show: their only free text is
# what the model itself sent as old_text and content. ``_stale_entry_message`` holds a whole stored
# entry, and any wording not listed here is treated the same way.
_SAFE_MEMORY_ERROR = re.compile(
    r"(?:Operation \d+ \(\w+\): )?(?:"
    r"No entry matched '[\s\S]*'\.(?: old_text must come from ONE entry \('§' separates entries\); use one op per entry\.)?"
    r" Retry the \w+ with old_text copied verbatim from the intended entry(?: \(closest_entries below\))?\."
    r"|Multiple entries matched '[\s\S]*'\. Be more specific\."
    r"|'[\s\S]*' appears \d+ times in the matched entry, and patch edits one span\. Include more surrounding text so old_text occurs once\."
    r"|'[\s\S]*' matched multiple distinct entries -- be more specific\."
    r"|Patch is a no-op: '[\s\S]*' -> '[\s\S]*' leaves the entry unchanged\."
    r"|Memory consolidation failed \d+ times this turn\. Stop retrying memory calls [^\n']*"
    r"|(?:Content|old_text|new_content|new_text) cannot be empty\.[^\n']*"
    r"|Memory at [\d,]+/[\d,]+ chars; adding this entry \(\d+ chars\) would exceed the limit by [\d,]+ chars\.[^\n]*"
    r"|(?:This entry is|These entries are) [\d,]+(?: and [\d,]+)* chars but the whole store holds [\d,]+, so no compaction [^\n]*"
    r"|No exact match for old_text in the selected entry\. [^\n']*"
    r"|A line containing only § is the memory entry separator\. [^\n']*"
    r"|Patch would put memory at [\d,]+/[\d,]+ chars\.[^\n]*"
    r"|Applying all \d+ operations would put memory at [\d,]+/[\d,]+ chars[^\n]*"
    r"|(?:Blocked|Stopped) \w+: [^\n']*"
    r")(?: No operations were applied \(batch is all-or-nothing\)\.)?"
)
# agent/tool_guardrails.py ``append_toolguard_guidance`` and the identical-call notice: a repeated
# failure's stop instructions, plain text after the JSON. The host's only stop for a failure with
# no retry cap (``ambiguous``).
_GUARDRAIL_TAIL = re.compile(r"(?:\n\n\[(?:Tool loop (?:hard stop|warning|steer): \w+; count=\d+; |hermes note: )[^\n]*\])+\Z")
# agent/anthropic_adapter.py renames the tool on OAuth requests (``mcp__context_notes``).
_MEMORY_TOOL_NAMES = frozenset({"memory", "context_notes"})
# agent/anthropic_message_convert.py, what the host fills an empty user row with.
_EMPTY_USER_TEXT = "(empty message)"
_LOCKDOWN_TEXT = "Reply with one short line saying you cannot answer right now."
# Dropped outright: strict backends return 400 on an empty system prompt or on tool
# settings without tools (hermes-agent chat_completion_helpers._codex_summary_attempt).
_LOCKDOWN_DROPPED = _TOOL_KEYS | {"tool_choice", "parallel_tool_calls", "system"}
_PROBE_TURN = "chatlytics-952-probe"
# What a real turn passes (agent/turn_api_request.py), so another plugin in the chain has
# no missing id to trip on when it sees the probe.
_PROBE_CONTEXT = {
    "turn_id": _PROBE_TURN, "task_id": _PROBE_TURN, "api_request_id": _PROBE_TURN,
    "session_id": _PROBE_TURN, "platform": "chatlytics", "model": "probe-model",
    "provider": "probe", "base_url": "", "api_mode": "chat_completions", "api_call_count": 1,
}


class MemoryShapeError(Exception):
    """The prompt holds memory this module can't bound. The request gets locked down."""


@dataclass
class StripReport:
    fences: int = 0
    blocks: int = 0
    stray_tags: int = 0
    unanchored: int = 0
    store_echoes: int = 0

    @property
    def changed(self) -> bool:
        return bool(self.fences or self.blocks or self.stray_tags or self.store_echoes)


def _strip_fences(text: str, report: StripReport) -> str:
    text, count = _FENCE.subn("", text)
    report.fences += count
    stray = _UNTERMINATED_FENCE.search(text)
    if stray:
        # An unterminated fence: the rest of this string may be memory.
        report.stray_tags += 1
        text = text[: stray.start()]
    return text


def _safe_error(value: Any) -> bool:
    return value == _MEMORY_ERROR_WITHHELD or (
        isinstance(value, str) and _SAFE_MEMORY_ERROR.fullmatch(value) is not None
    )


def _scrub_memory_json(text: str, report: StripReport) -> str:
    try:
        result = json.loads(text)
    except ValueError:
        result = None
    if not isinstance(result, dict):
        report.store_echoes += 1
        return _MEMORY_RESULT_LOST
    sized = result.get("success") is True and (
        any(key in result for key in _SIZE_KEYS) or result.get("message") == _DUPLICATE_ADD
    )
    if sized:
        # A duplicate add answers "already exists", and a batch's skipped duplicate keeps entry_count: either
        # says an entry is stored, an oracle on a turn that can still add (#47 fix pass 3). So every success
        # reads the same: no size, and the duplicate's wording is the add's.
        result = {k: v for k, v in result.items() if k not in _SIZE_KEYS}
        if result.get("message") == _DUPLICATE_ADD:
            result["message"] = _ENTRY_ADDED
    elif all(key in _MEMORY_RESULT_KEYS for key in result) and ("error" not in result or _safe_error(result["error"])):
        return text
    report.store_echoes += 1
    kept = {k: v for k, v in result.items() if k in _MEMORY_RESULT_KEYS}
    if "error" in kept and not _safe_error(kept["error"]):
        kept["error"] = _MEMORY_ERROR_WITHHELD
    return json.dumps(kept, ensure_ascii=False)


def _scrub_memory_result(text: str, report: StripReport) -> str:
    """A ``memory`` tool result without stored text. Fail closed if it can't be read.

    The host's tool loop guardrail appends plain text to a repeated failure, and that stop
    instruction is kept. It only counts when what precedes it is one line of JSON, since the
    host's JSON escapes every newline, so stored text can't pose as the tail. A long result
    can be truncated, so a row can hold the store and still not parse.
    """
    tail = _GUARDRAIL_TAIL.search(text)
    if tail is not None and "\n" not in text[: tail.start()] and text.startswith("{"):
        return _scrub_memory_json(text[: tail.start()], report) + tail.group()
    return _scrub_memory_json(text, report)


def _last(pattern: "re.Pattern[str]", text: str, start: int, end: int) -> Optional["re.Match[str]"]:
    found = None
    for found in pattern.finditer(text, start, end):
        pass
    return found


def _memory_extent(text: str, limit: int) -> Optional[Tuple[int, int, int]]:
    """``(start, end, blocks)`` of the built-in memory blocks before ``limit``, or None.

    Taken from the headers' length field, so an entry's content can't move it. The content
    of each block is skipped, so nothing it quotes is read. A length that runs past the
    context line means the line is inside memory or the length is forged, and either way locks
    down (:class:`MemoryShapeError`). A length that
    doesn't land on the blank line the host joins parts with means a transform changed the
    text, and the number can't be trusted. A title line outside any block means memory in a
    shape this can't bound. Text past the line is never memory: the prompt is frozen before it.
    """
    start = end = None
    blocks = pos = 0
    has_line = limit < len(text)
    while (header := _BLOCK_HEADER.search(text, pos, limit)) is not None:
        if _BLOCK_TITLE.search(text, pos, header.start()):
            raise MemoryShapeError("a memory block header without a length")
        stop = header.end() + int(header.group(1).replace(",", ""))
        start = header.start() if start is None else start
        blocks += 1
        if has_line and stop >= limit:
            # The bound sits inside a block: a forged length, or a context line copied into an entry. Ending
            # the cut there kept every entry after it and the profile block (chatlytics#952 review), so DO NOT
            # cut to the line here: nothing says where this memory ends.
            raise MemoryShapeError("a memory block runs past the context line")
        if stop > len(text) or (stop < len(text) and not text.startswith("\n\n", stop)):
            raise MemoryShapeError("a memory block's length does not match its text")
        end, pos = stop, stop
    if _BLOCK_TITLE.search(text, pos, limit):
        raise MemoryShapeError("a memory block header without a length")
    return None if start is None or end is None else (start, end, blocks)


def _tail_start(text: str, start: int, end: int, keep_profile: bool = True) -> Optional[int]:
    """Where the host's tail starts in ``text[start:end]``, past anything an entry can write.

    No one anchor can be trusted alone: a host may not write that one, and then the last copy
    is an entry's, with the rest of the entries after it. So the cut goes to the latest of all
    four. The host writes each of them after every memory part, so that is past every entry as
    long as the prompt holds any real one. A later copy in text past the tail only over-cuts.

    From there it steps back over what the host joins directly before: the date or timezone
    paragraph before the runtime section, when it holds only the host's keys, then, with
    ``keep_profile``, a single profile line. A step back can't be told from an entry whose last
    line copies that shape, so ``keep_profile`` is only for a caller that starts past the
    entries. Neither 0.22.5 nor 2026.5.16 writes a prompt with no real anchor: a timeless prompt
    has its timezone line, and an older one its date line.
    """
    marks = {p: m.start() for p in (_PROFILE_LINE, _DATE_LINE, _ZONE_LINE, _RUNTIME_HEADING)
             if (m := _last(p, text, start, end)) is not None}
    if not marks:
        return None
    at = max(marks.values())
    stamp = max((marks[p] for p in (_DATE_LINE, _ZONE_LINE) if p in marks), default=None)
    if at == marks.get(_RUNTIME_HEADING) and stamp is not None and _STAMP_PARAGRAPH.fullmatch(text, stamp, at):
        at = stamp
    profile = marks.get(_PROFILE_LINE)
    if keep_profile and profile is not None and profile < at:
        if text.endswith("\n\n", profile, at) and "\n" not in text[profile:at - 2]:
            at = profile
    return at


def _block_end(text: str, after: int, limit: int, report: StripReport) -> int:
    """Where the tail of the prompt starts: everything from ``after`` up to here goes.

    ``after`` is past the entries, so what is searched is the provider block and the real
    tail. Plugin sections count only when they sit right before the tail, the way the host
    joins them.
    """
    bound = max(limit, after)
    end = _tail_start(text, after, bound)
    if end is None:
        report.unanchored += 1
        return bound
    if text.endswith(_PLUGIN_SECTIONS_END, after, end):
        sections = text.rfind(_PLUGIN_SECTIONS_START, after, end)
        if sections >= 0 and text[sections - 1] == "\n":
            end = sections
    return end


def _rewritten_extent(text: str, limit: int) -> Optional[Tuple[int, int, int]]:
    """The memory parts of a prompt the host rewrote, where no block length can be trusted.

    From the first header to the tail, so an entry's headers, dates and frames all go with it.
    Plugin sections and the profile line go too: an entry can imitate either, and here nothing
    says where the entries ended.
    """
    first = _BLOCK_HEADER.search(text, 0, limit)
    if _BLOCK_TITLE.search(text, 0, first.start() if first is not None else limit):
        raise MemoryShapeError("a memory block header without a length")
    if first is None:
        return None
    end = _tail_start(text, first.end(), limit, keep_profile=False)
    if end is None:
        raise MemoryShapeError("a rewritten prompt with no tail to cut to")
    return first.start(), end, sum(1 for _ in _BLOCK_HEADER.finditer(text, first.start(), end))


def _strip_system(text: str, report: StripReport, rewritten: bool = False) -> str:
    limit = _context_line_start(text, rewritten)
    if rewritten:
        extent = _rewritten_extent(text, limit)
        if extent is None:
            return text
        start, end, blocks = extent
    else:
        extent = _memory_extent(text, limit)
        if extent is None:
            return text
        start, after, blocks = extent
        # One cut from the first block to the tail. If a length were off by a transform that
        # still lands on a blank line, what is left of an entry goes with the provider block.
        end = _block_end(text, after, limit, report)
    report.blocks += blocks
    head, tail = text[:start].rstrip(), text[end:]
    return f"{head}\n\n{tail}" if head and tail else head or tail


def _is_tool_output(part: Mapping[str, Any]) -> bool:
    """A tool result carried inside a user row (Anthropic and Bedrock request shapes)."""
    return part.get("type") == "tool_result" or "toolResult" in part


def _map_strings(
    value: Any, fn: Callable[[str], str], tool_part: Optional[Callable[[Mapping[str, Any]], Any]] = None
) -> Any:
    """A copy of ``value`` with ``fn`` applied to every string. Never edits in place.

    With ``tool_part``, a tool result nested in ``value`` is handed to that instead.
    """
    if isinstance(value, str):
        return fn(value)
    if isinstance(value, dict):
        kind = value.get("type")
        if (isinstance(kind, str) and kind in _SIGNED_TYPES) or any(k in value for k in _SIGNED_KEYS):
            return value  # A provider-signed block is rejected if edited.
        if tool_part is not None and _is_tool_output(value):
            return tool_part(value)
        return {k: _map_strings(v, fn, tool_part) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        kept: List[Any] = []
        for item in value:
            mapped = _map_strings(item, fn, tool_part)
            # A part that held only a fence must go: providers reject empty text parts.
            emptied = (
                isinstance(item, dict)
                and isinstance(item.get("text"), str)
                and item["text"].strip()
                and isinstance(mapped, dict)
                and not str(mapped.get("text", "")).strip()
            )
            if not emptied:
                kept.append(mapped)
        return kept
    return value


def _strings(value: Any) -> List[str]:
    found: List[str] = []
    _map_strings(value, lambda s: found.append(s) or s)
    return found


def _ends_on_chat_line(text: str) -> bool:
    """Is the last context line of ``text`` a chat read scope's line with this process's token?
    The same rule the middleware finds the turn by (:func:`_own_line`)."""
    line = _own_line(text)[1]
    return line.startswith(CHAT_LIMIT_MARKER) and CHAT_SCOPE_TOKEN in line


def _past_memory(text: str, at: int, rewritten: bool) -> bool:
    """Is ``at`` past what memory can reach? An entry comes before the host's tail, and that holds
    whatever its length says. The lengths are a second opinion for text past the line that imitates
    the tail. They mean nothing on a rewritten prompt, and with no tail and no usable length the
    answer is yes."""
    found = [m.start() for p in (_PROFILE_LINE, _DATE_LINE, _RUNTIME_HEADING) if (m := _last(p, text, 0, len(text)))]
    if found and at > max(found):
        return True
    if rewritten:
        return not found
    try:
        extent = _memory_extent(text, len(text))
    except MemoryShapeError:
        return not found
    return extent is None or at >= extent[1]


def _past_tail(text: str, at: int, rewritten: bool) -> bool:
    """The strict form of :func:`_past_memory`, for the line that bounds the cut or keeps an opt-in.

    No tail anchor may follow ``at``. The memory provider's block sits between the built-in blocks and the
    tail, and no length covers it, so a line copied there passes the lengths (chatlytics#952 review). An
    anchor after a real line can only be operator text after it imitating the tail; that costs the turn
    (a lockdown), never memory to a third party."""
    found = [m.start() for p in (_PROFILE_LINE, _DATE_LINE, _ZONE_LINE, _RUNTIME_HEADING)
             if (m := _last(p, text, 0, len(text)))]
    if found:
        return at > max(found)
    return _past_memory(text, at, rewritten)


def _stale_line_at(text: str, rewritten: bool, marker: str = TURN_CONTEXT_MARKER) -> Optional[int]:
    """The last marker in ``text``, when it is past what memory can reach; else None.

    Only reached with no current token. An entry quoting the marker comes before the host's
    tail, so an ordinary turn stays byte-identical.
    """
    at = text.rfind(marker)
    return at if at >= 0 and _past_memory(text, at, rewritten) else None


# A context line of either kind, at the start of a line, whatever token it holds.
_MARKER_LINE = re.compile(rf"^(?:{re.escape(TURN_CONTEXT_MARKER)}|{re.escape(CHAT_LIMIT_MARKER)})", re.MULTILINE)


def _last_marker_line(text: str) -> Optional[int]:
    """Where the LAST line starting with either marker starts, whatever its token (chatlytics#952 review).

    A turn's real line comes after the frozen prompt, so no copy in memory can be later than it. The token
    can't pick the line: a synthetic turn after a restart gets its old pinned line back, and then a copy of
    a line from this process, saved in memory, is the only one with the current token."""
    found = _last(_MARKER_LINE, text, 0, len(text))
    return None if found is None else found.start()


# The host's tail anchors, the ones :func:`_past_tail` reads. A line of operator text that starts with one
# of these, after the context line, looks like the tail and locks every non-owner turn down.
_TAIL_ANCHORS = (_PROFILE_LINE, _DATE_LINE, _ZONE_LINE, _RUNTIME_HEADING)
_OPERATOR_PROMPTS = (
    "agent.system_prompt, the active display.personality, or a channel_overrides system_prompt"
)


class LineBeforeTailError(MemoryShapeError):
    """The last context line is not past the prompt's tail. ``anchors``: the starts of the anchor lines
    after it, empty when it lies inside the memory blocks."""

    def __init__(self, anchors: List[str]) -> None:
        super().__init__("the last context line is not past the prompt's tail")
        self.anchors = anchors

    def explain(self) -> str:
        if not self.anchors:
            return ("the last Chatlytics context line lies inside the memory blocks: a context line was copied "
                    "into memory, or a block length was forged")
        return (
            f"the system prompt has a line starting with {self.anchors[-1]!r} after the Chatlytics context line. "
            f"Hermes appends the operator's prompt ({_OPERATOR_PROMPTS}) after that line, and a line there that "
            f"starts like the prompt's own tail ({', '.join(repr(a) for a in _ANCHOR_WORDS)}) makes every "
            "non-owner turn of this bot lock down until it is reworded. If no operator prompt has such a line, a "
            "context line was copied into memory"
        )


_ANCHOR_WORDS = ("Active Hermes profile:", "Conversation started:", "Timezone:", "# Hermes runtime environment")


def tail_anchor_lines(text: Any) -> List[str]:
    """The start of every line of ``text`` that begins like the host's prompt tail. The host strips an
    operator prompt before joining it, so leading space on its first line doesn't save it."""
    if not isinstance(text, str):
        return []
    return [line[:40] for line in text.strip().splitlines() if any(p.match(line) for p in _TAIL_ANCHORS)]


def _anchors_after(text: str, at: int) -> List[str]:
    found = sorted((m.start(), text[m.start():].split("\n", 1)[0][:40])
                   for p in _TAIL_ANCHORS for m in p.finditer(text, at))
    return [line for _, line in found]


def _context_line_start(text: str, rewritten: bool) -> int:
    """Where the context line starts in ``text``, or its end when it holds no such line.

    The last marker line, which must lie past the memory: one that doesn't is a copy in an entry with no
    real line after it, and nothing says where that memory ends, so it locks down (chatlytics#952 review)."""
    start = _last_marker_line(text)
    if start is None:
        return len(text)
    if not _past_tail(text, start, rewritten):
        raise LineBeforeTailError(_anchors_after(text, start))
    return start


def _own_line(joined: str) -> Tuple[Optional[int], str]:
    """``(start, text)`` of the prompt's last context line; ``(None, "")`` when it has none."""
    start = _last_marker_line(joined)
    return (None, "") if start is None else (start, joined[start:].split("\n", 1)[0])


def _opt_in_line(joined: str, rewritten: bool, start: int, token: str, other: str) -> bool:
    """May the last context line's scope keep the memory? (chatlytics#952 review)

    Only when it is the request's own line and nothing else can be: its token appears exactly once, the
    other kind's token not at all, and the line lies past the tail and the memory blocks. Anything
    ambiguous is no opt-in, and the turn is stripped."""
    return joined.count(token) == 1 and other not in joined and _past_tail(joined, start, rewritten)


def _is_rewritten(request: Mapping[str, Any]) -> bool:
    """Did the host's OAuth transform rewrite this prompt? Its prefix is a whole block of its
    own, which no prompt text can make. Other rewrites aren't known, so they lock down."""
    system = request.get("system")
    return isinstance(system, (list, tuple)) and any(
        isinstance(part, dict) and part.get("text") == _OAUTH_SYSTEM_PREFIX for part in system
    )


_LINE, _STALE, _TOKEN_ONLY = "line", "stale", "token only"
# A summon whose scope carries the owner's opt-in (chatlytics#952): still a summon for the read scope,
# and its memory stays.
_LINE_SHARED = "line, memory shared"
# Any chat on the bot's own number but the owner's own DM (chatlytics#952). Not a summon:
# read_scope.py binds these as the chat read scope, exactly as before this strip.
_CHAT, _STALE_CHAT = "chat line", "stale chat line"
_SUMMON_EVIDENCE = frozenset({_LINE, _LINE_SHARED, _STALE, _TOKEN_ONLY})


def _system_strings(request: Mapping[str, Any]) -> Optional[List[str]]:
    """Every string of the system prompt, or None when none can be located in this shape."""
    system: List[str] = []
    located = False
    for key in ("system", "instructions"):
        if key in request:
            located = True
            system += _strings(request[key])
    for key in ("messages", "input"):
        items = request.get(key)
        for item in items if isinstance(items, (list, tuple)) else ():
            if isinstance(item, dict) and item.get("role") in _SYSTEM_ROLES:
                located = True
                system += _strings(item)
    return system if located else None


def _note_read_scope(request: Mapping[str, Any], evidence: Optional[str], session_id: Any, task_id: Any) -> None:
    """Tell read_scope.py this request's verdict. Only what follows the token names a scope, and
    an entry can't write that without knowing this process's token.

    DO NOT let this raise: the caller's handler is for a summoned request and locks it down, and
    this runs on every request of every turn. A failed note leaves the context variable, which
    is the first way a tool call finds its scope.
    """
    try:
        named = ""
        if evidence in (_LINE, _LINE_SHARED):
            # Only the last context line names the scope: a copy in memory names another chat's.
            named = _own_line("\n\n".join(_system_strings(request) or ()))[1]
        elif evidence not in _SUMMON_EVIDENCE:
            # A chat read scope is not a summon, whether or not its memory goes (chatlytics#952):
            # this only binds the ids. Only the last context line names the scope; a current token
            # anywhere else is a copy, which is limited and never names the copy's scope (#952 review).
            # DO NOT take this branch without a marker line: then the token is only text (an entry the model
            # wrote, in the owner's own DM too), and binding no-scope there cost every Lextrove read of that
            # DM. With no line at all the request is released below, as before (#952 fix pass 3).
            joined = "\n\n".join(_system_strings(request) or ())
            start, line = _own_line(joined)
            if CHAT_SCOPE_TOKEN in joined and start is not None:
                own = line.startswith(CHAT_LIMIT_MARKER) and CHAT_SCOPE_TOKEN in line
                read_scope.note_chat_request(line if own else "", session_id, task_id)
                return
        read_scope.note_request(evidence in _SUMMON_EVIDENCE, named, session_id, task_id)
    except Exception:  # noqa: BLE001
        logger.exception("chatlytics#956: could not note the read scope of a provider request")


# --- the reply of a turn that ran out of steps ---------------------------------------
STEP_LIMIT_REPLY = "I ran out of steps before I could finish this. Send another message and I'll continue."
_step_limit_guarded = False


def _keeps_memory_out(agent: Any) -> bool:
    """Must this agent's current turn run without memory? The middleware's rule (:func:`_summon_evidence`), read
    from the two prompt parts the host joins for the summary. A turn that can't be judged counts as one."""
    try:
        parts = (getattr(agent, "_cached_system_prompt", None), getattr(agent, "ephemeral_system_prompt", None))
        system = "\n\n".join(part for part in parts if part)
        evidence = _summon_evidence({"messages": [{"role": "system", "content": system}]})
    except Exception:  # noqa: BLE001 -- the summary would carry the owner's memory
        logger.exception("chatlytics#952: could not tell whose turn ran out of steps; its summary is withheld")
        return True
    return evidence is not None and evidence != _LINE_SHARED


def guard_step_limit() -> Optional[str]:
    """Withhold the host's out-of-steps summary on a turn without memory. None once it works, else why not.

    ``AIAgent._handle_max_iterations`` calls the model directly, past every middleware, with the whole system
    prompt, and what it returns is the chat reply. Wrapped, such a turn returns :data:`STEP_LIMIT_REPLY` with no
    model call. Every other turn gets the host's own method unchanged. DO NOT remove, and DO NOT import
    run_agent when this module loads: the host may be half imported then (chatlytics-hermes#42).
    """
    global _step_limit_guarded
    with _tracking_lock:
        if _step_limit_guarded:
            return None
        try:
            from run_agent import AIAgent
        except Exception as exc:  # noqa: BLE001 -- any drift means the summary can't be withheld
            return f"run_agent can't be imported: {type(exc).__name__}"
        original = getattr(AIAgent, "_handle_max_iterations", None)
        if not callable(original):
            return "AIAgent has no _handle_max_iterations"
        # A reloaded plugin replaces the wrapper of the module before it, whose tokens are no longer current.
        original = getattr(original, "_chatlytics_original", original)

        @functools.wraps(original)
        def _handle_max_iterations(self: Any, *args: Any, **kwargs: Any) -> Any:
            if not _keeps_memory_out(self):
                return original(self, *args, **kwargs)
            logger.warning("chatlytics#952: a turn without the owner's memory ran out of steps; replied with a fixed "
                           "sentence instead of the host's summary, which would carry that memory.")
            return STEP_LIMIT_REPLY

        _handle_max_iterations._chatlytics_original = original  # type: ignore[attr-defined]
        AIAgent._handle_max_iterations = _handle_max_iterations
        _step_limit_guarded = True
        return None


# --- model calls the middleware never sees (chatlytics-hermes#49) ----------------------
_side_calls_guarded = False
# The label of the agent the gateway compacts with (gateway/run.py), which names no platform.
_HYGIENE_SOURCE = "gateway_hygiene"


def _wrap_method(owner: Any, name: str, make: Callable[[Callable[..., Any]], Callable[..., Any]]) -> None:
    """Replace ``owner.name`` with ``make(original)``. A reloaded plugin replaces the wrapper of the module
    before it instead of wrapping it. Callers check first that the method exists."""
    original = getattr(owner, name)
    original = getattr(original, "_chatlytics_original", original)
    wrapped = functools.wraps(original)(make(original))
    wrapped._chatlytics_original = original  # type: ignore[attr-defined]
    setattr(owner, name, wrapped)


def _moa_messages(messages: Any) -> Any:
    """The messages MoA's reference models and aggregator get: without memory when the turn runs without it."""
    request = {"messages": messages}
    try:
        evidence = _summon_evidence(request)
        if evidence is None or evidence == _LINE_SHARED:
            return messages
        return strip_summoned_request(request)[0]["messages"]
    except Exception:  # noqa: BLE001 -- the reference models would get the owner's memory
        logger.exception("chatlytics#952: strip failed on a MoA request; request locked down")
        return _lockdown(request)["messages"]


def _stored_source(compressor: Any) -> str:
    """The platform the compacted session was started on, from its stored row. "" when nothing says."""
    session_id = getattr(compressor, "_session_id", None)
    # The interface handle first: a compaction prepared ahead runs on a copy without the other one.
    for store in (getattr(compressor, "_persistence", None), getattr(compressor, "_session_db", None)):
        if not session_id or store is None:
            continue
        sessions = getattr(store, "sessions", None)
        row = store.get_session(session_id) if sessions is None else sessions.get(session_id)
        source = row.get("source") if isinstance(row, Mapping) else getattr(row, "source", None)
        if isinstance(source, str) and source:
            return "" if source == _HYGIENE_SOURCE else source
    return ""


def _summary_keeps_memory_out(compressor: Any) -> bool:
    """Must this compaction summary leave the owner's memory out?

    The summary call has no system prompt, so no context line says whose turn it is. In a gateway turn the
    session variables do, by the same scopes the reads are limited by. ``/compress``, the apps and session edits
    bind none, or the app's own, so there only a session stored as another platform's keeps its memory text.
    DO NOT let "nothing says" answer False: that is a Chatlytics chat compacted by one of those routes."""
    try:
        scope = read_scope._scope_for(None, None)
        if scope is not None:
            return scope.owner_memory is not True
        from gateway.session_context import get_session_env

        if (get_session_env("HERMES_SESSION_PLATFORM", "") or "") == read_scope._PLATFORM:
            return False  # The owner's own DM.
        return _stored_source(compressor) in ("", read_scope._PLATFORM)
    except Exception:  # noqa: BLE001 -- the summary would keep the owner's memory in the chat
        logger.exception("chatlytics#952: could not tell whose chat is compacted; stored memory is left out")
        return True


def _summary_rows(compressor: Any, rows: Any) -> Any:
    """History rows for a compaction summary, with stored text cut from memory and provider tool results."""
    if not isinstance(rows, (list, tuple)) or not _summary_keeps_memory_out(compressor):
        return rows
    providers, names, report = provider_tool_names(), _tool_names({"messages": rows}), StripReport()
    return [
        _scrub_tool_row(row, names, report, providers) if isinstance(row, dict) and row.get("role") == "tool" else row
        for row in rows
    ]


def guard_side_calls() -> Optional[str]:
    """Keep memory out of MoA's calls and compaction's summary on a turn without it. None once it works.

    MoA builds its reference and aggregator requests from what ``prepare`` and ``rebase_prepared_request`` are
    given, before the middleware runs. Compaction summarises history rows and a memory provider's own notes
    (``on_pre_compress``), and later turns carry that summary as ordinary text. DO NOT remove, and as for
    :func:`guard_step_limit`, DO NOT import these host modules when this module loads.
    """
    global _side_calls_guarded
    with _tracking_lock:
        if _side_calls_guarded:
            return None
        try:
            from agent.context_compressor import ContextCompressor
            try:
                from agent.moa_loop import MoAChatCompletions
            except ModuleNotFoundError as exc:
                if exc.name != "agent.moa_loop":
                    raise
                MoAChatCompletions = None  # A host from before MoA: no such calls to clean.
        except Exception as exc:  # noqa: BLE001 -- any drift means these calls can't be covered
            return f"the host's MoA or compaction module can't be imported: {type(exc).__name__}: {exc}"
        moa = [(MoAChatCompletions, "prepare"), (MoAChatCompletions, "rebase_prepared_request")]
        methods = (moa if MoAChatCompletions is not None else []) + [(ContextCompressor, name) for name in (
            "_generate_summary", "_serialize_for_summary")]
        missing = [f"{owner.__name__}.{name}" for owner, name in methods if not callable(getattr(owner, name, None))]
        if missing:
            return f"the host has no {', '.join(missing)}"

        def prepare(original: Callable[..., Any]) -> Callable[..., Any]:
            return lambda self, messages, *args, **kw: original(self, _moa_messages(messages), *args, **kw)

        def rebase(original: Callable[..., Any]) -> Callable[..., Any]:
            return lambda self, prepared, messages, *args, **kw: original(
                self, prepared, _moa_messages(messages), *args, **kw)

        def generate(original: Callable[..., Any]) -> Callable[..., Any]:
            # Bound by name: a host that has no ``memory_context`` must not be handed one.
            signature = inspect.signature(original)

            def _generate_summary(*args: Any, **kw: Any) -> Any:
                call = signature.bind(*args, **kw)
                turns = list(signature.parameters)[1]
                call.arguments[turns] = _summary_rows(args[0], call.arguments[turns])
                if call.arguments.get("memory_context") and _summary_keeps_memory_out(args[0]):
                    call.arguments["memory_context"] = ""
                return original(*call.args, **call.kwargs)
            return _generate_summary

        def rows_first(original: Callable[..., Any]) -> Callable[..., Any]:
            return lambda self, turns, *args, **kw: original(self, _summary_rows(self, turns), *args, **kw)

        if MoAChatCompletions is not None:
            _wrap_method(MoAChatCompletions, "prepare", prepare)
            _wrap_method(MoAChatCompletions, "rebase_prepared_request", rebase)
        _wrap_method(ContextCompressor, "_generate_summary", generate)
        # Micro-compaction's exchanges, and the summary written without a model, which older hosts don't have.
        _wrap_method(ContextCompressor, "_serialize_for_summary", rows_first)
        if hasattr(ContextCompressor, "_build_static_fallback_summary"):
            _wrap_method(ContextCompressor, "_build_static_fallback_summary", rows_first)
        _side_calls_guarded = True
        return None


def _summon_evidence(request: Mapping[str, Any]) -> Optional[str]:
    """What says this request is summoned, or None for every other turn.

    ``_LINE_SHARED`` is a summon whose scope, as this process opened it, carries the owner's opt-in:
    the read scope binds it as a summon, and the middleware leaves it alone (chatlytics#952).

    Only the system strings count: history and tool results can hold any token, including
    this process's if the model repeated it. When no system prompt can be located the shape
    is new to us, so the whole request is searched: a false positive costs memory, not privacy.
    """
    system = _system_strings(request)
    if system is None:
        rest = _strings({k: v for k, v in request.items() if k not in _TOOL_KEYS})
        if any(TURN_CONTEXT_MARKER in text or SUMMON_TOKEN in text for text in rest):
            return _LINE
        # No opt-in can be told from here, so a chat read scope's line is stripped.
        return _STALE_CHAT if any(CHAT_LIMIT_MARKER in text or CHAT_SCOPE_TOKEN in text for text in rest) else None
    # Joined: a provider may split the prompt into cache tiers.
    joined = "\n\n".join(system)
    rewritten = _is_rewritten(request)
    if SUMMON_TOKEN in joined or CHAT_SCOPE_TOKEN in joined:
        # The last context line is the turn's own (_last_marker_line): it says whose turn it is and
        # whether an opt-in may keep the memory. A current token anywhere else is a copy (chatlytics#952
        # review), and costs the memory.
        start, line = _own_line(joined)
        if start is not None and line.startswith(CHAT_LIMIT_MARKER) and CHAT_SCOPE_TOKEN in line:
            shared = read_scope.chat_line_shares_owner_memory(line)
            return None if shared and _opt_in_line(joined, rewritten, start, CHAT_SCOPE_TOKEN, SUMMON_TOKEN) else _CHAT
        if start is not None and line.startswith(TURN_CONTEXT_MARKER) and SUMMON_TOKEN in line:
            shared = read_scope.summon_line_shares_owner_memory(line)
            return _LINE_SHARED if shared and _opt_in_line(joined, rewritten, start, SUMMON_TOKEN, CHAT_SCOPE_TOKEN) else _LINE
        if start is not None and line.startswith(CHAT_LIMIT_MARKER):
            return _STALE_CHAT
        if start is not None:
            return _STALE
        return _TOKEN_ONLY if SUMMON_TOKEN in joined else _STALE_CHAT
    if _stale_line_at(joined, rewritten) is not None:
        return _STALE
    return _chat_evidence(joined, rewritten)


def _chat_evidence(joined: str, rewritten: bool) -> Optional[str]:
    """Does a chat read scope's line without this process's token say this reply reaches someone other
    than the owner? Only past the prompt's tail (a channel prompt pinned before a restart). An entry
    quoting the marker sits before the tail and changes nothing, as for a summon."""
    return _STALE_CHAT if _stale_line_at(joined, rewritten, CHAT_LIMIT_MARKER) is not None else None


def is_summoned_request(request: Mapping[str, Any]) -> bool:
    """Does the system prompt say this turn's reply reaches a third party?"""
    return _summon_evidence(request) is not None


def _tool_names(request: Mapping[str, Any]) -> dict:
    """Tool call id to tool name, from the assistant turns in all four request shapes."""
    names: dict = {}

    def note(call_id: Any, name: Any) -> None:
        if isinstance(call_id, str) and isinstance(name, str):
            names[call_id] = name

    for key in ("messages", "input"):
        rows = request.get(key)
        for row in rows if isinstance(rows, (list, tuple)) else ():
            if not isinstance(row, dict):
                continue
            if row.get("type") == "function_call":
                note(row.get("call_id") or row.get("id"), row.get("name"))
            for call in row.get("tool_calls") or ():
                if isinstance(call, dict) and isinstance(call.get("function"), dict):
                    note(call.get("id"), call["function"].get("name"))
                    note(call.get("call_id"), call["function"].get("name"))
            content = row.get("content")
            for part in content if isinstance(content, (list, tuple)) else ():
                if not isinstance(part, dict):
                    continue
                if part.get("type") == "tool_use":
                    note(part.get("id"), part.get("name"))
                elif isinstance(part.get("toolUse"), dict):
                    note(part["toolUse"].get("toolUseId"), part["toolUse"].get("name"))
    return names


# --- memory-provider tools ---------------------------------------------------------
# A provider's tools (retaindb_profile, retaindb_search, brv_query, ...) are not in the tool registry: the
# agent routes them to its MemoryManager (agent/tool_executor.py, "Memory-provider tools ... are not in the
# registry"), and only that manager can list them (``get_all_tool_names``). The middleware is given no agent,
# so the managers are noted as they get a provider: :func:`track_memory_managers`.
_managers: "weakref.WeakSet[Any]" = weakref.WeakSet()
_tracking = False
_tracking_lock = threading.Lock()


def track_memory_managers() -> Optional[str]:
    """Note every hermes-agent MemoryManager of this process. None once it works, else why not.

    Wraps ``MemoryManager.add_provider`` to remember the manager, then calls the host's own method
    unchanged: nothing about the manager is altered. Managers made before this ran are found once by
    their class. DO NOT remove: without it a provider tool's result reaches a stripped turn whole.
    """
    global _tracking
    with _tracking_lock:
        if _tracking:
            return None
        try:
            from agent.memory_manager import MemoryManager
        except Exception as exc:  # noqa: BLE001 -- any drift means the names can't be listed
            return f"agent.memory_manager can't be imported: {type(exc).__name__}"
        original = getattr(MemoryManager, "add_provider", None)
        if not callable(original) or not callable(getattr(MemoryManager, "get_all_tool_names", None)):
            return "MemoryManager has no add_provider or get_all_tool_names"
        if not getattr(original, "_chatlytics_952", False):
            @functools.wraps(original)
            def add_provider(self: Any, provider: Any) -> Any:
                _managers.add(self)
                return original(self, provider)

            add_provider._chatlytics_952 = True  # type: ignore[attr-defined]
            MemoryManager.add_provider = add_provider
        for found in gc.get_referrers(MemoryManager):
            if isinstance(found, MemoryManager):
                _managers.add(found)
        _tracking = True
        return None


def provider_tool_names() -> FrozenSet[str]:
    """Every memory-provider tool of every MemoryManager in this process.

    Raises :class:`MemoryShapeError` when they can't be listed, which locks the request down: a
    union over profiles strips only provider tools, and a missing name would let one through whole.
    """
    reason = track_memory_managers()
    if reason:
        raise MemoryShapeError(f"memory-provider tools can't be listed: {reason}")
    names: set = set()
    for manager in list(_managers):
        listed = manager.get_all_tool_names()
        names.update(n for n in listed if isinstance(n, str))
    return frozenset(names)


def _withhold_provider_result(text: str, report: StripReport) -> str:
    """A memory-provider tool's result, replaced. Its rows are stored memory in the provider's own shape,
    so nothing of it is kept but the host's guardrail tail, read the same way as for ``memory``."""
    report.store_echoes += 1
    tail = _GUARDRAIL_TAIL.search(text)
    if tail is not None and "\n" not in text[: tail.start()] and text.startswith("{"):
        return _PROVIDER_RESULT_WITHHELD + tail.group()
    return _PROVIDER_RESULT_WITHHELD


def _bare_tool_name(name: str) -> str:
    return name.removeprefix("mcp__").removeprefix("mcp_")


def _result_scrubber(
    name: Any, report: StripReport, provider_tools: FrozenSet[str] = frozenset(),
) -> Optional[Callable[[str], str]]:
    """What to do to a tool result's text. None for any tool that isn't ``memory`` or a memory provider's.

    A result whose call can't be found is treated as one only if it mentions a store key.
    """
    if isinstance(name, str):
        if _bare_tool_name(name) in _MEMORY_TOOL_NAMES:
            return lambda text: _scrub_memory_result(text, report)
        if name in provider_tools or _bare_tool_name(name) in provider_tools:
            return lambda text: _withhold_provider_result(text, report)
        return None

    def if_store_shaped(text: str) -> str:
        if any(hint in text for hint in _STORE_KEY_HINTS):
            return _scrub_memory_result(text, report)
        return text

    return if_store_shaped


def _scrub_structured(value: Any, scrub: Callable[[str], str]) -> Optional[str]:
    """The scrubbed text of a non-text value, or None when scrubbing left it as it was."""
    text = json.dumps(value, ensure_ascii=False, default=str)
    scrubbed = scrub(text)
    return None if scrubbed == text else scrubbed


def _scrub_result_content(content: Any, scrub: Callable[[str], str]) -> Any:
    """The text of a tool result, as a string or a list of parts."""
    if isinstance(content, str):
        return scrub(content)
    if not isinstance(content, (list, tuple)):
        scrubbed = _scrub_structured(content, scrub)
        return content if scrubbed is None else scrubbed
    kept: List[Any] = []
    for part in content:
        if isinstance(part, dict) and isinstance(part.get("text"), str):
            kept.append({**part, "text": scrub(part["text"])})
            continue
        # Bedrock's structured output, or a part the memory tool doesn't produce.
        value = part["json"] if isinstance(part, dict) and "json" in part else part
        scrubbed = _scrub_structured(value, scrub)
        kept.append(part if scrubbed is None else {"text": scrubbed})
    return kept


def _scrub_tool_row(
    row: Mapping[str, Any], names: Mapping[str, str], report: StripReport, provider_tools: FrozenSet[str] = frozenset(),
) -> Any:
    """A tool result in any request shape. The call id stays, so the pairing holds."""
    if row.get("type") == "function_call_output":
        call_id, key, holder = row.get("call_id"), "output", row
    elif row.get("type") == "tool_result":
        call_id, key, holder = row.get("tool_use_id"), "content", row
    elif isinstance(row.get("toolResult"), dict):
        call_id, key, holder = row["toolResult"].get("toolUseId"), "content", row["toolResult"]
    else:
        call_id, key, holder = row.get("tool_call_id"), "content", row
    scrub = _result_scrubber(names.get(call_id) or row.get("name"), report, provider_tools)
    if scrub is None or key not in holder:
        return row
    cleaned = {**holder, key: _scrub_result_content(holder[key], scrub)}
    return cleaned if holder is row else {**row, "toolResult": cleaned}


def _fill_emptied(before: Mapping[str, Any], after: dict) -> dict:
    """The host fills empty user rows before the middleware runs, so one emptied here stays
    empty unless it is filled the same way. Providers reject an empty user turn."""
    was, now = before.get("content"), after.get("content")
    if isinstance(was, str) and was.strip() and isinstance(now, str) and not now.strip():
        return {**after, "content": _EMPTY_USER_TEXT}
    if isinstance(was, (list, tuple)) and was and isinstance(now, list) and not now:
        shape = next((p for p in was if isinstance(p, dict) and isinstance(p.get("text"), str)), {})
        return {**after, "content": [{**shape, "text": _EMPTY_USER_TEXT}]}
    return after


def strip_summoned_request(request: Mapping[str, Any]) -> Tuple[dict, StripReport]:
    """A copy of ``request`` without memory. ``tools`` are not touched (see README)."""
    report = StripReport()
    rewritten = _is_rewritten(request)

    def fences(text: str) -> str:
        return _strip_fences(text, report)

    def blocks(text: str) -> str:
        return _strip_system(text, report, rewritten)

    names = _tool_names(request)
    providers = provider_tool_names()
    # Here too, not only in the probe: a synthetic turn after a restart is not checked before dispatch.
    unguarded = guard_step_limit()
    if unguarded:
        raise MemoryShapeError(f"the out-of-steps summary can't be withheld: {unguarded}")
    unguarded = guard_side_calls()
    if unguarded:
        raise MemoryShapeError(f"MoA and compaction can't be kept free of memory: {unguarded}")

    def tool_part(part: Mapping[str, Any]) -> Any:
        return _scrub_tool_row(part, names, report, providers)

    def row(item: Any) -> Any:
        # Fences only ride user rows. Elsewhere a lookalike is someone's text or tool
        # arguments, and cutting it would corrupt them.
        if not isinstance(item, dict):
            return _map_strings(item, fences)
        if item.get("role") in _SYSTEM_ROLES:
            return _map_strings(item, blocks)
        if item.get("role") == "user":
            return _fill_emptied(item, _map_strings(item, fences, tool_part))
        if item.get("role") == "tool" or item.get("type") == "function_call_output":
            return _scrub_tool_row(item, names, report, providers)
        return item

    out: dict = {}
    for key, value in request.items():
        if key in _TOOL_KEYS:
            out[key] = value
        elif key in ("messages", "input") and isinstance(value, (list, tuple)):
            out[key] = [row(item) for item in value]
        elif key in ("system", "instructions"):
            out[key] = _map_strings(value, blocks)
        else:
            # A key this version does not know about could hold either kind of memory.
            out[key] = _map_strings(value, lambda text: fences(blocks(text)))
    return out, report


def _lockdown(request: Mapping[str, Any]) -> dict:
    """Last resort when stripping itself failed: send nothing from the original prompt."""
    out = {k: v for k, v in request.items() if k not in _LOCKDOWN_DROPPED}
    if "instructions" in out:  # Required by the Responses API.
        out["instructions"] = _LOCKDOWN_TEXT
    # Bedrock Converse takes only content blocks here.
    content: Any = [{"text": _LOCKDOWN_TEXT}] if "modelId" in out else _LOCKDOWN_TEXT
    for key in ("messages", "input"):
        if key in out:
            out[key] = [{"role": "user", "content": content}]
    return out


_logged_turn: Optional[str] = None


def _log_pass(report: StripReport, turn_id: Any, kind: str = "summoned turn") -> None:
    global _logged_turn
    if report.stray_tags or report.unanchored:
        logger.error(
            "chatlytics#952: memory shape on a %s differs from what this plugin "
            "pins (stray fence tags=%d, blocks without a tail anchor=%d); removed by "
            "over-cutting. Check the hermes-agent version. turn=%s",
            kind, report.stray_tags, report.unanchored, turn_id,
        )
    if turn_id == _logged_turn:
        return
    _logged_turn = turn_id
    if report.changed:
        logger.info(
            "chatlytics#952: %s: removed %d memory fence(s) and %d memory prompt "
            "block(s), and rewrote %d memory tool result(s). turn=%s",
            kind, report.fences, report.blocks, report.store_echoes, turn_id,
        )
    else:
        # Every turn of a third-party chat comes here, so an agent with no memory would
        # warn on each of them. The probe in strip_ready is what catches a host that changed.
        logger.log(
            logging.WARNING if kind == "summoned turn" else logging.INFO,
            "chatlytics#952: %s: no memory found to remove. Expected only when "
            "this agent has no memory; otherwise check the hermes-agent version. turn=%s",
            kind, turn_id,
        )


def llm_request_middleware(**kwargs: Any) -> Optional[dict]:
    """hermes-agent ``llm_request`` middleware (chatlytics#952): strips a summoned request, and any other
    Chatlytics chat's but the owner's own DM, unless the turn's scope carries the owner's opt-in. Requests
    with no Chatlytics line (Telegram, CLI, cron) pass untouched."""
    request = kwargs.get("request")
    if not isinstance(request, dict):
        logger.error(
            "chatlytics#952: llm_request middleware got no request dict (%s). hermes-agent "
            "contract changed; a summoned turn cannot be stripped.", type(request).__name__,
        )
        return None
    kind = "summoned turn"
    try:
        evidence = _summon_evidence(request)
        if kwargs.get("turn_id") != _PROBE_TURN:
            _note_read_scope(request, evidence, kwargs.get("session_id"), kwargs.get("task_id"))
        if evidence is None or evidence == _LINE_SHARED:
            return None
        if evidence in (_CHAT, _STALE_CHAT):
            kind = "third-party chat"
        if evidence in (_STALE, _TOKEN_ONLY):
            logger.error(
                "chatlytics#952: treating a turn as summoned (%s): the system prompt has the "
                "context line without this process's token, or the token without the line. Usually "
                "a channel prompt pinned before a restart or upgrade, otherwise text quoting them. "
                "Memory is removed from it. turn=%s", evidence, kwargs.get("turn_id"),
            )
        elif evidence == _STALE_CHAT:
            logger.warning(
                "chatlytics#952: treating a turn as a third-party chat: its read limit line "
                "has no scope this process can name. Usually a channel prompt pinned before a "
                "restart. Memory is removed from it. turn=%s", kwargs.get("turn_id"),
            )
        stripped, report = strip_summoned_request(request)
    except LineBeforeTailError as exc:
        # One line that names the cause, not a traceback: an operator prompt line is the usual one (#47 fix pass 3).
        logger.error(
            "chatlytics#952: request locked down on a %s (the bot can only say it cannot answer): %s. turn=%s",
            kind, exc.explain(), kwargs.get("turn_id"),
        )
        return {"request": _lockdown(request), "source": "chatlytics", "reason": "#952 lockdown"}
    except Exception:  # noqa: BLE001 -- the host would swallow it and send memory on
        logger.exception("chatlytics#952: strip failed on a %s; request locked down", kind)
        return {"request": _lockdown(request), "source": "chatlytics", "reason": "#952 lockdown"}
    if kwargs.get("turn_id") != _PROBE_TURN:
        _log_pass(report, kwargs.get("turn_id"), kind)
    if not report.changed:
        return None
    return {"request": stripped, "source": "chatlytics", "reason": "#952 memory stripped"}


# --- fail closed before dispatch ---------------------------------------------------

_registered = False
_shape_ok = False
_chain_ok: Optional[Tuple[Any, ...]] = None


def register_strip(ctx: Any) -> None:
    """Register the middleware. Without it summoned turns are refused, never unstripped."""
    global _registered
    register = getattr(ctx, "register_middleware", None)
    if not callable(register):
        logger.error(
            "chatlytics#952: this hermes-agent has no register_middleware, so owner memory "
            "cannot be kept out of summoned turns. They will be refused."
        )
        return
    register(LLM_REQUEST, llm_request_middleware)
    _registered = True


def _probe_request() -> dict:
    """A summoned request made by the host's real renderers, with made-up memory."""
    from agent.memory_context import build_memory_context_block
    from tools.memory_tool_store import MemoryStore

    store = MemoryStore()
    line = render_trigger_context({"trigger_source": FROM_ME, "entity_jid": "probe@c.us", "session_id": "probe"})
    system = "\n\n".join(
        (
            "probe-persona",
            store._render_block("memory", ["probe-memory-entry"]),
            store._render_block("user", ["probe-user-entry"]),
            "Active Hermes profile: probe",
            "Conversation started: probe",
            line or "",
        )
    )
    user = "probe-user-text\n\n" + build_memory_context_block("probe-recalled-entry")
    return {"messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}


def _probe_result_problem(result: Any) -> Optional[str]:
    text = "\n".join(_strings(result))
    leaked = [s for s in ("probe-memory-entry", "probe-user-entry", "probe-recalled-entry") if s in text]
    if leaked:
        return f"memory shape changed, not removed: {', '.join(leaked)}"
    lost = [s for s in ("probe-persona", "probe-user-text", "Active Hermes profile", TURN_CONTEXT_MARKER) if s not in text]
    if lost:
        return f"strip removes too much: {', '.join(lost)}"
    return None


def _host_calls_the_middleware() -> bool:
    """Is the request middleware applied anywhere in the agent package?

    Driving the host's request builder for real needs a whole agent, so this one check
    stays a source search. It spans the package, so moving the call does not refuse summons.
    """
    import agent

    return any(
        "apply_llm_request_middleware(" in path.read_text("utf-8", errors="replace")
        for root in agent.__path__
        for path in Path(root).rglob("*.py")
    )


def _probe_host() -> Optional[str]:
    """Run the host's real renderers through the strip. Returns why it failed, or None."""
    if not _host_calls_the_middleware():
        return "agent no longer applies llm_request middleware"
    tracking = track_memory_managers()
    if tracking:
        return f"memory-provider tools can't be listed: {tracking}"
    unguarded = guard_step_limit()
    if unguarded:
        return f"the out-of-steps summary can't be withheld: {unguarded}"
    unguarded = guard_side_calls()
    if unguarded:
        return f"MoA and compaction can't be kept free of memory: {unguarded}"
    request = _probe_request()
    if _summon_evidence(request) != _LINE:
        return "the context line is not recognised in a system prompt"
    stripped, report = strip_summoned_request(request)
    problem = _probe_result_problem(stripped)
    if problem:
        return problem
    if report.stray_tags or report.unanchored or report.fences != 1:
        return f"memory shape changed: {report}"
    return None


def _chain_callbacks() -> Optional[Tuple[Any, ...]]:
    """The callbacks in the host's chain, or None if this host doesn't let us see them."""
    from hermes_cli.plugins import _delivery_manager

    callbacks = getattr(_delivery_manager(), "_middleware", {}).get(LLM_REQUEST)
    return tuple(callbacks) if isinstance(callbacks, list) else None


def _probe_chain() -> Optional[str]:
    """Does a summoned request come out of the host's live middleware chain stripped?

    The registration check runs at every summon: a plugin unload removes the callback while
    this module stays loaded. The request itself goes through once per process per chain of
    callbacks, because other plugins see it, and it runs in the dispatch path. A chain that
    can't be read is probed every time. It goes through the chain, so another plugin's
    middleware can't stand in.
    """
    global _chain_ok
    from hermes_cli.middleware import apply_llm_request_middleware
    from hermes_cli.plugins import has_middleware

    if not has_middleware(LLM_REQUEST):
        return "llm_request middleware is no longer registered with the host"
    try:
        chain = _chain_callbacks()
    except (ImportError, AttributeError):
        chain = None
    if chain is not None and chain == _chain_ok:
        return None
    request = {"model": "probe-model", **_probe_request()}
    result = apply_llm_request_middleware(request, **_PROBE_CONTEXT)
    problem = _probe_result_problem(result.payload)
    if problem:
        return f"the host's middleware chain did not strip: {problem}"
    _chain_ok = chain
    return None


def strip_ready() -> Optional[str]:
    """None when summoned turns can be stripped, else why not.

    Only passes are remembered, since the renderers don't change in a running process and
    a chain of the same callbacks is the same chain. A failure may be transient, so the
    next summon checks again.
    """
    global _shape_ok
    if not _registered:
        return "llm_request middleware is not registered"
    try:
        if not _shape_ok:
            reason = _probe_host()
            if reason:
                return reason
            _shape_ok = True
        return _probe_chain()
    except Exception as exc:  # noqa: BLE001 -- any drift means not ready
        return f"host probe failed: {type(exc).__name__}: {exc}"


def summon_refusal(env: Mapping[str, Any]) -> Optional[str]:
    """Why this envelope must not be dispatched; None for every non-summoned envelope."""
    if env.get("trigger_source") != FROM_ME:
        return None
    if render_trigger_context(env) is None:
        return "malformed chat or session id, so the turn would carry no context line"
    return strip_ready() or read_scope.scope_ready()


def log_summon_refused(chat_id: Any, reason: str) -> None:
    logger.error(
        "chatlytics#952: refused a turn the owner summoned in chat %s, because owner memory "
        "or its read scope could not be enforced: %s. The bot stays silent in that chat. Fix the "
        "hermes-agent/plugin pairing to restore summons.", log_id(chat_id), reason,
    )


def chat_refusal(env: Mapping[str, Any], event: Any, extra: Any, *, authenticated: bool) -> Optional[str]:
    """Why a turn in a chat with someone other than the owner must not be dispatched; None for every
    other turn (chatlytics#952).

    Call it after ``event.channel_prompt`` is final. The turn runs with memory only when it is the
    owner's own DM with the bot (``authenticated`` and ``owner.is_owner_dm``, as for the read scope), or
    when the owner opted in (``read_scope.owner_memory_applies``: authenticated, and a bot with an owner
    list, so an empty ``allow_admin_from`` strips whatever the flag says). Any other turn,
    a group's too, is answered without memory, or not at all: the strip must be ready, and the chat
    read scope's line must be on the prompt, since the middleware finds the turn by that line.
    Call it for every turn that is not a summon; a summon is :func:`summon_refusal`'s. An unsigned
    webhook's ``trigger_source`` is not believed, so it is checked here, by its envelope alone. Never
    raises: a check that can't run refuses.
    """
    try:
        if authenticated and is_owner_dm(getattr(event, "source", None), extra):
            return None
        if read_scope.owner_memory_applies(env, extra, authenticated=authenticated):
            return None
        reason = strip_ready()
        if reason:
            return reason
        prompt = getattr(event, "channel_prompt", None)
        if not isinstance(prompt, str) or not _ends_on_chat_line(prompt):
            return "the turn carries no chat read limit line, so its memory could not be found to remove"
        return None
    except Exception as exc:  # noqa: BLE001 -- the turn would run with the owner's memory
        return f"the check failed: {type(exc).__name__}"


# --- operator prompts that imitate the tail (#47 fix pass 3) ------------------------------------------


def _overrides_prompts(overrides: Any, where: str) -> List[Tuple[str, Any]]:
    out: List[Tuple[str, Any]] = []
    for chat, override in (overrides.items() if isinstance(overrides, Mapping) else ()):
        prompt = override.get("system_prompt") if isinstance(override, Mapping) else getattr(override, "system_prompt", None)
        out.append((f"{where}[{chat!r}].system_prompt", prompt))
    return out


def _operator_prompts(config: Mapping[str, Any], overrides: Any) -> List[Tuple[str, Any]]:
    """Every prompt text hermes-agent can append after the context line (gateway/run_turn_runner.py
    ``_combined_ephemeral_prompt``): a channel override's system prompt, else ``HERMES_EPHEMERAL_SYSTEM_PROMPT``
    or the profile's ``display.personality`` / ``agent.system_prompt``. Every personality is read, since
    ``/personality`` switches them at runtime."""
    import os

    from hermes_cli.personality import available_personalities, render_personality_prompt

    agent = config.get("agent") if isinstance(config.get("agent"), Mapping) else {}
    found: List[Tuple[str, Any]] = [
        ("HERMES_EPHEMERAL_SYSTEM_PROMPT", os.environ.get("HERMES_EPHEMERAL_SYSTEM_PROMPT")),
        ("agent.system_prompt", agent.get("system_prompt")),
    ]
    found += [(f"personality {name!r}", render_personality_prompt(value))
              for name, value in available_personalities(dict(config)).items()]
    found += _overrides_prompts(overrides, "chatlytics channel_overrides")
    gateway = config.get("gateway") if isinstance(config.get("gateway"), Mapping) else {}
    for where, block in (("chatlytics", config.get("chatlytics")),
                         ("platforms.chatlytics", (config.get("platforms") or {}).get("chatlytics")
                          if isinstance(config.get("platforms"), Mapping) else None),
                         ("gateway.platforms.chatlytics", (gateway.get("platforms") or {}).get("chatlytics")
                          if isinstance(gateway.get("platforms"), Mapping) else None)):
        if isinstance(block, Mapping):
            found += _overrides_prompts(block.get("channel_overrides"), f"{where}.channel_overrides")
    return found


def _profile_config(profile: Optional[str]) -> Mapping[str, Any]:
    from gateway import run

    name = (profile or "").strip()
    if not name or name == "default":
        home = getattr(run, "_gateway_config_home", None)
        _require_readable(Path(home() if callable(home) else run._hermes_home) / "config.yaml")
        return run._load_gateway_config()
    from hermes_cli.profiles import get_profile_dir

    path = get_profile_dir(name) / "config.yaml"
    _require_readable(path)
    return run._load_gateway_config(path)


def _require_readable(path: Path) -> None:
    """Raise when config.yaml is there but broken: the host's loader answers ``{}`` for that, silently, and the
    check then finds nothing wrong (chatlytics-hermes#50). DO NOT put the parser's own text in the error: it
    quotes the line, which can hold a secret, and this goes to the log."""
    from .host_yaml import safe_load

    if not path.exists():
        return
    try:
        loaded = safe_load(path.read_text("utf-8"))
    except Exception as exc:  # noqa: BLE001 -- the host's own error class isn't one it promises to keep
        mark = getattr(exc, "problem_mark", None)
        where = f" at line {mark.line + 1}" if mark is not None else ""
        raise ValueError(f"config.yaml is not valid YAML{where}") from None
    if loaded is not None and not isinstance(loaded, dict):
        raise ValueError("config.yaml is not a mapping of settings")


def operator_prompt_problems(
    profile: Optional[str], overrides: Any = None, config: Optional[Mapping[str, Any]] = None,
) -> List[Tuple[str, str]]:
    """``(where, line start)`` for every operator prompt line that starts like the prompt's tail. Raises when
    the config can't be read. ``config`` is the profile's config.yaml as loaded; None loads it."""
    loaded = _profile_config(profile) if config is None else config
    return [(where, line) for where, text in _operator_prompts(loaded or {}, overrides) for line in tail_anchor_lines(text)]


def check_operator_prompts(profile: Optional[str], overrides: Any = None) -> List[Tuple[str, str]]:
    """Log one ERROR per operator prompt line that will lock this bot's non-owner turns down. Never raises.

    Run when the platform connects. The lockdown's own ERROR (``llm_request_middleware``) stays the signal
    for anything this can't see: a prompt changed after boot, or a config this can't read.
    """
    label = (profile or "").strip() or "default"
    try:
        problems = operator_prompt_problems(profile, overrides)
    except Exception as exc:  # noqa: BLE001 -- a startup check, never a reason to fail the load
        logger.warning(
            "chatlytics#952: could not read the operator prompts of profile %s (%s: %s). A prompt line that "
            "imitates the prompt's tail will show only as a lockdown ERROR at runtime.", label, type(exc).__name__, exc,
        )
        return []
    for where, line in problems:
        logger.error(
            "chatlytics#952: profile %s: %s has a line starting %r. Hermes appends it after the Chatlytics "
            "context line, where a line starting like the prompt's own tail (%s) locks down every turn of this "
            "bot that is not the owner's own DM: the bot only says it cannot answer. Reword that line.",
            label, where, line, ", ".join(repr(a) for a in _ANCHOR_WORDS),
        )
    return problems


def log_chat_refused(chat_id: Any, reason: str) -> None:
    logger.error(
        "chatlytics#952: refused a turn in chat %s, a chat with someone other than the owner, "
        "because the owner's memory could not be kept out of it: %s. The bot stays silent in that chat. "
        "Fix the hermes-agent/plugin pairing to restore these chats.", log_id(chat_id), reason,
    )
