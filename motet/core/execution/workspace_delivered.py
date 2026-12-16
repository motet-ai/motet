"""
Motet - A skill's delivered secrets kept out of what its call hands back

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-20

Description:
    A skills bundle's secret with ``delivery: env | file`` is given to one
    ``exec`` of its skill's workspace (``motet_sdk.process.delivered``):
    the call's scripts receive it. ``DeliveredScrub`` keeps every exact
    copy of such a value out of what that call hands the agent: its
    streamed output, its stdout and stderr, its error text, the files it
    returns and the files read back for it. Each copy becomes ``***``.

    It is the bundle seat's ``ServedValues`` (``motet_sdk.process.served``)
    given the values of one call: the whole value, and each line of a
    value of several lines (a key file's lines). A value shorter than
    ``ServedValues``' ``MIN_CHARS`` is not replaced, so no common word is.

    Streamed output arrives in pieces, so a value can be split between two.
    ``sink`` wraps the caller's output sink and holds back, per stream, the
    last characters that could still be the start of a value, until the
    next piece or ``flush``.

Dependencies:
    - motet_sdk.process.served: ``ServedValues``, the exact-copy scrub

Usage:
    from motet.core.execution.workspace_delivered import DeliveredScrub

    scrub = DeliveredScrub.of(delivered_rows)       # None when nothing was delivered
    sink = scrub.sink(on_output)                     # pass to the exchange; then sink.flush()
    result.stdout = scrub.text(result.stdout)
    outputs = scrub.outputs(read_in_seat(seat, paths))

Notes:
    - This catches an exact copy. A script that encodes, splits or
      transforms the value is not caught: that is why the install screen
      says the scripts receive the secret.
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Mapping, Optional

from motet_sdk.process.served import MIN_CHARS, ServedValues

from .output_artifacts import Output

#: A line of a value of several lines is remembered when it is at least this long.
LINE_MIN_CHARS = 16


class DeliveredScrub:
    """The values delivered to one call, and the scrub of what that call hands back."""

    def __init__(self, values: Iterable[str]) -> None:
        self.served = ServedValues()
        self.longest = 0
        for value in values:
            for piece in _pieces(value):
                self.served.remember(piece)
                self.longest = max(self.longest, len(piece))

    @classmethod
    def of(cls, delivered: Optional[Iterable[Mapping[str, Any]]]) -> Optional["DeliveredScrub"]:
        """The scrub of a request's ``delivered`` rows; None when none carries a value long enough to replace."""
        scrub = cls(str(row.get("value") or "") for row in delivered or ())
        return scrub if scrub.served.active else None

    def text(self, text: str) -> str:
        return self.served.scrub_text(text)

    def value(self, value: Any) -> Any:
        """Text, bytes, or a mapping or list of them, scrubbed."""
        return self.served.scrub(value)

    def outputs(self, outputs: List[Output]) -> List[Output]:
        """Files read back for the call (``(path, bytes, None)`` or ``(path, None, reason)``), each scrubbed."""
        return [(path, self.served.scrub(content) if content is not None else None, reason)
                for path, content, reason in outputs]

    def sink(self, on_output: Any) -> "ScrubbedSink":
        return ScrubbedSink(on_output, self)


class ScrubbedSink:
    """An output sink that hands each piece on scrubbed, holding back what could be the start of a split value."""

    def __init__(self, sink: Any, scrub: DeliveredScrub) -> None:
        self._sink, self._scrub = sink, scrub
        self._hold = max(0, scrub.longest - 1)
        self._held: Dict[str, str] = {}

    def __call__(self, stream: str, text: str, skipped: int = 0) -> None:
        if skipped:
            # Bytes were dropped before this piece: what is held does not run on into it.
            self._flush_stream(stream)
        joined = self._scrub.text(self._held.pop(stream, "") + text)
        cut = max(0, len(joined) - self._hold)
        if joined[cut:]:
            self._held[stream] = joined[cut:]
        if cut or skipped:
            self._sink(stream, joined[:cut], skipped)

    def truncated(self) -> None:
        self.flush()
        self._sink.truncated()

    def flush(self) -> None:
        """Hand on what is held: the call ended (or stopped streaming)."""
        for stream in list(self._held):
            self._flush_stream(stream)

    def _flush_stream(self, stream: str) -> None:
        held = self._held.pop(stream, "")
        if held:
            self._sink(stream, self._scrub.text(held), 0)


def _pieces(value: str) -> List[str]:
    """What is remembered of one value: the value, the value without its surrounding blank space, and each long line."""
    pieces = [value, value.strip()]
    if "\n" in value.strip():
        pieces += [line.strip() for line in value.splitlines() if len(line.strip()) >= LINE_MIN_CHARS]
    return [piece for piece in dict.fromkeys(pieces) if len(piece) >= MIN_CHARS]


__all__ = ["DeliveredScrub", "LINE_MIN_CHARS", "ScrubbedSink"]
