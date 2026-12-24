"""hermes-agent names that moved to another module (chatlytics-hermes#48).

hermes-agent 0.23.6 moved some modules. The old names still work there through a compatibility
import, which upstream keeps for a limited time only, so each lookup tries the new name first.
"""

from __future__ import annotations

import importlib
from typing import Any

MCP_TOOL_NAME = ("tools.mcp.schema", "tools.mcp_tool_schema")
APPROVAL = ("approval.gate", "tools.approval")
CLARIFY = ("approval.clarify_gateway", "tools.clarify_gateway")


def host_attr(modules: tuple[str, ...], attr: str) -> Any:
    """``attr`` from the first of ``modules`` that has it. Raises ImportError when none does."""
    for module in modules:
        try:
            return getattr(importlib.import_module(module), attr)
        except (ImportError, AttributeError):
            continue
    raise ImportError(f"this hermes-agent has no {attr} in {' or '.join(modules)}")
