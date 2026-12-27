"""What the plugin uses of hermes-agent that its guide for plugins doesn't promise to keep.

Each has a way out where it is used, so the bot goes on without it. That way out is quiet, so a hermes-agent update
could take something away and nobody would know why. The gateway says so once, when it connects. The parts that keep the
owner's memory out of other people's chats aren't here: without them the bot refuses the turn and logs an ERROR.

DO NOT use another undocumented name without adding it here, and look for a documented way first.
"""

from __future__ import annotations

import importlib
import logging
from typing import Any, List, Tuple

logger = logging.getLogger("chatlytics_hermes.host_uses")

#: ``module:name``, or ``adapter:name`` for what only an instance has, and what stops working without it.
USES: Tuple[Tuple[str, str], ...] = (
    ("gateway.run:GatewayRunner._interrupt_and_clear_session", "/stop and /new don't end a running answer"),
    ("gateway.run:GatewayRunner._handle_reset_command", "/new may keep the old conversation"),
    ("gateway.run:GatewayRunner._is_user_authorized_for_source", "the log doesn't say why somebody gets no answer"),
    ("gateway.run:_event_media_is_video", "videos and documents reach the agent only as a note"),
    ("gateway.platforms.base:_PLAINTEXT_GATEWAY_RESTART_PATTERNS", "a restart written as plain text can wait for the next text"),
    ("adapter:_active_sessions", "group messages can be shown to the agent twice"),
    ("gateway.platforms.base:BasePlatformAdapter._keep_typing", "no \"working...\" in the chat during long answers"),
    ("gateway.platforms.base:BasePlatformAdapter._process_message_background", "with several bots an answer can leave from the wrong one"),
    ("gateway.platforms.base:BasePlatformAdapter._send_exec_approval_prompt", "approval questions can come as plain text"),
    ("gateway.platforms.send_targets:StandaloneSendPolicy.media_via_adapter", "a scheduled job can't send a file without a text"),
    ("agent.tool_executor:_resolve_sequential_tool_timeout", "a large file can be sent twice"),
    ("agent.tool_executor:_resolve_concurrent_tool_timeout", "a large file can be sent twice"),
)


_reported = False


def _is_there(use: str, adapter: Any) -> bool:
    module, _, name = use.partition(":")
    found = adapter if module == "adapter" else importlib.import_module(module)
    for part in name.split("."):
        found = getattr(found, part)
    return True


def missing(adapter: Any) -> List[Tuple[str, str]]:
    """The entries of :data:`USES` that this hermes-agent doesn't have. Empty for one from before 1.0: it never had all."""
    from .diagnostics import installed_hermes_agent_version

    if (installed_hermes_agent_version() or "0").split(".")[0] == "0":
        return []
    gone = []
    for use, effect in USES:
        try:
            _is_there(use, adapter)
        except Exception:  # noqa: BLE001 -- gone, renamed, or its module can't be imported
            gone.append((use, effect))
    return gone


def report(adapter: Any) -> None:
    """One WARNING for each, once per process. Never raises."""
    global _reported
    if _reported:
        return
    _reported = True
    try:
        for use, effect in missing(adapter):
            logger.warning("chatlytics: this hermes-agent has no %s any more, so %s. Update the chatlytics plugin.",
                           use.replace(":", "."), effect)
    except Exception:  # noqa: BLE001 -- only the log needs it
        logger.debug("could not check what hermes-agent has", exc_info=True)
