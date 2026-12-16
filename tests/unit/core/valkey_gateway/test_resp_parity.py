"""
Motet - Valkey gateway: compiled RESP framers against the Python reference

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-02

Description:
    Holds the gateway's compiled framers (``motet_resp``, reached through
    ``resp.reply_parser()`` and ``resp.command_parser()``) to the Python
    framers they replaced (``resp_reference``). Every stream is fed to both
    in the same pieces; after each piece both are iterated to exhaustion,
    and the replies, the commands and the error (its message too) must be the
    same. Streams are built from every RESP2/RESP3 type, nested, cut at
    random points, and then broken at random bytes; the length grammar
    (whitespace, signs, underscores, digit counts) and the limits have
    cases of their own. The compiled framers' own behaviour where the
    reference had none (nesting deeper than Python's recursion, resuming a
    reply that arrives a byte at a time, giving back a large buffer) is
    tested too.

Dependencies:
    - motet.core.valkey_gateway.resp: the compiled framers, ProtocolError
    - tests.unit.core.valkey_gateway.resp_reference: the Python framers

Usage:
    pytest tests/unit/core/valkey_gateway/test_resp_parity.py -q

Notes:
    - Seeds are fixed, so a failure reproduces; the failing stream and its
      pieces are in the assertion message.
"""

from __future__ import annotations

import random
from typing import Any, List, Sequence, Tuple

import pytest

from motet.core.valkey_gateway import resp
from motet.core.valkey_gateway.resp import ProtocolError

from . import resp_reference

Outcome = List[Any]


def _drive(parser: Any, method: str, pieces: Sequence[bytes]) -> Outcome:
    """Feed each piece, then take every item the parser has; the error, if any, ends the run."""
    out: Outcome = []
    for piece in pieces:
        parser.feed(piece)
        try:
            for item in getattr(parser, method)():
                out.append(item)
        except ProtocolError as exc:
            out.append(("error", str(exc)))
            return out
    return out


def _both(method: str, pieces: Sequence[bytes]) -> Tuple[Outcome, Outcome]:
    if method == "replies":
        compiled, reference = resp.reply_parser(), resp_reference.ReplyParser()
    else:
        compiled, reference = resp.command_parser(), resp_reference.CommandParser()
    return _drive(compiled, method, pieces), _drive(reference, method, pieces)


def _assert_same(method: str, pieces: Sequence[bytes]) -> Outcome:
    compiled, reference = _both(method, pieces)
    assert compiled == reference, {"pieces": [bytes(p) for p in pieces]}
    return compiled


def _cut(rng: random.Random, data: bytes, max_pieces: int = 8) -> List[bytes]:
    if not data:
        return [b""]
    cuts = sorted(rng.sample(range(1, len(data)), min(len(data) - 1, rng.randint(0, max_pieces)))) if len(data) > 1 else []
    edges = [0, *cuts, len(data)]
    return [data[a:b] for a, b in zip(edges, edges[1:])]


# --- stream builders ---------------------------------------------------------

def _word(rng: random.Random, size: int) -> bytes:
    alphabet = b"abcxyz019 :-_\r\n\x00$*+"
    return bytes(rng.choice(alphabet) for _ in range(size))


def _reply(rng: random.Random, depth: int = 0) -> bytes:
    kinds = ["+", "-", ":", ",", "#", "_", "(", "$", "=", "!", "$nil"]
    if depth < 4:
        kinds += ["*", "%", "~", ">", "|", "*nil", "*0"]
    kind = rng.choice(kinds)
    if kind in "+-(,":
        return kind.encode() + _word(rng, rng.randint(0, 12)).replace(b"\r\n", b"rn") + b"\r\n"
    if kind == ":":
        return b":%d\r\n" % rng.randint(-10**12, 10**12)
    if kind == "#":
        return b"#" + rng.choice([b"t", b"f"]) + b"\r\n"
    if kind == "_":
        return b"_\r\n"
    if kind in ("$", "=", "!"):
        body = _word(rng, rng.choice([0, 1, 5, 40, 300]))
        return b"%s%d\r\n%s\r\n" % (kind.encode(), len(body), body)
    if kind == "$nil":
        return b"$-1\r\n"
    if kind == "*nil":
        return b"*-1\r\n"
    if kind == "*0":
        return b"*0\r\n"
    count = rng.randint(1, 4)
    items = count * 2 if kind in "%|" else count
    return b"%s%d\r\n" % (kind.encode(), count) + b"".join(_reply(rng, depth + 1) for _ in range(items))


