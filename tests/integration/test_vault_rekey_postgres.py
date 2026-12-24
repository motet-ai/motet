"""
Motet - Every vault row sealed again under another master key (integration)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-17

Description:
    ``motet.core.security.vault_rekey`` on a real Postgres: every row opens
    with the new key only and keeps its other columns, a check writes
    nothing, a row that does not open or a failure partway leaves every row
    as it was, a second run finishes, and the command answers without a key
    in what it prints.

Dependencies:
    - psycopg and the test stack's Postgres
    - motet.core.audit.migrate: the vault's table

Usage:
    docker-compose -f tests/docker-compose.test.yml run --rm test-runner \
        python -m pytest tests/integration/test_vault_rekey_postgres.py -q

Notes:
    - It reseals the whole table, so it makes a database of its own and
      drops it: the stack's other rows are never touched.
"""

from __future__ import annotations

import io
import json
import os
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterator
from urllib.parse import urlsplit, urlunsplit

import pytest

pytestmark = [pytest.mark.integration]

PG = os.environ.get("MOTET_VAULT_DATABASE_URL", "") or os.environ.get("MOTET_POSTGRES_URL", "")
if not PG:
    pytest.skip("No Postgres URL (run in the Docker test stack)", allow_module_level=True)

psycopg = pytest.importorskip("psycopg")

from motet.core.security import vault_rekey  # noqa: E402
from motet.core.security.vault_record import PostgresVaultRecord, VaultRow  # noqa: E402
from motet.core.security.vault_service import StoredRow, VaultEncryption, row_binding  # noqa: E402

OLD, NEW = VaultEncryption("the-old-master-key-of-the-test"), VaultEncryption("the-new-master-key-of-the-test")
ROWS = 2500  # more than two batches


@pytest.fixture(scope="module")
def dsn() -> Iterator[str]:
    from motet.core.audit.migrate import upgrade

    name = f"vault_rekey_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(PG, autocommit=True) as admin:
        admin.execute(f"CREATE DATABASE {name}")
    url = urlunsplit(urlsplit(PG)._replace(path=f"/{name}"))
    try:
        upgrade(url)
        yield url
    finally:
        with psycopg.connect(PG, autocommit=True) as admin:
            admin.execute(f"DROP DATABASE {name} WITH (FORCE)")


