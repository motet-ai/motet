"""
Motet SDK - Values served to a bundle process, kept out of what it hands back

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-16

Description:
    A seat's runtime gives a bundle's code the value of a person's Lockbox
    entry (``motet.lockbox.use``). The code holds it to call the service
    and must hand none of it back: not in a result, an event, a log line
    or anything else it passes to ``motet``. ``ServedValues`` is the
    runtime's guard against the mistake. It remembers each value it served
    to one bundle process and replaces every exact occurrence, in text and
    in bytes, with ``***`` in whatever that process sends: an upcall's
    parameters, a notification, a call's result and its error text.

    It remembers by process, not by call: the code may keep a value past
    the call it asked in, and the next call may run as another person.
    The newest ``MAX_VALUES`` are kept. A value shorter than
    ``MIN_CHARS`` is not remembered, so no common word is ever replaced.

    It catches an exact copy. Code that encodes, splits or transforms the
    value is not caught here: the hosts a bundle declares, which its seat
    enforces, are what bound where a value can go.

    The seat's runtime and the local runtime stand-in
    (``motet_sdk.local_runtime``) both use it, so a local run shows what a
    seat would hand back.

Dependencies:
    - re, threading, collections

Usage:
    from motet_sdk.process.served import ServedValues

    served = ServedValues()
    served.remember(token)
    served.scrub({"note": f"used {token}", "raw": token.encode()})   # {"note": "used ***", "raw": b"***"}
    served.scrub_text(traceback_text)

Notes:
    - ``scrub`` returns the same object when nothing was served or nothing
      matched, and never changes its argument.
    - Mapping keys are scrubbed too.
"""

from __future__ import annotations

import re
import threading
from collections import OrderedDict
from typing import Any, Optional, Pattern

#: What replaces a served value.
MASK = "***"
#: A value shorter than this is not remembered: replacing it would damage ordinary text.
MIN_CHARS = 8
#: The newest values kept for one bundle process.
MAX_VALUES = 512


class ServedValues:
    """The values served to one bundle process, and the scrub of what that process sends."""

    def __init__(self, *, max_values: int = MAX_VALUES) -> None:
        self._max = max(1, int(max_values))
        self._values: "OrderedDict[str, None]" = OrderedDict()
        self._lock = threading.Lock()
        self._text: Optional[Pattern[str]] = None
        self._bytes: Optional[Pattern[bytes]] = None

    @property
    def active(self) -> bool:
        """Whether any value is remembered: nothing is walked until one is."""
        return self._text is not None

    def remember(self, value: Any) -> None:
        """Remember a value served to the process; anything too short to replace safely is ignored."""
        if not isinstance(value, str) or len(value) < MIN_CHARS:
            return
        with self._lock:
            self._values.pop(value, None)
            self._values[value] = None
            while len(self._values) > self._max:
                self._values.popitem(last=False)
            # Longest first, so a value that contains another is replaced whole.
            ordered = sorted(self._values, key=len, reverse=True)
            self._text = re.compile("|".join(re.escape(v) for v in ordered))
            self._bytes = re.compile(b"|".join(re.escape(v.encode("utf-8")) for v in ordered))

    def scrub_text(self, text: str) -> str:
        pattern = self._text
        return pattern.sub(MASK, text) if pattern is not None and isinstance(text, str) else text

    def scrub(self, value: Any) -> Any:
        """``value`` with every served value replaced, through mappings, lists, tuples, text and bytes."""
        if self._text is None:
            return value
        return self._walk(value)

    def _walk(self, value: Any) -> Any:
        if isinstance(value, str):
            pattern = self._text
            return pattern.sub(MASK, value) if pattern is not None else value
        if isinstance(value, (bytes, bytearray)):
            pattern_b = self._bytes
            return pattern_b.sub(MASK.encode(), bytes(value)) if pattern_b is not None else value
        if isinstance(value, dict):
            walked = {self._walk(k): self._walk(v) for k, v in value.items()}
            return walked if any(a is not b for a, b in zip(walked.values(), value.values())) or \
                list(walked) != list(value) else value
        if isinstance(value, list):
            walked_list = [self._walk(v) for v in value]
            return walked_list if any(a is not b for a, b in zip(walked_list, value)) else value
        if isinstance(value, tuple):
            walked_tuple = tuple(self._walk(v) for v in value)
            return walked_tuple if any(a is not b for a, b in zip(walked_tuple, value)) else value
        return value


__all__ = ["MASK", "MAX_VALUES", "MIN_CHARS", "ServedValues"]
