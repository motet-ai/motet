"""
Motet - Seat Protocol Marker Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-03

Description:
    Protocol markers from the guest go to the console and to the host's
    slot channel: ``_mark`` prints the line, then POSTs it to MARKER_URL
    with a one-second timeout; without a route to the host it only prints;
    MARKER_URL sits next to IDENTITY_URL. A boot failure's marker names the
    innermost frame, and for a source with NUL bytes the files on the import
    path that read back with NULs.

Dependencies:
    - motet.core.seat.entry: _mark, MARKER_URL, IDENTITY_URL
    - urllib.request.urlopen, monkeypatched to a BytesIO response with
      status 204 or to raise URLError
    - capsys: the console side of the marker

Usage:
    pytest tests/unit/seat/test_seat_markers.py -q

Notes:
    - Nothing listens; the fake urlopen records (url, method, data, timeout)
      and the test asserts the exact tuple.
    - A failed POST is silent by design: the console line is the contract
      the host waits on, the channel is a second copy.
"""

from __future__ import annotations

import io
import urllib.error
from typing import Any

import pytest

from motet.core.seat import entry


class _Response(io.BytesIO):
    status = 204

    def __enter__(self) -> "_Response":
        return self

    def __exit__(self, *exc: Any) -> None:
        return None


def test_mark_prints_then_posts_the_line_to_the_slot_channel(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    posted: list = []

    def _urlopen(req, timeout=None):
        posted.append((req.full_url, req.get_method(), req.data, timeout))
        return _Response()

    monkeypatch.setattr(entry.urllib.request, "urlopen", _urlopen)
    entry._mark("MCP_MANAGER_SERVING manager_id=mcp-tenant-acme seconds=0.8")
    assert capsys.readouterr().out.strip() == "MCP_MANAGER_SERVING manager_id=mcp-tenant-acme seconds=0.8"
    assert posted == [(entry.MARKER_URL, "POST", b"MCP_MANAGER_SERVING manager_id=mcp-tenant-acme seconds=0.8", 1.0)]


def test_mark_without_a_host_only_prints(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    def _urlopen(req, timeout=None):
        raise urllib.error.URLError("no route to host")

    monkeypatch.setattr(entry.urllib.request, "urlopen", _urlopen)
    entry._mark("QUIESCED sockets_closed")
    assert capsys.readouterr().out.strip() == "QUIESCED sockets_closed"


def test_marker_url_lives_next_to_the_identity_file() -> None:
    assert entry.MARKER_URL == entry.IDENTITY_URL.rsplit("/", 1)[0] + "/marker"


def test_a_nul_byte_import_failure_names_the_file(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "nul_module_for_seat_test.py").write_bytes(b"x = 1\x00\n")
    (tmp_path / "clean_module_for_seat_test.py").write_bytes(b"x = 1\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    try:
        import nul_module_for_seat_test  # noqa: F401
    except SyntaxError as exc:
        site = entry._failure_site(exc)
    else:
        pytest.fail("a source with NUL bytes imported")
    assert "at=" in site
    assert f"nul_sources={tmp_path / 'nul_module_for_seat_test.py'}" in site
    assert "clean_module_for_seat_test" not in site


def test_other_failures_name_only_the_frame() -> None:
    try:
        raise RuntimeError("no identity")
    except RuntimeError as exc:
        site = entry._failure_site(exc)
    assert site.startswith(" at=") and "nul_sources" not in site
