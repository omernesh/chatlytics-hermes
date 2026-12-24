"""hermes-agent modules that moved, for tests that use the host's own code (chatlytics-hermes#48)."""

from __future__ import annotations

import importlib
from typing import Any

import pytest


def host_module(*names: str) -> Any:
    """The first of these hermes-agent modules that imports, new name first; skips the test without one."""
    for name in names[:-1]:
        try:
            return importlib.import_module(name)
        except ImportError:
            pass
    return pytest.importorskip(names[-1])
