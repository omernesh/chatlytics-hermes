"""Chat and message ids in the log.

A direct chat's id is a phone number, and hermes-agent asks for no phone number in the log at INFO and above. So a line
names a chat by the short hash that hermes-agent's own platforms use. The id itself is in the DEBUG log, once for each.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
from collections import OrderedDict
from typing import Any

logger = logging.getLogger("chatlytics_hermes.log_ids")

try:
    from gateway.platforms.helpers import hash_for_log
except ImportError:  # hermes-agent before 1.0.6, or none
    _SALT = os.urandom(16)

    def hash_for_log(value: object) -> str:
        """The same form. It changes with each start: a fixed hash of a number is found by trying the numbers."""
        if value is None or value == "":
            return "<none>"
        return "h:" + hmac.new(_SALT, str(value).encode("utf-8", "surrogatepass"), hashlib.sha256).hexdigest()[:10]

_told: "OrderedDict[str, None]" = OrderedDict()
_TOLD_MAX = 1000


def log_id(value: Any) -> str:
    """What a log line says instead of ``value``."""
    hashed = hash_for_log(value)
    if logger.isEnabledFor(logging.DEBUG) and hashed not in _told:
        _told[hashed] = None
        while len(_told) > _TOLD_MAX:
            _told.popitem(last=False)
        logger.debug("%s in the log is %s", hashed, value)
    return hashed
