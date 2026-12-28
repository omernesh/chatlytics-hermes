"""hermes-agent's own YAML reader, so config.yaml reads here as it does there.

hermes-agent 0.14 has none and brings PyYAML. DO NOT import ``yaml`` anywhere else: newer hosts don't bring it,
and a package that is missing makes the installer ask the customer about it, with no as the default (#137).
"""

from __future__ import annotations

try:
    from hermes_yaml import safe_load
except ImportError:
    from yaml import safe_load

__all__ = ["safe_load"]
