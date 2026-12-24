"""
Motet - Principal cut-off tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-18

Description:
    The record the API reads for every principal a token authenticates: a
    disabled principal is refused, a token issued before the principal was
    signed out or last enabled is refused, one organization's cut-offs are
    no other's, the read is one person's row cached for that person, and a
    failed read is an error. ``disable_person`` and ``enable_person``
    change the user-grant store and the record together, in the order that
    leaves a half-made change refused.

Dependencies:
    - motet.core.security.principal_cutoffs: the code under test
    - tests.fixtures.identity_providers.MemoryCutoffRecord (the autouse ``memory_records`` installs it)
    - tests.fixtures.memory_redis.MemoryRedis: the user-grant store in memory

Usage:
    pytest tests/unit/core/security/test_principal_cutoffs.py -q
"""

from __future__ import annotations

import time
from contextlib import nullcontext
from typing import Any, Dict, List, Tuple

import pytest

from motet.core.security import principal_cutoffs as cutoffs
from motet.core.security import user_grant_revocations as revocations
from motet.core.security.principal_cutoffs import Cutoff
from tests.fixtures.memory_redis import MemoryRedis, mark_records_whole

pytestmark = pytest.mark.unit

PERSON = "idp:portal:user-1"


@pytest.fixture()
def grants(monkeypatch: pytest.MonkeyPatch) -> MemoryRedis:
    store = mark_records_whole(MemoryRedis())
    monkeypatch.setattr(revocations, "_redis", lambda: store)
    return store


def test_a_disabled_principal_is_refused_whatever_credential_it_holds(grants: MemoryRedis) -> None:
    now = time.time()
    assert cutoffs.token_refusal("acme", PERSON, issued_at=now) is None
    assert cutoffs.disable_person("acme", PERSON, actor="admin-1") is True
    assert cutoffs.token_refusal("acme", PERSON, issued_at=now - 60) == cutoffs.REFUSAL_DISABLED
    assert cutoffs.token_refusal("acme", PERSON, issued_at=now + 60) == cutoffs.REFUSAL_DISABLED
    assert cutoffs.token_refusal("acme", PERSON, issued_at=None) == cutoffs.REFUSAL_DISABLED  # no issue time
    assert revocations.principal_refusal("acme", PERSON) == "principal_disabled"
    # Nobody else, and nobody of another organization, is cut off by it.
    assert cutoffs.token_refusal("acme", "idp:portal:user-2", issued_at=now) is None
    assert cutoffs.token_refusal("globex", PERSON, issued_at=now) is None
    assert cutoffs.disable_person("acme", PERSON, actor="admin-1") is False


def test_enabling_lets_in_only_tokens_issued_after_it(grants: MemoryRedis) -> None:
    held = time.time() - 30
    cutoffs.disable_person("acme", PERSON, actor="admin-1")
    assert cutoffs.enable_person("acme", PERSON, actor="admin-1") is True
    assert revocations.principal_refusal("acme", PERSON) is None
    assert cutoffs.token_refusal("acme", PERSON, issued_at=held) == cutoffs.REFUSAL_REVOKED
    assert cutoffs.token_refusal("acme", PERSON, issued_at=time.time() + 1) is None
    # A credential with no issue time cannot be told from one made since: it works again.
    assert cutoffs.token_refusal("acme", PERSON, issued_at=None) is None
    # Enabling someone who was never disabled cuts nothing off.
    assert cutoffs.enable_person("acme", "idp:portal:user-2", actor="admin-1") is False
    assert cutoffs.token_refusal("acme", "idp:portal:user-2", issued_at=held) is None


def test_signing_a_person_out_refuses_what_they_hold_and_leaves_them_enabled(grants: MemoryRedis) -> None:
    held = time.time() - 30
    cutoffs.sign_out_person("acme", "user-7", actor="admin-1")
    assert cutoffs.token_refusal("acme", "user-7", issued_at=held) == cutoffs.REFUSAL_REVOKED
    assert cutoffs.token_refusal("acme", "user-7", issued_at=time.time() + 1) is None
    assert revocations.principal_refusal("acme", "user-7") is None  # their commands were never stopped
    assert cutoffs.token_refusal("globex", "user-7", issued_at=held) is None
    # Signing out a disabled person leaves them disabled.
    cutoffs.disable_person("acme", PERSON, actor="admin-1")
    cutoffs.sign_out_person("acme", PERSON, actor="admin-1")
    assert cutoffs.token_refusal("acme", PERSON, issued_at=time.time() + 60) == cutoffs.REFUSAL_DISABLED


