"""
Motet - Webhooks CLI tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    ``motet webhooks`` calls ``/api/v1/webhooks``: ``create`` prints the
    URL and a generated secret once, ``disable`` PATCHes ``enabled``, and
    ``send`` posts a body signed as a generic source's sender signs it.

Dependencies:
    - motet_sdk.cli.webhooks: the group
    - motet_sdk.webhooks: verifying what ``send`` signed

Usage:
    pytest tests/unit/cli/test_webhooks_cli.py -q
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest
from click.testing import CliRunner

from motet_sdk.cli.webhooks import webhooks_group

SOURCE = {"name": "orders", "kind": "generic", "enabled": True, "url": "http://x/api/v1/events/orders?tenant_id=acme",
          "event_kinds": "webhook.orders.<type>", "accepted": 0, "refused": 0, "duplicates": 0}


class _Resp:
    def __init__(self, payload: Any, status: int = 200) -> None:
        self._payload, self.status_code, self.text = payload, status, str(payload)

    def json(self) -> Any:
        return self._payload


def test_create_disable_and_send(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: List[Dict[str, Any]] = []

    def fake(method: str, url: str, **kwargs: Any) -> _Resp:
        calls.append({"method": method, "url": url, **kwargs})
        if method == "POST":
            return _Resp({**SOURCE, "secret": "whsec_generated"})
        return _Resp({**SOURCE, "enabled": kwargs.get("json", {}).get("enabled", True)})

    monkeypatch.setattr("motet_sdk.cli.webhooks.api_request", fake)
    monkeypatch.setattr("motet_sdk.cli.webhooks.get_api_headers", lambda: {})
    runner = CliRunner()
    out = runner.invoke(webhooks_group, ["create", "orders", "--kind", "generic", "--api-url", "http://x"])
    assert out.exit_code == 0 and "whsec_generated" in out.output and "shown once" in out.output
    assert calls[0]["json"]["kind"] == "generic"
    assert "disabled" in runner.invoke(webhooks_group, ["disable", "orders", "--api-url", "http://x"]).output

    sent: Dict[str, Any] = {}

    def post(url: str, params: Any = None, data: bytes = b"", headers: Any = None, timeout: Any = None) -> _Resp:
        sent.update(url=url, params=params, data=data, headers=headers)
        return _Resp({"accepted": True})

    monkeypatch.setattr("requests.post", post)
    out = runner.invoke(webhooks_group, ["send", "orders", "--tenant-id", "acme", "--secret", "s3cret-0123456789abc",
                                         "--type", "order.created", "--data", '{"id": 1}', "--api-url", "http://x"])
    assert out.exit_code == 0 and sent["url"] == "http://x/api/v1/events/orders" and sent["params"] == {"tenant_id": "acme"}
    from motet_sdk.webhooks import verify

    assert verify("generic", "s3cret-0123456789abc", sent["headers"], sent["data"]).event_type == "order_created"
