"""
Motet - A skill's delivered secrets scrubbed from what its call hands back

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-20

Description:
    ``DeliveredScrub`` replaces every exact copy of a value delivered to a
    call with ``***``: in text, in bytes, in each line of a value of
    several lines, and in the files read back for the call; a value too
    short to replace safely is left, and a call with nothing delivered has
    no scrub. Its sink holds back what could be the start of a value split
    between two streamed pieces, per stream, and hands it on at the next
    piece, a gap (``skipped``), the cap or the end.

Dependencies:
    - motet.core.execution.workspace_delivered: the scrub under test

Usage:
    pytest tests/unit/core/execution/test_workspace_delivered.py -q
"""

from __future__ import annotations

from typing import Any, List, Tuple

from motet.core.execution.workspace_delivered import DeliveredScrub

PASSWORD = "pg-secret-0123456789"
KEY = "-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASC\nBKcwggSjAgEAAoIBAQC7\n-----END PRIVATE KEY-----\n"


def _scrub(*values: str) -> DeliveredScrub:
    scrub = DeliveredScrub.of([{"name": f"s{i}", "value": v} for i, v in enumerate(values)])
    assert scrub is not None
    return scrub


def test_every_exact_copy_is_replaced_in_text_bytes_and_files() -> None:
    scrub = _scrub(PASSWORD, KEY)
    assert scrub.text(f"connecting with {PASSWORD} and again {PASSWORD}") == "connecting with *** and again ***"
    assert scrub.value({"stderr": PASSWORD.encode(), "n": 3}) == {"stderr": b"***", "n": 3}
    assert scrub.text(KEY) == "***"  # the whole value at once
    # Each long line of a value of several lines too: a script that prints the key's body.
    assert scrub.text("MIIEvQIBADANBgkqhkiG9w0BAQEFAASC") == "***"
    assert scrub.text("-----END PRIVATE KEY-----") == "***"
    outputs = [("/scratch/out.txt", f"pw={PASSWORD}".encode(), None), ("/scratch/gone", None, "not in the workspace")]
    assert scrub.outputs(outputs) == [("/scratch/out.txt", b"pw=***", None), ("/scratch/gone", None, "not in the workspace")]
    assert scrub.text("nothing to see") == "nothing to see"


def test_a_value_too_short_to_replace_safely_and_a_call_with_none_have_no_scrub() -> None:
    assert DeliveredScrub.of(None) is None and DeliveredScrub.of([]) is None
    assert DeliveredScrub.of([{"name": "pin", "value": "1234"}]) is None  # would replace ordinary text
    scrub = _scrub("  " + PASSWORD + "\n")  # a value with blank space around it is caught without it too
    assert scrub.text(f"[{PASSWORD}]") == "[***]"


class _Sink:
    def __init__(self) -> None:
        self.got: List[Tuple[Any, ...]] = []

    def __call__(self, stream: str, text: str, skipped: int = 0) -> None:
        self.got.append((stream, text, skipped))

    def truncated(self) -> None:
        self.got.append(("truncated",))

    def text(self, stream: str) -> str:
        return "".join(piece[1] for piece in self.got if piece[0] == stream)


def test_a_value_split_between_streamed_pieces_never_reaches_the_sink() -> None:
    sink = _Sink()
    scrubbed = _scrub(PASSWORD).sink(sink)
    pieces = ["user=app password=", PASSWORD[:5], PASSWORD[5:12], PASSWORD[12:] + "\nconnected\n"]
    for piece in pieces:
        scrubbed("stdout", piece)
    scrubbed("stderr", PASSWORD[:10])
    scrubbed.flush()
    assert sink.text("stdout") == "user=app password=***\nconnected\n"
    assert all(PASSWORD[:8] not in piece[1] for piece in sink.got if piece[0] == "stdout")
    assert sink.text("stderr") == PASSWORD[:10]  # the start of one, never finished: handed on at the end


def test_a_gap_and_the_cap_hand_on_what_is_held() -> None:
    sink = _Sink()
    scrubbed = _scrub(PASSWORD).sink(sink)
    scrubbed("stdout", "tail")
    scrubbed("stdout", "after a gap", skipped=40)  # what is held does not run on into a piece after dropped bytes
    assert sink.got[0] == ("stdout", "tail", 0) and sink.got[1][2] == 40
    scrubbed.truncated()
    assert sink.got[-1] == ("truncated",) and sink.text("stdout") == "tailafter a gap"