def test_the_read_is_one_persons_row_cached_for_that_person(
        grants: MemoryRedis, memory_records: Dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    record = memory_records["principal_cutoffs"]
    clock = [1000.0]
    monkeypatch.setattr(cutoffs.time, "monotonic", lambda: clock[0])
    for _ in range(5):
        assert cutoffs.token_refusal("acme", PERSON, issued_at=1) is None
    assert record.reads == 1  # a person with no row is remembered too
    assert cutoffs.token_refusal("acme", "idp:portal:user-2", issued_at=1) is None
    assert record.reads == 2
    # Another process disabled them: this one sees it once its copy is CUTOFF_CACHE_SECONDS old.
    record.rows[("acme", PERSON)] = Cutoff(True)
    assert cutoffs.token_refusal("acme", PERSON, issued_at=1) is None
    clock[0] += cutoffs.CUTOFF_CACHE_SECONDS
    assert cutoffs.token_refusal("acme", PERSON, issued_at=1) == cutoffs.REFUSAL_DISABLED
    assert cutoffs.token_refusal("acme", "idp:portal:user-2", issued_at=1) is None
    assert record.reads == 4
    # A change made in this process is seen at once, and drops nobody else's answer.
    cutoffs.enable_person("acme", PERSON, actor="admin-1")
    assert cutoffs.token_refusal("acme", PERSON, issued_at=time.time() + 5) is None
    assert record.reads == 5
    assert cutoffs.token_refusal("acme", "idp:portal:user-2", issued_at=1) is None and record.reads == 5
    assert cutoffs.CUTOFF_CACHE_SECONDS == 5.0


def test_the_cache_holds_a_bounded_number_of_people(
        memory_records: Dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    clock = [1000.0]
    monkeypatch.setattr(cutoffs.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(cutoffs, "CUTOFF_CACHE_ENTRIES", 3)
    for n in range(3):
        cutoffs.person_cutoff("acme", f"user-{n}")
    clock[0] += cutoffs.CUTOFF_CACHE_SECONDS  # those three are stale: a fourth person drops them
    cutoffs.person_cutoff("acme", "user-3")
    assert set(cutoffs._cache) == {("acme", "user-3")}
    for n in range(4, 7):  # all fresh and full: everything goes, and the newest is kept
        cutoffs.person_cutoff("acme", f"user-{n}")
    assert len(cutoffs._cache) <= 3 and ("acme", "user-6") in cutoffs._cache


def test_a_read_that_fails_is_an_error_never_a_pass(grants: MemoryRedis, memory_records: Dict[str, Any]) -> None:
    memory_records["principal_cutoffs"].fail = RuntimeError("catalog down")
    with pytest.raises(RuntimeError):
        cutoffs.token_refusal("acme", PERSON, issued_at=time.time())


def test_a_half_made_change_leaves_the_person_refused_somewhere(
        grants: MemoryRedis, memory_records: Dict[str, Any]) -> None:
    record = memory_records["principal_cutoffs"]
    # Disabling: commands stop first, so a record that cannot be written leaves them stopped.
    record.fail = RuntimeError("catalog down")
    with pytest.raises(RuntimeError):
        cutoffs.disable_person("acme", PERSON, actor="admin-1")
    assert revocations.principal_refusal("acme", PERSON) == "principal_disabled"
    record.fail = None
    assert cutoffs.disable_person("acme", PERSON, actor="admin-1") is False  # the retry finishes it
    assert cutoffs.token_refusal("acme", PERSON, issued_at=time.time()) == cutoffs.REFUSAL_DISABLED
    # Enabling: the record first, so a store that cannot be written leaves commands refused.
    record.fail = RuntimeError("catalog down")
    with pytest.raises(RuntimeError):
        cutoffs.enable_person("acme", PERSON, actor="admin-1")
    assert revocations.principal_refusal("acme", PERSON) == "principal_disabled"
    assert record.rows[("acme", PERSON)].disabled is True


class _Cursor:
    """A cursor that records each statement and answers a read with ``rows``."""

    def __init__(self) -> None:
        self.calls: List[Tuple[str, Tuple[Any, ...]]] = []
        self.rows: List[Tuple[Any, ...]] = []
        self.connection = self

    def transaction(self) -> Any:
        return nullcontext()

    def execute(self, sql: str, params: Any = ()) -> None:
        self.calls.append((" ".join(sql.split()), tuple(params)))

    def fetchall(self) -> List[Tuple[Any, ...]]:
        return self.rows


class _Pool:
    def __init__(self) -> None:
        self.cursor = _Cursor()

    def run(self, op: str, fn: Any) -> Any:
        return fn(self.cursor)


def test_the_postgres_record_reads_one_row_by_its_key() -> None:
    pool = _Pool()
    record = cutoffs.PostgresPrincipalCutoffRecord(pool)  # type: ignore[arg-type]
    assert record.cutoff("acme", PERSON) is None
    read, params = pool.cursor.calls[-1]
    assert read.endswith("FROM catalog.principal_cutoffs WHERE tenant_id = %s AND principal_id = %s")
    assert params == ("acme", PERSON)
    pool.cursor.rows = [(True, None)]
    assert record.cutoff("acme", PERSON) == Cutoff(True, None)
    pool.cursor.rows = [(False, 1765000000.5)]
    assert record.cutoff("acme", PERSON) == Cutoff(False, 1765000000.5)


def test_each_postgres_write_also_drops_the_rows_no_live_token_is_older_than() -> None:
    pool = _Pool()
    record = cutoffs.PostgresPrincipalCutoffRecord(pool)  # type: ignore[arg-type]
    record.disable("acme", PERSON, actor="admin-1")
    prune, upsert = pool.cursor.calls[-2:]
    assert prune[0].startswith("DELETE FROM catalog.principal_cutoffs WHERE NOT disabled AND revoked_before <=")
    assert prune[1] == (cutoffs.CUTOFF_KEEP_SECONDS,) and cutoffs.CUTOFF_KEEP_SECONDS > cutoffs.MAX_TOKEN_SECONDS
    assert "ON CONFLICT (tenant_id, principal_id) DO UPDATE SET disabled = true" in upsert[0]
    assert upsert[1] == ("acme", PERSON, "admin-1")
    record.enable("acme", PERSON, actor="admin-2")
    update = pool.cursor.calls[-1]
    assert update[0].startswith("UPDATE catalog.principal_cutoffs SET disabled = false, revoked_before = now()")
    assert update[0].endswith("AND disabled") and update[1] == ("admin-2", "acme", PERSON)
    record.revoke("acme", PERSON, actor="admin-3")
    revoke = pool.cursor.calls[-1]
    assert "VALUES (%s, %s, false, now(), %s)" in revoke[0]
    assert "DO UPDATE SET revoked_before = now()" in revoke[0] and "disabled =" not in revoke[0].split("DO UPDATE")[1]
    assert len([call for call in pool.cursor.calls if call[0].startswith("DELETE")]) == 3