def _command(rng: random.Random) -> bytes:
    if rng.random() < 0.15:
        words = [b"".join(rng.choice([b"get", b"k", b"1", b"x"]) for _ in range(rng.randint(1, 3)))
                 for _ in range(rng.randint(0, 4))]
        return b" " * rng.randint(0, 2) + b"  ".join(words) + b"\r\n"
    if rng.random() < 0.05:
        return rng.choice([b"*0\r\n", b"*-1\r\n"])
    args = [_word(rng, rng.choice([0, 1, 3, 20, 200])) for _ in range(rng.randint(1, 6))]
    return resp.encode_command(args)


def _mutate(rng: random.Random, data: bytes) -> bytes:
    out = bytearray(data)
    for _ in range(rng.randint(1, 3)):
        if not out:
            break
        at = rng.randrange(len(out))
        roll = rng.random()
        if roll < 0.4:
            out[at] = rng.choice(b"0123456789-+_ *$%~>|:?\r\nA")
        elif roll < 0.7:
            del out[at]
        else:
            out.insert(at, rng.choice(b"0_ -\r\n$*9"))
    return bytes(out)


# --- the parity cases --------------------------------------------------------

@pytest.mark.parametrize("seed", range(40))
def test_replies_match_the_reference(seed: int) -> None:
    rng = random.Random(seed)
    for _ in range(25):
        stream = b"".join(_reply(rng) for _ in range(rng.randint(1, 6)))
        out = _assert_same("replies", _cut(rng, stream))
        assert b"".join(raw for raw, _ in out) == stream


@pytest.mark.parametrize("seed", range(40))
def test_commands_match_the_reference(seed: int) -> None:
    rng = random.Random(1000 + seed)
    for _ in range(25):
        stream = b"".join(_command(rng) for _ in range(rng.randint(1, 6)))
        _assert_same("commands", _cut(rng, stream))


@pytest.mark.parametrize("seed", range(60))
def test_broken_streams_fail_the_same_way(seed: int) -> None:
    rng = random.Random(5000 + seed)
    for _ in range(25):
        replies = _mutate(rng, b"".join(_reply(rng) for _ in range(rng.randint(1, 4))))
        _assert_same("replies", _cut(rng, replies))
        commands = _mutate(rng, b"".join(_command(rng) for _ in range(rng.randint(1, 4))))
        _assert_same("commands", _cut(rng, commands))


LENGTHS = [
    b"3", b"03", b"+3", b"-1", b"-0", b" 3", b"3 ", b"\t3\x0b", b"\x0c3\n", b"1_2", b"1__2", b"_1", b"1_", b"-_1",
    b"+", b"-", b"", b" ", b"3x", b"3\x00", b"0x3", b"\xd9\xa3", b"1" * 4300, b"1" * 4301, b"9" * 30,
    b"-" + b"9" * 30, b"536870912", b"536870913", b"1048576", b"1048577", b"524288", b"524289", b"- 1",
]


@pytest.mark.parametrize("length", LENGTHS, ids=lambda v: repr(v[:12]))
@pytest.mark.parametrize("kind", [b"$", b"*", b"%", b"=", b">"])
def test_length_grammar_matches_int(kind: bytes, length: bytes) -> None:
    body = b"$1\r\nx\r\n" * 3 if kind in b"*%>" else b"abc\r\n"
    _assert_same("replies", [kind + length + b"\r\n" + body + b"+OK\r\n"])


@pytest.mark.parametrize("length", LENGTHS, ids=lambda v: repr(v[:12]))
def test_command_lengths_match_int(length: bytes) -> None:
    _assert_same("commands", [b"*" + length + b"\r\n$3\r\nGET\r\n$1\r\nk\r\n*1\r\n$4\r\nPING\r\n"])
    _assert_same("commands", [b"*1\r\n$" + length + b"\r\nabc\r\n*1\r\n$4\r\nPING\r\n"])


