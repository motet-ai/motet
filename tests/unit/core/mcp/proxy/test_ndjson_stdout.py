"""
Motet - MCP Stdio NDJSON Reader Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-09-23

Description:
    Unit tests for NdjsonLineReader: chunk spanning, leftover messages,
    lines larger than StreamReader.readline()'s 1 MiB cap, and the
    safety ceiling.

Dependencies:
    - motet.core.mcp.proxy.ndjson_stdout: NdjsonLineReader and NdjsonLineTooLong under test
    - _ChunkedReader: an async read(n) source that splits bytes across chunks;
      asyncio.StreamReader with a 1 MiB limit for the readline-cap case

Usage:
    pytest tests/unit/core/mcp/proxy/test_ndjson_stdout.py -q

Notes:
    - readline() returns the line without its newline, a partial line at
      EOF, and b"" once the source is drained.
    - An over-long line raises NdjsonLineTooLong and is discarded; the reader
      resyncs at the next newline.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from motet.core.mcp.proxy.ndjson_stdout import (
    NdjsonLineReader,
    NdjsonLineTooLong,
)


class _ChunkedReader:
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = list(chunks)

    async def read(self, n: int) -> bytes:
        if not self._chunks:
            return b""
        chunk = self._chunks.pop(0)
        if len(chunk) <= n:
            return chunk
        self._chunks.insert(0, chunk[n:])
        return chunk[:n]


@pytest.mark.asyncio
async def test_readline_joins_chunks_until_newline() -> None:
    reader = NdjsonLineReader(
        _ChunkedReader([b'{"a":', b"1}\n", b'{"b":2}\n']),
        chunk_size=4,
    )
    assert await reader.readline() == b'{"a":1}'
    assert await reader.readline() == b'{"b":2}'
    assert await reader.readline() == b""


@pytest.mark.asyncio
async def test_two_messages_in_one_chunk() -> None:
    reader = NdjsonLineReader(_ChunkedReader([b"one\ntwo\n"]))
    assert await reader.readline() == b"one"
    assert await reader.readline() == b"two"


@pytest.mark.asyncio
async def test_eof_returns_partial_without_newline() -> None:
    reader = NdjsonLineReader(_ChunkedReader([b'{"partial":true}']))
    assert await reader.readline() == b'{"partial":true}'
    assert await reader.readline() == b""


@pytest.mark.asyncio
async def test_survives_streamreader_one_mib_readline_limit() -> None:
    limit = 1024 * 1024
    stream = asyncio.StreamReader(limit=limit)
    payload = b'{"x":"' + (b"a" * (limit + 256)) + b'"}'
    stream.feed_data(payload + b"\n")
    stream.feed_eof()

    with pytest.raises(ValueError, match="longer than limit"):
        await stream.readline()

    stream = asyncio.StreamReader(limit=limit)
    stream.feed_data(payload + b"\n")
    stream.feed_eof()
    line = await NdjsonLineReader(stream).readline()
    parsed = json.loads(line)
    assert len(parsed["x"]) == limit + 256


@pytest.mark.asyncio
async def test_max_line_discards_and_resyncs() -> None:
    reader = NdjsonLineReader(
        _ChunkedReader([b"aaaa\n", b"ok\n"]),
        max_line_bytes=2,
    )
    with pytest.raises(NdjsonLineTooLong) as exc:
        await reader.readline()
    assert exc.value.max_line_bytes == 2
    assert await reader.readline() == b"ok"
