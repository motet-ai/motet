"""
Motet - Deploy History Names Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-23

Description:
    ``GET /api/v1/deploy/{bundle}/history`` names the people its entries
    name: beside the entries it returns ``principals``, the name and email
    the principal directory knows for each entry's ``by``, read in the
    tenant whose history it is. Manage's package history shows a person's
    name from it, and the id where the directory knows none.

Dependencies:
    - motet.interfaces.api.v1.deploy: the route, called directly
    - monkeypatched history read, Valkey client and principal directory lookup

Usage:
    pytest tests/unit/interfaces/api/test_deploy_history_names.py -q
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, Dict, List

import pytest

import motet.core.bundles.bundle_registry_ops as registry_ops
import motet.core.distributed.redis_manager as redis_manager
import motet.interfaces.api.shared.principals as principals_module
from motet.core.types import Principal
from motet.interfaces.api.shared.models import PrincipalLabel
from motet.interfaces.api.v1 import deploy as deploy_api

pytestmark = pytest.mark.unit

ACME_ADMIN = Principal(id="acme-admin", tenant_id="acme", roles=["tenant-admin"])


def test_history_names_the_people_its_entries_name(monkeypatch: pytest.MonkeyPatch) -> None:
    history = [
        {"event": "install", "at": 1, "by": "u-ada", "bundle": "gh-skills", "owner": "acme"},
        {"event": "upgrade", "at": 2, "by": "u-gone", "bundle": "gh-skills", "owner": "acme"},
    ]
    asked: List[Any] = []

    async def names(tenant_ids: Any, principal_ids: Any) -> Dict[str, PrincipalLabel]:
        asked.append((tenant_ids, sorted(set(principal_ids))))
        return {"u-ada": PrincipalLabel(principal_id="u-ada", display_name="Ada Lovelace", email="ada@acme.localhost")}

    monkeypatch.setattr(redis_manager, "get_sync_redis_client", lambda: object())
    monkeypatch.setattr(registry_ops, "_get_bundle_history", lambda _redis, _bundle, tenant_id=None: history)
    monkeypatch.setattr(principals_module, "resolve_principals", names)

    answer = asyncio.run(deploy_api.get_bundle_history("gh-skills", tenant_id=None, principal=ACME_ADMIN))
    body = json.loads(answer.body)

    assert body["history"] == history and body["total"] == 2
    # Read in the tenant whose history it is, for the ids the entries name.
    assert asked == [(["acme"], ["u-ada", "u-gone"])]
    assert body["principals"]["u-ada"]["display_name"] == "Ada Lovelace"
    # An id the directory does not know is left out: the page shows the id.
    assert "u-gone" not in body["principals"]
