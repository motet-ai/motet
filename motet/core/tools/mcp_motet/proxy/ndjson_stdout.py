"""
Motet - MCP Stdio NDJSON Reader

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-09-08

Description:
    Read newline-delimited JSON-RPC from an MCP server stdout StreamReader
    without asyncio's readline() line cap. MCP stdio is one JSON object per
    line; a Playwright screenshot can be several megabytes of base64 on that
    single line. StreamReader.readline() raises when the line exceeds
    limit (1 MiB for Playwright), the proxy drops the response, and the
    worker waits until the 30s MCP client timeout.

Dependencies:
    - asyncio: StreamReader.read() for chunked stdout
    - typing: Protocol for any async read(n) source

Usage:
    from motet.core.tools.mcp_motet.proxy.ndjson_stdout import NdjsonLineReader

    reader = NdjsonLineReader(process.stdout)
    line = await reader.readline()
    if not line:
        # EOF

Notes:
    - Framing stays MCP NDJSON (split on ``\\n``). This only avoids
      StreamReader.readuntil / readline LimitOverrunError.
    - Chunk size is 64 KiB. A 32 MiB ceiling stops a runaway child from
      filling RAM; the next newline resyncs.
    - Leftover bytes after a newline stay in the reader for the next call.
      Handshake and the live stdout loop must share one reader per pipe.
"""

from __future__ import annotations

from typing import Protocol

_DEFAULT_CHUNK_SIZE = 65536
_DEFAULT_MAX_LINE_BYTES = 32 * 1024 * 1024


class AsyncByteReader(Protocol):
    """Minimal stdout surface: asyncio.StreamReader or a test double."""

    async def read(self, n: int) -> bytes: ...


class NdjsonLineTooLong(ValueError):
    """One MCP stdout line exceeded the safety ceiling."""

    def __init__(self, size_bytes: int, max_line_bytes: int) -> None:
        self.size_bytes = size_bytes
        self.max_line_bytes = max_line_bytes
        super().__init__(
            f"MCP stdout line exceeded {max_line_bytes} bytes (saw {size_bytes})"
        )


class NdjsonLineReader:
    """Accumulate ``read()`` chunks and yield one NDJSON line at a time."""

    def __init__(
        self,
        reader: AsyncByteReader,
        *,
        chunk_size: int = _DEFAULT_CHUNK_SIZE,
        max_line_bytes: int = _DEFAULT_MAX_LINE_BYTES,
    ) -> None:
        if chunk_size < 1:
            raise ValueError("chunk_size must be >= 1")
        if max_line_bytes < 1:
            raise ValueError("max_line_bytes must be >= 1")
        self._reader = reader
        self._chunk_size = chunk_size
        self._max_line_bytes = max_line_bytes
        self._buf = bytearray()

    async def readline(self) -> bytes:
        """Return the next line without the trailing newline. ``b''`` is EOF."""
        while True:
            newline_at = self._buf.find(b"\n")
            if newline_at >= 0:
                if newline_at > self._max_line_bytes:
                    del self._buf[: newline_at + 1]
                    raise NdjsonLineTooLong(newline_at, self._max_line_bytes)
                line = bytes(self._buf[:newline_at])
                del self._buf[: newline_at + 1]
                return line
            if len(self._buf) > self._max_line_bytes:
                seen = len(self._buf)
                await self._discard_through_newline()
                raise NdjsonLineTooLong(seen, self._max_line_bytes)
            chunk = await self._reader.read(self._chunk_size)
            if not chunk:
                if not self._buf:
                    return b""
                line = bytes(self._buf)
                self._buf.clear()
                return line
            self._buf.extend(chunk)

    async def _discard_through_newline(self) -> None:
        """Drop the current oversized line so the next message can be read."""
        while True:
            newline_at = self._buf.find(b"\n")
            if newline_at >= 0:
                del self._buf[: newline_at + 1]
                return
            self._buf.clear()
            chunk = await self._reader.read(self._chunk_size)
            if not chunk:
                return
            self._buf.extend(chunk)


__all__ = [
    "AsyncByteReader",
    "NdjsonLineReader",
    "NdjsonLineTooLong",
]
