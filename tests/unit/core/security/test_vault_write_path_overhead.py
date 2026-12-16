"""
Motet - Vault per-call Valkey overhead tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    A vault read touches only the row's copy and its access counters (no
    per-credential audit list), and a vault write takes no distributed lock
    and registers nothing: the record write is one atomic Postgres
    statement and the generation-guarded invalidation keeps the Valkey copy
    correct for concurrent writers. Importing the module installs no signal
    handlers.

Dependencies:
    - tests.fixtures.memory_vault: a vault service on MemoryRedis
    - motet.core.security.vault_service: the service under test

Usage:
    pytest tests/unit/core/security/test_vault_write_path_overhead.py -q

Notes:
    - The import check runs in a fresh interpreter so this process's signal
      table is not the one inspected.
"""

from __future__ import annotations

import subprocess
import sys
import textwrap
from typing import Any, List

from motet.core.security.vault_service import (
    CredentialAccessRequest,
    CredentialScope,
    CredentialType,
)
from tests.fixtures.memory_vault import memory_vault


def _store(service: Any, credential_id: str = "k1", value: str = "v1") -> bool:
    return service.store_credential(
        credential_id=credential_id, credential_data={"api_key": value},
        credential_type=CredentialType.API_KEY, scope=CredentialScope.TENANT,
        principal_id="p1", tenant_id="acme",
    )


def _keys(redis: Any) -> List[str]:
    return sorted(redis.scan_iter(match="*"))


def test_a_read_writes_nothing_to_valkey_but_its_copy(monkeypatch) -> None:
    service, redis = memory_vault(monkeypatch)
    assert _store(service)
    response = service.retrieve_credential(
        CredentialAccessRequest(principal_id="p1", tenant_id="acme", credential_key="k1"))
    assert response.success is True
    assert not [k for k in _keys(redis) if "vault:audit" in k or "vault:access" in k]


def test_store_and_delete_take_no_lock_and_register_none(monkeypatch) -> None:
    from motet.core.security import vault_service as vault_module

    service, redis = memory_vault(monkeypatch)
    written: List[str] = []
    for name in ("set", "sadd"):
        original = getattr(redis, name)

        def _spy(key: str, *args: Any, _original: Any = original, **kwargs: Any) -> Any:
            written.append(key)
            return _original(key, *args, **kwargs)

        monkeypatch.setattr(redis, name, _spy)
    locks: List[str] = []
    monkeypatch.setattr(vault_module, "acquire_distributed_lock_sync",
                        lambda *a, **k: locks.append(a[1]) or None, raising=False)
    assert _store(service)
    assert service.delete_credential("k1", principal_id="p1", tenant_id="acme")
    assert locks == []
    assert "vault:active_locks" not in written
    assert not [k for k in written if k.startswith("lock:")]


def test_a_write_still_succeeds_while_another_writer_is_mid_write(monkeypatch) -> None:
    """Last commit wins in the record; the invalidation after it leaves no stale copy."""
    service, redis = memory_vault(monkeypatch)
    assert _store(service, value="first")
    record = service.record
    original_put = record.put

    def _put_with_a_racing_writer(row: Any, *, if_absent: bool = False) -> bool:
        record.put = original_put
        assert _store(service, value="racer")  # another writer lands inside this one's write
        return original_put(row, if_absent=if_absent)

    monkeypatch.setattr(record, "put", _put_with_a_racing_writer)
    assert _store(service, value="last")
    response = service.retrieve_credential(
        CredentialAccessRequest(principal_id="p1", tenant_id="acme", credential_key="k1"))
    assert response.credential_data == {"api_key": "last"}


def test_importing_the_vault_installs_no_signal_handlers() -> None:
    script = textwrap.dedent("""
        import signal
        before = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)}
        import motet.core.security.vault_service  # noqa: F401
        after = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)}
        raise SystemExit(0 if before == after else 1)
    """)
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stderr[-2000:]
