"""
Motet - Unit tests for warming a tenant's seats from the platform container

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    ``python -m motet.core.distributed.seats.warm TENANT...`` sends
    ``core.ensure_tenant_seat`` for each tenant to the platform role and
    prints one ``SEAT_WARM_OK`` / ``SEAT_WARM_FAILED`` line per tenant, which
    ``motet local up`` relays.

Dependencies:
    - pytest
    - motet.core.distributed.seats.warm

Usage:
    pytest tests/unit/distributed/test_seat_warm.py

Notes:
    - ``warm_tenant`` is patched: no invoker, no Valkey.
"""

from __future__ import annotations

from typing import Any, Dict

import pytest

from motet.core.distributed.seats import warm


def test_each_tenant_gets_one_line_and_a_failure_does_not_stop_the_rest(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    def _warm(tenant_id: str, **_kw: Any) -> Dict[str, Any]:
        if tenant_id == "globex":
            raise RuntimeError("no domain")
        return {"worker_id": f"core_{tenant_id}"}

    monkeypatch.setattr(warm, "warm_tenant", _warm)
    assert warm.main(["acme", "globex", "operator"]) == 1
    lines = [ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("SEAT_WARM")]
    assert lines[0].startswith("SEAT_WARM_OK tenant_id=acme worker_id=core_acme elapsed_s=")
    assert lines[1] == "SEAT_WARM_FAILED tenant_id=globex error=no domain"
    assert lines[2].startswith("SEAT_WARM_OK tenant_id=operator")


def test_no_tenant_is_a_usage_error() -> None:
    assert warm.main([]) == 2


@pytest.mark.parametrize("result,expected", [
    ({"status": "completed", "result": {"status": "success", "data": {"worker_id": "core_a"}}}, {"worker_id": "core_a"}),
    ({"status": "success", "data": {"worker_id": "core_b"}}, {"worker_id": "core_b"}),
    ({"status": "completed", "result": "lost"}, {}),
    (None, {}),
])
def test_the_ensure_answer_is_read_from_either_wrapper(result: Any, expected: Dict[str, Any]) -> None:
    assert warm._envelope_data(result) == expected
