"""
Motet - Valkey gateway

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-03

Description:
    ``motet-valkey-gateway``: the per-host proxy through which seats reach
    Valkey. A seat authenticates with its vault lease;
    every command is checked against a rule table written on today's key
    names; allowed commands go to Valkey on an upstream connection that
    serves only that client. Modes ``off`` / ``log`` / ``enforce``.

Dependencies:
    - server: the asyncio proxy; rules: identities and the rule table;
      commands: key extraction from the server's command metadata;
      auth: lease / claim authentication; resp: framing

Usage:
    python -m motet.core.valkey_gateway     # MOTET_VALKEY_GATEWAY_* env

Notes:
    - A seat's Redis URL points here: redis://<seat_id>:<lease>@<gateway>:6390/<db>.
"""

from typing import Any

# The package's names load on first use: the routing client imports
# ``commands`` and ``planes`` from here, and an eager ``server`` import would
# pull the Redis manager back in while the client is still loading.
_EXPORTS = {"Decision": "rules", "Identity": "rules", "RuleEngine": "rules",
            "Gateway": "server", "GatewayConfig": "server"}


def __getattr__(name: str) -> Any:
    module = _EXPORTS.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from importlib import import_module

    return getattr(import_module(f".{module}", __name__), name)


__all__ = ["Decision", "Gateway", "GatewayConfig", "Identity", "RuleEngine"]
