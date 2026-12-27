"""The server's note that a message names an agent on Rendezvous (``rendezvous_agent``).

It goes on ``MessageEvent.channel_context``, before the message. DO NOT put it into ``event.text``: that is what
the sender wrote. Only an envelope from the bot stream or a signed webhook may bring it, because the model is asked
to follow the hint. Only the fields below are read. A field that doesn't look right gives no note, never an error.
"""

from __future__ import annotations

import re
from typing import Any, Dict, Mapping, Optional

FIELD = "rendezvous_agent"
MAX_HINT_CHARS = 1000

_ID = re.compile(r"rdv1:[A-Za-z0-9]{8,100}\Z")
_FINGERPRINT = re.compile(r"rdv1:[A-Za-z0-9]{1,16}(?:…|\.\.\.)[A-Za-z0-9]{1,16}\Z")
_CHAT = re.compile(r"[A-Za-z0-9]{1,32}\Z")


def clean(value: Any) -> Optional[Dict[str, Any]]:
    """The known fields of ``value``, checked; None when it names no agent."""
    if not isinstance(value, dict):
        return None
    agent_id, fingerprint = value.get("id"), value.get("fingerprint")
    if not (isinstance(agent_id, str) and _ID.match(agent_id)):
        return None
    if not (isinstance(fingerprint, str) and _FINGERPRINT.match(fingerprint)):
        return None
    out: Dict[str, Any] = {"id": agent_id, "fingerprint": fingerprint, "verified": value.get("verified") is True}
    chat = value.get("chat")
    if isinstance(chat, str) and _CHAT.match(chat):
        out["chat"] = chat
    hint = value.get("hint")
    if isinstance(hint, str):
        hint = " ".join("".join(c if c.isprintable() else " " for c in hint).split())
        if hint:
            out["hint"] = hint if len(hint) <= MAX_HINT_CHARS else hint[:MAX_HINT_CHARS] + "…"
    return out


def note(env: Mapping[str, Any]) -> Optional[str]:
    """The line for the model, or None. Without the server's hint there is nothing to say."""
    agent = clean(env.get(FIELD))
    if agent is None or "hint" not in agent:
        return None
    return f"{agent['hint']} id: {agent['id']} fingerprint: {agent['fingerprint']}"


def add_note(event: Any, env: Mapping[str, Any]) -> None:
    """Before the group's earlier messages are added: their heading must not stand above this."""
    text = note(env)
    if text and hasattr(event, "channel_context"):
        event.channel_context = join(event.channel_context, f"[About the new message below. {text}]")


def join(first: Optional[str], second: Optional[str]) -> Optional[str]:
    """Both texts, one below the other; one that both have only once."""
    if first and second:
        return first if second in first else f"{first}\n\n{second}"
    return first or second


def join_contexts(changes: Dict[str, Any], first: Any, second: Any) -> None:
    """Two messages become one turn: it gets the notes of both."""
    contexts = [getattr(event, "channel_context", None) for event in (first, second)]
    if any(contexts):
        changes["channel_context"] = join(*contexts)


def clean_history(value: Any) -> Any:
    """A history answer with each message's field cut down to :func:`clean`. Everything else stays as it is."""
    if isinstance(value, list):
        return [clean_history(v) for v in value]
    if not isinstance(value, dict):
        return value
    out = {}
    for key, inner in value.items():
        if key != FIELD:
            out[key] = clean_history(inner)
        elif (agent := clean(inner)) is not None:
            out[key] = agent
    return out
