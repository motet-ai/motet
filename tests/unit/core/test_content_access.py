"""
Motet - Content access check tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-24

Description:
    The one check on reading a person's content: the owner and a project
    share are ordinary reads; an admin's read stands on
    an open case that covers the item or on a reason of 5 to 500
    characters, under ``with_reason`` only; under ``off`` an admin reads
    nothing and someone with no standing is told the item does not exist.
    A grant counts only while open, for its holder, inside its scope. Every
    read but the owner's writes one strict access row naming the reader,
    whose data, the basis, the grant, the item and the reason; a project
    share's is file activity, not an exception.

Dependencies:
    - pytest; motet.core.privacy.access, motet.core.privacy.grants

Usage:
    pytest tests/unit/core/test_content_access.py -q
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List

import pytest

from motet.core.privacy.access import (
    Access, AccessBasis, AccessRefused, Item, ItemKind, Reader, RefusalWhy, content_access, ordinary_access,
    record_access,
)
from motet.core.privacy.grants import Grant, GrantKind
from motet.core.tenancy.admin_data_access import AdminDataAccess

NOW = datetime(2026, 10, 24, 12, 0, tzinfo=timezone.utc)
WITH_REASON = AdminDataAccess.WITH_REASON
OFF = AdminDataAccess.OFF


def _file(owner: str = "ada", *, shared: bool = False, project: str = "default") -> Item:
    return Item(ItemKind.FILE, "art-1", owner_id=owner, tenant_id="acme", project_id=project, shared=shared)


def _case(holder: str = "admin", **fields: Any) -> Grant:
    values: Dict[str, Any] = {
        "grant_id": "case-1", "tenant_id": "acme", "kind": GrantKind.CASE_ACCESS, "holder_id": holder,
        "granted_by": holder, "starts_at": NOW - timedelta(hours=1), "ends_at": NOW + timedelta(days=7),
        "case_id": "case-1", "reason": "Departure review",
    }
    values.update(fields)
    return Grant(**values)


ADMIN = Reader(principal_id="admin", project_id="default", admin=True)
COLLEAGUE = Reader(principal_id="grace", project_id="default")


def test_the_owner_and_a_project_share_are_ordinary_reads() -> None:
    assert ordinary_access(Reader("ada", "default"), _file()) == Access(AccessBasis.OWNER)
    assert ordinary_access(COLLEAGUE, _file(shared=True)) == Access(AccessBasis.PROJECT_SHARE)
    assert ordinary_access(Reader("grace", "other"), _file(shared=True)) is None  # shared with another project
    assert ordinary_access(COLLEAGUE, _file()) is None
    assert not Access(AccessBasis.OWNER).recorded and Access(AccessBasis.PROJECT_SHARE).recorded
    assert not Access(AccessBasis.PROJECT_SHARE).exceptional and Access(AccessBasis.CASE).exceptional


def test_someone_with_no_standing_is_told_it_does_not_exist() -> None:
    with pytest.raises(AccessRefused) as refused:
        content_access(COLLEAGUE, _file(), setting=WITH_REASON, reason="I would like to see it")
    assert refused.value.why is RefusalWhy.NOT_YOURS


def test_an_admin_reads_on_a_reason_of_five_to_five_hundred_characters() -> None:
    access = content_access(ADMIN, _file(), setting=WITH_REASON, reason="  Ticket   4411  ")
    assert access == Access(AccessBasis.REASON, reason="Ticket 4411")
    for reason in (None, "no", "x" * 501):
        with pytest.raises(AccessRefused) as refused:
            content_access(ADMIN, _file(), setting=WITH_REASON, reason=reason)
        assert refused.value.why is RefusalWhy.REASON_NEEDED


def test_an_open_case_covering_the_item_is_the_basis() -> None:
    access = content_access(ADMIN, _file(), setting=WITH_REASON, grants=[_case(people=("ada",))], now=NOW)
    assert access == Access(AccessBasis.CASE, grant_id="case-1", reason="Departure review")


@pytest.mark.parametrize("grant", [
    _case(people=("grace",)),                       # covers someone else
    _case(project_id="other"),                      # another project
    _case(tenant_id="globex"),                      # another organization
    _case(ends_at=NOW - timedelta(minutes=1)),      # past its end
    _case(ended_at=NOW - timedelta(minutes=1)),     # closed early
    _case(starts_at=NOW + timedelta(minutes=1)),    # not started
    _case(holder="someone-else"),                   # another admin's case
    _case(kind=GrantKind.REVIEWER),                 # a reviewer never reads files
])
def test_a_grant_counts_only_open_for_its_holder_inside_its_scope(grant: Grant) -> None:
    with pytest.raises(AccessRefused) as refused:
        content_access(ADMIN, _file(), setting=WITH_REASON, grants=[grant], now=NOW)
    assert refused.value.why is RefusalWhy.REASON_NEEDED


def test_a_case_held_by_someone_no_longer_an_admin_opens_nothing() -> None:
    former = Reader(principal_id="admin", project_id="default", admin=False)
    with pytest.raises(AccessRefused) as refused:
        content_access(former, _file(), setting=WITH_REASON, grants=[_case()], now=NOW)
    assert refused.value.why is RefusalWhy.NOT_YOURS


def test_under_off_an_admin_reads_nothing_even_with_a_case() -> None:
    with pytest.raises(AccessRefused) as refused:
        content_access(ADMIN, _file(), setting=OFF, grants=[_case()], reason="Ticket 4411", now=NOW)
    assert refused.value.why is RefusalWhy.ADMIN_ACCESS_OFF
    assert content_access(Reader("ada", "default"), _file(), setting=OFF).basis is AccessBasis.OWNER


def test_every_read_but_the_owners_writes_one_strict_access_row(monkeypatch: pytest.MonkeyPatch) -> None:
    rows: List[Dict[str, Any]] = []
    monkeypatch.setattr("motet.core.audit.events.record_api_action",
                        lambda envelope, strict=False: rows.append({**envelope, "strict": strict}))
    record_access(Access(AccessBasis.OWNER), Reader("ada", "default"), _file(), action="api.file_view")
    assert rows == []
    record_access(Access(AccessBasis.PROJECT_SHARE), COLLEAGUE, _file(shared=True), action="api.file_download")
    (shared,) = rows
    assert (shared["principal_id"], shared["subject_id"], shared["access_basis"], shared["command_type"]) == (
        "grace", "ada", "project_share", "api.file_download")
    rows.clear()
    record_access(Access(AccessBasis.CASE, grant_id="case-1", reason="Departure review"), ADMIN, _file(),
                  action="api.file_view")
    (row,) = rows
    assert row["strict"] is True and row["command_type"] == "api.file_view"
    assert (row["principal_id"], row["subject_id"], row["access_basis"], row["grant_id"], row["item_ref"]) == (
        "admin", "ada", "case", "case-1", "file:art-1")
    assert row["tenant_id"] == "acme" and row["project_id"] == "default" and row["detail"] == "Departure review"


def test_a_row_that_cannot_be_written_stops_the_read(monkeypatch: pytest.MonkeyPatch) -> None:
    def _down(envelope: Dict[str, Any], strict: bool = False) -> None:
        raise RuntimeError("audit stream down")

    monkeypatch.setattr("motet.core.audit.events.record_api_action", _down)
    with pytest.raises(RuntimeError):
        record_access(Access(AccessBasis.REASON, reason="Ticket 4411"), ADMIN, _file(), action="api.file_view")
