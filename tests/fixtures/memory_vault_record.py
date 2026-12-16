"""
Motet - In-memory vault record for tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-04

Description:
    A dict-backed ``VaultRecord`` with the Postgres record's semantics:
    rows keyed by (home, credential_id), ``get`` / ``list_ids`` / ``locate``
    see live rows only, ``exists`` sees any row, ``put(if_absent=True)``
    inserts only a new row, ``locate`` answers the most recently written
    tenant row. Unit tests install one per test so the vault service has a
    record without Postgres.

Dependencies:
    - motet.core.security.vault_record: VaultRecord, VaultRow, is_live

Usage:
    from tests.fixtures.memory_vault_record import MemoryVaultRecord
    from motet.core.security.vault_record import set_vault_record
    record = MemoryVaultRecord()
    set_vault_record(record)

Notes:
    - ``calls`` counts operations by name, so a test can assert that a read
      was (or was not) served from the record.
"""

from __future__ import annotations

import itertools
from collections import Counter
from typing import Dict, List, Optional, Sequence, Tuple

from motet.core.security.vault_record import PLATFORM_HOME, VaultRecord, VaultRow, is_live


class MemoryVaultRecord(VaultRecord):
    def __init__(self) -> None:
        self.rows: Dict[Tuple[str, str], VaultRow] = {}
        self._written: Dict[Tuple[str, str], int] = {}
        self._clock = itertools.count(1)
        self.calls: Counter = Counter()

    def get(self, home: str, credential_id: str) -> Optional[VaultRow]:
        self.calls["get"] += 1
        row = self.rows.get((home, credential_id))
        return row if row is not None and is_live(row.expires_at) else None

    def put(self, row: VaultRow, *, if_absent: bool = False) -> bool:
        self.calls["put"] += 1
        key = (row.home, row.credential_id)
        if if_absent and key in self.rows:
            return False
        self.rows[key] = row
        self._written[key] = next(self._clock)
        return True

    def delete(self, home: str, credential_id: str) -> bool:
        self.calls["delete"] += 1
        self._written.pop((home, credential_id), None)
        return self.rows.pop((home, credential_id), None) is not None

    def delete_home(self, home: str) -> int:
        doomed = [key for key in self.rows if key[0] == home]
        for key in doomed:
            self.rows.pop(key)
            self._written.pop(key, None)
        return len(doomed)

    def list_ids(self, homes: Optional[Sequence[str]] = None) -> List[Tuple[str, str]]:
        self.calls["list"] += 1
        wanted = set(homes) if homes is not None else None
        return sorted(
            key for key, row in self.rows.items()
            if (wanted is None or key[0] in wanted) and is_live(row.expires_at)
        )

    def locate(self, credential_id: str) -> Optional[str]:
        self.calls["locate"] += 1
        found = [
            (self._written.get(key, 0), key[0]) for key, row in self.rows.items()
            if key[1] == credential_id and key[0] != PLATFORM_HOME and is_live(row.expires_at)
        ]
        return max(found)[1] if found else None

    def exists(self, home: str, credential_id: str) -> bool:
        self.calls["exists"] += 1
        return (home, credential_id) in self.rows


__all__ = ["MemoryVaultRecord"]