@pytest.mark.parametrize("method", ["replies", "commands"])
def test_a_line_with_no_end_fails_past_64_kib_as_the_reference(method: str) -> None:
    first = b"+" if method == "replies" else b"G"
    for size in (64 * 1024 - 2, 64 * 1024, 64 * 1024 + 1, 64 * 1024 + 2, 70_000):
        _assert_same(method, [first + b"a" * size])
        _assert_same(method, [first + b"a" * (size // 2), b"a" * (size - size // 2)])
        _assert_same(method, [first + b"a" * size, b"\r\n"])
    # A long line whose end is already held is a line, as in the reference.
    _assert_same(method, [first + b"a" * 80_000 + b"\r\n"])


def test_limits_match_the_reference() -> None:
    _assert_same("replies", [b"$536870913\r\n"])
    _assert_same("replies", [b"*1048577\r\n"])
    _assert_same("replies", [b"%524289\r\n"])
    _assert_same("replies", [b"|524288\r\n"])
    _assert_same("commands", [b"*1048577\r\n"])
    _assert_same("commands", [b"*1\r\n$536870913\r\n"])
    _assert_same("commands", [b"*1\r\n$-1\r\n"])
    _assert_same("commands", [b"*2\r\n$1\r\nx\r\n:1\r\n"])
    _assert_same("replies", [b"?3\r\n"])
    _assert_same("replies", [b"?3"])


def test_commands_before_an_error_are_returned_first() -> None:
    stream = resp.encode_command([b"GET", b"a"]) + b"*1\r\n:1\r\n" + resp.encode_command([b"GET", b"b"])
    out = _assert_same("commands", [stream])
    assert out == [[b"GET", b"a"], ("error", "command arguments must be bulk strings")]


# --- what only the compiled framers do ---------------------------------------

def test_a_reply_nested_deeper_than_python_recursion_is_found() -> None:
    depth = 20_000
    stream = b"*1\r\n" * depth + b":7\r\n" + b"+OK\r\n"
    parser = resp.reply_parser()
    parser.feed(stream)
    assert list(parser.replies()) == [(stream[:-5], False), (b"+OK\r\n", False)]


def test_a_reply_fed_a_byte_at_a_time_resumes() -> None:
    rng = random.Random(7)
    stream = b"".join(_reply(rng) for _ in range(200))
    parser = resp.reply_parser()
    got: List[bytes] = []
    for i in range(len(stream)):
        parser.feed(stream[i:i + 1])
        got.extend(raw for raw, _ in parser.replies())
    assert b"".join(got) == stream
    assert parser.pending() == 0


def test_breaking_off_leaves_the_rest_for_the_next_loop() -> None:
    for make, method, stream in (
        (resp.command_parser, "commands", resp.encode_command([b"A"]) + resp.encode_command([b"B"])),
        (resp.reply_parser, "replies", b"+A\r\n>1\r\n+B\r\n:3\r\n"),
    ):
        parser = make()
        parser.feed(stream)
        first = next(iter(getattr(parser, method)()))
        rest = list(getattr(parser, method)())
        assert len(rest) == 2 if method == "replies" else len(rest) == 1
        assert first in ([b"A"], (b"+A\r\n", False))
    pushes = resp.reply_parser()
    pushes.feed(b">2\r\n+message\r\n+x\r\n+OK\r\n")
    assert [push for _, push in pushes.replies()] == [True, False]


def test_a_large_reply_gives_its_buffer_back() -> None:
    parser = resp.reply_parser()
    body = b"x" * (3 << 20)
    payload = b"$%d\r\n%s\r\n" % (len(body), body)
    for i in range(0, len(payload), 65536):
        parser.feed(payload[i:i + 65536])
        for raw, _ in parser.replies():
            assert raw == payload
    parser.feed(b"+OK\r\n")
    assert list(parser.replies()) == [(b"+OK\r\n", False)]


def test_feed_takes_any_bytes_like_object() -> None:
    parser = resp.command_parser()
    parser.feed(bytearray(b"*1\r\n$4\r\nPI"))
    parser.feed(memoryview(b"NG\r\n"))
    assert list(parser.commands()) == [[b"PING"]]


def test_the_error_class_is_the_one_given() -> None:
    from motet_resp import CommandParser, ReplyParser

    class Mine(ValueError):
        pass

    for cls, method, data in ((ReplyParser, "replies", b"?\r\n"), (CommandParser, "commands", b"*x\r\n")):
        parser = cls(Mine)
        parser.feed(data)
        with pytest.raises(Mine):
            list(getattr(parser, method)())
    with pytest.raises(TypeError):
        ReplyParser("not a class")  # type: ignore[arg-type]


def test_a_reply_parser_that_failed_fails_again_the_same_way() -> None:
    parser = resp.reply_parser()
    parser.feed(b"*2\r\n:1\r\n?\r\n")
    for _ in range(2):
        with pytest.raises(ProtocolError, match="unknown RESP type byte 63"):
            list(parser.replies())