@pytest.fixture()
def rows(dsn: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    monkeypatch.setenv("MOTET_VAULT_DATABASE_URL", dsn)
    monkeypatch.setenv("MOTET_VAULT_MASTER_KEY", NEW.master_key)
    record = PostgresVaultRecord(dsn)
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("TRUNCATE vault.credentials")
    soon = datetime.now(timezone.utc) + timedelta(hours=1)
    for n in range(ROWS):
        home = "motet" if n % 10 == 0 else f"org-{n % 7}"
        metadata = {"principal_id": "alice", "scope": "principal", "created_at": "2026-12-01T00:00:00"}
        expires = soon if n % 5 == 0 else datetime(2026, 1, 1, tzinfo=timezone.utc) if n == 3 else None
        record.put(VaultRow(home=home, credential_id=f"c{n}", metadata=metadata, expires_at=expires,
                            encrypted_data=OLD.encrypt_credential({"token": f"t{n}", "n": n}, row_binding(home, f"c{n}", metadata))))
    record._pool.close()
    yield dsn


def _all(dsn: str) -> Dict[str, Any]:
    with psycopg.connect(dsn) as conn:
        return {row[1]: row for row in conn.execute(
            "SELECT home, credential_id, encrypted_data, metadata, expires_at, created_at, updated_at FROM vault.credentials")}


def _opens(dsn: str, key: VaultEncryption) -> int:
    opened = 0
    for home, credential_id, sealed, metadata, *_ in _all(dsn).values():
        binding = StoredRow.of(home, credential_id, metadata, sealed).binding
        try:
            assert key.decrypt_credential(sealed, binding)["token"] == f"t{credential_id[1:]}"
            opened += 1
        except RuntimeError:
            pass
    return opened


def test_every_row_opens_with_the_new_key_only_and_keeps_the_rest(rows: str) -> None:
    before = _all(rows)
    assert vault_rekey.reseal(OLD, NEW, write=False) == {
        "rows": ROWS, "resealed": 0, "already": 0, "from_key": OLD.key_id, "to_key": NEW.key_id}
    assert _all(rows) == before
    assert vault_rekey.reseal(OLD, NEW, write=True)["resealed"] == ROWS
    after = _all(rows)
    assert (_opens(rows, NEW), _opens(rows, OLD)) == (ROWS, 0)  # expired rows included
    assert all(after[c][:2] == before[c][:2] and after[c][3:] == before[c][3:] for c in before)
    again = vault_rekey.reseal(OLD, NEW, write=True)
    assert (again["resealed"], again["already"]) == (0, ROWS)
    assert vault_rekey.run("status", {}) == {"keys": {NEW.key_id: ROWS}, "stack_key": NEW.key_id}


def test_a_row_that_does_not_open_is_named_and_nothing_moves(rows: str) -> None:
    with psycopg.connect(rows, autocommit=True) as conn:  # its access fields changed outside the vault
        conn.execute("UPDATE vault.credentials SET metadata = jsonb_set(metadata, '{principal_id}', '\"mallory\"') "
                     "WHERE credential_id = 'c2400'")
    before = _all(rows)
    for write in (False, True):
        with pytest.raises(vault_rekey.RekeyRefused, match="1 vault rows do not open.*/c2400"):
            vault_rekey.reseal(OLD, NEW, write=write)
    assert _all(rows) == before


def test_a_failure_partway_leaves_every_row_under_the_old_key(rows: str, monkeypatch: pytest.MonkeyPatch) -> None:
    real, calls = NEW.encrypt_credential, []

    def _dies(data: Dict[str, Any], binding: str) -> str:
        calls.append(binding)
        if len(calls) > ROWS - 10:
            raise KeyboardInterrupt
        return real(data, binding)

    monkeypatch.setattr(NEW, "encrypt_credential", _dies)
    with pytest.raises(KeyboardInterrupt):
        vault_rekey.reseal(OLD, NEW, write=True)
    assert _opens(rows, OLD) == ROWS


def test_rows_of_both_keys_all_end_under_the_new_one(rows: str) -> None:
    record = PostgresVaultRecord(rows)
    record.put(VaultRow(home="org-1", credential_id="c9999", metadata={"scope": "tenant"}, expires_at=None,
                        encrypted_data=NEW.encrypt_credential({"token": "t9999"}, row_binding("org-1", "c9999", {"scope": "tenant"}))))
    record._pool.close()
    done = vault_rekey.reseal(OLD, NEW, write=True)
    assert (done["resealed"], done["already"]) == (ROWS, 1) and _opens(rows, NEW) == ROWS + 1


def test_the_command_reads_the_keys_from_stdin_and_prints_none(rows: str, monkeypatch: pytest.MonkeyPatch, capfd: Any) -> None:
    def _call(action: str, keys: Dict[str, str]) -> Dict[str, Any]:
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(keys)))
        code = vault_rekey.main([action])
        out = capfd.readouterr()
        assert OLD.master_key not in out.out + out.err and NEW.master_key not in out.out + out.err
        line = out.out.strip().splitlines()[-1]
        assert line.startswith("VAULT_REKEY ")
        report = json.loads(line.split(" ", 1)[1])
        assert code == (0 if report["ok"] else 1)
        return report

    assert not _call("apply", {"from": "some-other-key-altogether", "to": NEW.master_key})["ok"]
    assert not _call("apply", {"to": NEW.master_key})["ok"]
    assert _call("apply", {"from": OLD.master_key, "to": NEW.master_key})["resealed"] == ROWS
