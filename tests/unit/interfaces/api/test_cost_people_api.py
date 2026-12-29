"""
Motet - Cost API per-person spend tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    ``GET /api/v1/cost/people``: the range it accepts (UTC days, 31 at
    most), the filters it passes to the cost record, paging by cursor, the
    rows it answers (ids and figures, no names: the people directory is
    never read), and its refusals. The record's
    own query (``usage_record.people_spend``) is checked against the SQL it
    sends and the rows it returns.

Dependencies:
    - fastapi.testclient: the router without a database
    - motet.interfaces.api.v1.cost: the router under test
    - motet.core.cost.usage_record: the query under test

Usage:
    pytest tests/unit/interfaces/api/test_cost_people_api.py -q
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from motet.core.cost import usage_record
from motet.core.types import Principal
from motet.interfaces.api.shared.auth import get_authenticated_principal
from motet.interfaces.api.v1 import cost as cost_api

MEMBER = Principal(id="service-account:billing", roles=[], tenant_id="acme")
PATH = "/api/v1/cost/people"
PEOPLE = [{"principal_id": f"idp:portal:u{n}", "cost_usd": n / 10, "requests": n, "unpriced_requests": 0,
           "total_tokens": n * 100} for n in range(1, 6)]


class _Service:
    """Stands in for the cost tracking service: keeps what it was asked and answers from ``PEOPLE``."""

    def __init__(self) -> None:
        self.calls: List[Dict[str, Any]] = []
        self.fail = False

    def get_people_spend(self, tenant_id: str, start: str, end: str, *, provider: Optional[str],
                         principal_id: Optional[str], after: Optional[str], limit: int) -> Dict[str, Any]:
        if self.fail:
            raise RuntimeError("no database")
        self.calls.append({"tenant_id": tenant_id, "start": start, "end": end, "provider": provider,
                           "principal_id": principal_id, "after": after, "limit": limit})
        rows = [row for row in PEOPLE if after is None or row["principal_id"] > after]
        return {"people": rows[:limit],
                "totals": {"people": len(PEOPLE), "cost_usd": 1.5, "requests": 15, "total_tokens": 1500}}


@pytest.fixture()
def service(monkeypatch: pytest.MonkeyPatch) -> _Service:
    stub = _Service()
    monkeypatch.setattr("motet.core.cost.get_cost_tracking_service", lambda: stub)

    async def _names(tenant_ids: Any, ids: Any) -> Dict[str, Any]:
        raise AssertionError("the per-person cost read answers ids only: it never reads the people directory")

    monkeypatch.setattr(cost_api, "resolve_principals", _names)
    return stub


def _client(principal: Principal = MEMBER) -> TestClient:
    app = FastAPI()
    app.include_router(cost_api.router)
    app.dependency_overrides[get_authenticated_principal] = lambda: principal
    return TestClient(app)


def test_a_range_and_a_provider_reach_the_record_and_the_answer_has_ids_and_figures_only(service: _Service) -> None:
    answer = _client().get(PATH, params={"from": "2026-12-01", "to": "2026-12-31", "provider": "portal"})
    assert answer.status_code == 200, answer.text
    body = answer.json()
    assert service.calls == [{"tenant_id": "acme", "start": "2026-12-01", "end": "2026-12-31", "provider": "portal",
                              "principal_id": None, "after": None, "limit": 101}]
    assert (body["tenant_id"], body["from"], body["to"]) == ("acme", "2026-12-01", "2026-12-31")
    assert [p["principal_id"] for p in body["people"]] == [f"idp:portal:u{n}" for n in range(1, 6)]
    assert body["people"][0] == {"principal_id": "idp:portal:u1", "cost_usd": 0.1, "requests": 1,
                                 "unpriced_requests": 0, "total_tokens": 100}
    assert (body["total_people"], body["total_cost_usd"], body["total_requests"], body["total_tokens"]) == (
        5, 1.5, 15, 1500)
    assert body["next_cursor"] is None


def test_pages_follow_the_cursor_to_the_last_person(service: _Service) -> None:
    client = _client()
    seen: List[str] = []
    cursor: Optional[str] = None
    for _ in range(4):
        params = {"limit": 2, **({"cursor": cursor} if cursor else {})}
        body = client.get(PATH, params=params).json()
        seen += [p["principal_id"] for p in body["people"]]
        cursor = body["next_cursor"]
        if not cursor:
            break
    assert seen == [row["principal_id"] for row in PEOPLE]
    assert [call["after"] for call in service.calls] == [None, "idp:portal:u2", "idp:portal:u4"]


def test_no_dates_reads_today_in_utc_and_one_date_reads_that_day(service: _Service) -> None:
    client = _client()
    client.get(PATH)
    client.get(PATH, params={"from": "2026-12-05", "principal_id": "idp:portal:u3"})
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    assert (service.calls[0]["start"], service.calls[0]["end"]) in ((today, today),)
    assert (service.calls[1]["start"], service.calls[1]["end"], service.calls[1]["principal_id"]) == (
        "2026-12-05", "2026-12-05", "idp:portal:u3")


@pytest.mark.parametrize("params, said", [
    ({"from": "12/01/2026"}, "YYYY-MM-DD"),
    ({"from": "2026-12-10", "to": "2026-12-01"}, "before"),
    ({"from": "2026-11-01", "to": "2026-12-02"}, "31 days at most"),
    ({"provider": "Portal!"}, "identity provider"),
    ({"cursor": "\u00e9"}, "cursor"),
])
def test_a_bad_range_provider_or_cursor_is_refused_before_the_record_is_read(service: _Service, params: Dict[str, str],
                                                                             said: str) -> None:
    answer = _client().get(PATH, params=params)
    assert answer.status_code == 400, answer.text
    assert said in answer.json()["detail"] and service.calls == []


def test_another_organization_is_refused_and_a_page_over_the_limit_too(service: _Service) -> None:
    assert _client().get(PATH, params={"tenant_id": "globex"}).status_code == 403
    assert _client().get(PATH, params={"limit": 501}).status_code == 422
    assert service.calls == []


def test_an_unreadable_record_is_a_500_that_names_no_internals(service: _Service) -> None:
    service.fail = True
    answer = _client().get(PATH)
    assert (answer.status_code, answer.json()["detail"]) == (500, "The cost record could not be read")


class _Cursor:
    def __init__(self, rows: List[Any]) -> None:
        self.rows, self.sent = rows, []

    def execute(self, sql: str, params: Any = None) -> None:
        self.sent.append((sql, list(params)))

    def fetchall(self) -> List[Any]:
        return self.rows

    def fetchone(self) -> Any:
        return self.rows[0]


def test_the_record_groups_by_person_within_the_tenant_range_and_filters() -> None:
    start = datetime(2026, 12, 1, tzinfo=timezone.utc)
    end = datetime(2027, 1, 1, tzinfo=timezone.utc)
    cur = _Cursor([("idp:portal:u1", Decimal("0.25"), 4, 1, 900)])
    rows = usage_record.people_spend(cur, "acme", start, end, provider="portal", principal_id="idp:portal:u1",
                                     after="idp:portal:u0", limit=50)
    assert rows == [{"principal_id": "idp:portal:u1", "cost_usd": 0.25, "requests": 4, "unpriced_requests": 1,
                     "total_tokens": 900}]
    sql, params = cur.sent[0]
    assert "tenant_id = %s AND created_at >= %s AND created_at < %s" in sql
    assert "GROUP BY 1 ORDER BY 1 LIMIT %s" in sql and "principal_id LIKE %s" in sql
    assert params == ["acme", start, end, "idp:portal:u1", "idp:portal:%", "idp:portal:u0", 50]

    totals = _Cursor([(3, Decimal("1.5"), 12, 4000)])
    assert usage_record.people_spend_totals(totals, "acme", start, end) == {
        "people": 3, "cost_usd": 1.5, "requests": 12, "total_tokens": 4000}
    assert totals.sent[0][1] == ["acme", start, end]


def test_the_service_reads_whole_utc_days_both_ends_included() -> None:
    from contextlib import contextmanager

    from motet.core.cost import cost_tracking_service as cts

    seen: Dict[str, Any] = {}

    @contextmanager
    def _read(tenant_id: Optional[str], *, admin: bool = False):
        yield object()

    def _people(cur: Any, tenant_id: str, start: datetime, end: datetime, **kw: Any) -> List[Any]:
        seen.update(start=start, end=end, **kw)
        return []

    with patch.object(cts, "read_connection", _read), patch.object(cts, "people_spend", _people), \
            patch.object(cts, "people_spend_totals", lambda *a, **k: {}):
        cts.CostTrackingService.get_people_spend(object(), "acme", "2026-12-01", "2026-12-31", provider="portal")
    assert seen["start"] == datetime(2026, 12, 1, tzinfo=timezone.utc)
    assert seen["end"] == datetime(2027, 1, 1, tzinfo=timezone.utc)
    assert (seen["provider"], seen["after"], seen["limit"]) == ("portal", None, 100)
