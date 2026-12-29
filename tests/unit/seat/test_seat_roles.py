"""
Motet - Seat Role Protocol Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-24

Description:
    The guest's seat roles (``motet.core.seat.roles``) and the host agent's
    role table (``hosting/firecracker/.../bake/roles.py``) are two halves of
    one contract: for every role the guest runs, the identity role names
    and the console markers the host waits on must agree, the runtimes must
    log the table's strings, and ``entry.main`` must dispatch through the
    table.

Dependencies:
    - motet.core.seat.roles: ROLES, SeatRole, role_for_identity, WORKER,
      MCP_SERVER
    - motet_firecracker.bake.roles, imported from hosting/firecracker/src
      through a sys.path insert
    - motet.core.seat.entry.main, with _wait_identity and _apply_identity
      monkeypatched

Usage:
    pytest tests/unit/seat/test_seat_roles.py -q

Notes:
    - The host table is read from the checkout, not an installed package.
    - The comparison runs over the guest's roles: each must be in the
      host's table with the same identity role and markers. A role only
      the host's table names has no guest runtime and is not compared.
    - The marker test reads worker.py and mcp_server.py as text and looks
      for the table's strings, so a renamed marker cannot drift.
    - A fake role is inserted into ROLES with monkeypatch.setitem to prove
      the dispatch order: preload, apply identity, run.
    - An empty or missing identity role is the worker; an unknown one
      raises ValueError.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from motet.core.seat import roles as guest_roles

_HOST_SRC = Path(__file__).resolve().parents[3] / "hosting" / "firecracker" / "src"


def _host_roles():
    if str(_HOST_SRC) not in sys.path:
        sys.path.insert(0, str(_HOST_SRC))
    from motet_firecracker.bake import roles as host_roles

    return host_roles


def test_guest_and_host_role_tables_agree() -> None:
    host = _host_roles()
    assert set(guest_roles.ROLES) <= set(host.ROLES)  # every role the guest runs is one the host bakes
    assert "manager" not in guest_roles.ROLES
    for name, guest in guest_roles.ROLES.items():
        mine = host.ROLES[name]
        assert guest.identity_role == mine.identity_role, name
        assert guest.golden_marker == mine.golden_marker, name
        assert guest.serving_marker == mine.serving_marker, name
        assert guest.quiesce_marker == mine.quiesce_marker, name
        assert guest.has_volume == (mine.volume is not None), name


def test_guest_runtimes_print_the_markers_the_table_names() -> None:
    """The strings the runtimes log are the table's, so a marker rename cannot drift."""
    seat = Path(guest_roles.__file__).parent
    worker_src = (seat / "worker.py").read_text()
    assert not (seat / "manager.py").exists()
    assert guest_roles.WORKER.golden_marker in worker_src
    assert guest_roles.WORKER.quiesce_marker in worker_src
    mcp_server_src = (seat / "mcp_server.py").read_text()
    assert guest_roles.MCP_SERVER.serving_marker in mcp_server_src
    valkey_src = (seat / "valkey.py").read_text()
    assert "VALKEY.golden_marker" in valkey_src and "VALKEY.serving_marker" in valkey_src
    assert "VALKEY.quiesce_marker" in valkey_src and guest_roles.VALKEY.vault_access == "none"


def test_role_for_identity() -> None:
    assert guest_roles.role_for_identity("") is guest_roles.WORKER
    assert guest_roles.role_for_identity(None) is guest_roles.WORKER
    assert guest_roles.role_for_identity("mcp_server") is guest_roles.MCP_SERVER
    for unknown in ("inference", "mcp_manager"):
        with pytest.raises(ValueError, match="unknown seat role"):
            guest_roles.role_for_identity(unknown)


def test_main_dispatches_through_the_role_table(monkeypatch) -> None:
    from motet.core.seat import entry

    order: list[str] = []
    fake = guest_roles.SeatRole(
        name="fake", identity_role="fake", golden_marker="g", serving_marker="s", quiesce_marker="q",
        preload=lambda: order.append("preload"), run=lambda ident: order.append(f"run:{ident['seat_id']}") or 7,
    )
    monkeypatch.setitem(guest_roles.ROLES, "fake", fake)
    monkeypatch.setattr(entry, "_wait_identity", lambda: {"seat_id": "s1", "role": "fake"})
    monkeypatch.setattr(entry, "_apply_identity", lambda ident: order.append("apply"))
    assert entry.main() == 7
    assert order == ["preload", "apply", "run:s1"]


def test_the_host_reads_the_remote_version_marker_the_control_plane_writes() -> None:
    _host_roles()
    from motet_firecracker import config as host_config

    from motet.core.mcp.remote_servers import SEAT_MARKER_PREFIX, seat_marker

    assert host_config.REMOTE_SERVER_MARKER_PREFIX == SEAT_MARKER_PREFIX
    assert host_config.is_remote_server_marker(seat_marker("ab" * 32))
    assert not host_config.is_remote_server_marker("bundle-0123abcd.sqsh")
