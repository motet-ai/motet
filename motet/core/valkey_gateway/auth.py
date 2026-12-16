"""
Motet - Valkey gateway: who is connecting

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-01

Description:
    Turns a connection's ``AUTH <user> <password>`` into an ``Identity``:

    - a seat's vault lease (``sl_…``) with its seat id as the user:
      verified against the seat registry (the seat must be running and the
      lease live); the role and tenant come from the registry record;
    - in ``log`` mode only, a worker id with the password ``claim``: the
      tenant is the one routing trusts for that worker. This lets
      processes without a lease (local Compose workers, Docker seats in
      master-key mode) run through the gateway while its log is collected;
      it is never accepted in ``enforce`` mode;
    - on a gateway with tenant Valkeys of its own (split), ``fleet:<T>`` with
      tenant ``T``'s Valkey password: the platform's own processes reaching
      ``T``'s Valkey through the gateway of the host it runs on. The password
      is checked against the one the gateway reaches that Valkey with (its
      hand-off), in constant time; the identity reaches ``T``'s Valkey only.
      ``fleet-nowake:<T>`` is the same login for the platform's sweeps: it
      does not wake ``T``'s Valkey when it sleeps.

    ``still_valid`` re-checks a lease; the gateway calls it
    every ``recheck_seconds`` and closes the connection of a revoked seat.

    AUTH reads the platform's seat registry only and never a tenant's own
    Valkey.

Dependencies:
    - motet.core.distributed.seats.registry: verify_lease
    - motet.core.distributed.worker_tenancy / worker_readiness: claim mode
    - motet.core.distributed.seats.registry: a claim's seat record (an MCP server seat is never a worker)

Usage:
    auth = Authenticator(mode="log", tenant_password=lambda tenant_id: "…")
    ident = auth.authenticate("core_ab12cd34", "sl_…")   # Identity or None
    fleet = auth.authenticate("fleet:acme", "<acme's Valkey password>")
    fleet_tenant("fleet-nowake:acme")   # "acme": the tenant a fleet login names, before any check

Notes:
    - Roles without Valkey access (``workspace``) are refused. An MCP server
      seat is the ``mcp_server`` role: its own stream link's keys and
      nothing else (``rules.MCP_SERVER_RULES``).
    - A bundle seat's lease yields role ``bundle`` with the bundle id from its
      registry record.
    - Registry reads are synchronous; the server runs them in an executor.
    - A fleet identity's seat id is its user (``fleet:<T>``), so
      ``still_valid`` re-checks it like a lease: a Valkey that left this host
      (its hand-off withdrawn) closes its fleet connections here.
"""

from __future__ import annotations

import hmac
from typing import Callable, Optional

import structlog

from .rules import FLEET_NOWAKE_SOURCE, FLEET_ROLE, MCP_SERVER_ROLE, Identity

logger = structlog.get_logger(__name__)

LEASE_PREFIX = "sl_"
CLAIM_PASSWORD = "claim"
# A platform process's login for one tenant's Valkey: ``fleet:<tenant>``.
FLEET_PREFIX = "fleet:"
# The same for a login that may not wake a sleeping tenant Valkey (the platform's sweeps).
FLEET_NOWAKE_PREFIX = "fleet-nowake:"
# A media seat and a device broker seat run the worker runtime for their tenant: the worker rules.
_ROLE_BY_REGISTRY = {"worker": "worker", "bundle": "bundle", "media": "worker",
                     "device_broker": "worker", MCP_SERVER_ROLE: MCP_SERVER_ROLE}


def fleet_tenant(user: str) -> Optional[str]:
    """The tenant a fleet login names (``fleet:<T>``, ``fleet-nowake:<T>``); None for any other user.

    The name alone, unchecked: where a connection is placed among a host's
    gateway processes, never who it is.
    """
    user = (user or "").strip()
    for prefix in (FLEET_PREFIX, FLEET_NOWAKE_PREFIX):
        if user.startswith(prefix):
            return user[len(prefix):]
    return None


class Authenticator:
    def __init__(self, mode: str, *, tenant_password: Optional[Callable[[str], str]] = None) -> None:
        """``tenant_password`` names the password the gateway reaches a tenant's Valkey with ("" when
        none runs here); None: this gateway reaches no tenant Valkey and refuses every fleet login."""
        self.mode = mode
        self.tenant_password = tenant_password

    def authenticate(self, user: str, password: str) -> Optional[Identity]:
        user = (user or "").strip()
        password = password or ""
        try:
            if user.startswith(FLEET_PREFIX):
                return self._fleet(user[len(FLEET_PREFIX):], password)
            if user.startswith(FLEET_NOWAKE_PREFIX):
                return self._fleet(user[len(FLEET_NOWAKE_PREFIX):], password, prefix=FLEET_NOWAKE_PREFIX)
            if password.startswith(LEASE_PREFIX):
                return self._lease(user, password)
            if password == CLAIM_PASSWORD and self.mode == "log" and user:
                return self._claim(user)
        except Exception as exc:
            logger.error("valkey_gateway_auth_error", user=user, error=str(exc), exc_info=True)
        return None

    def still_valid(self, ident: Identity, password: str) -> bool:
        if ident.source == "claim":
            return True
        return self.authenticate(ident.seat_id, password) is not None

    def _fleet(self, tenant_id: str, password: str, *, prefix: str = FLEET_PREFIX) -> Optional[Identity]:
        from motet.core.distributed.tenant_keys import is_platform_tenant_id

        if not tenant_id or self.tenant_password is None or is_platform_tenant_id(tenant_id):
            return None
        expected = self.tenant_password(tenant_id)
        if not expected or not hmac.compare_digest(expected.encode(), password.encode()):
            return None
        source = FLEET_NOWAKE_SOURCE if prefix == FLEET_NOWAKE_PREFIX else "fleet"
        return Identity(seat_id=f"{prefix}{tenant_id}", tenant_id=tenant_id, role=FLEET_ROLE, source=source)

    def _lease(self, user: str, token: str) -> Optional[Identity]:
        from motet.core.distributed.seats.registry import get_seat_registry

        session = get_seat_registry().verify_lease(token)
        if session is None or session.seat_id != user:
            return None
        from motet.core.distributed.tenant_keys import is_platform_tenant_id

        if is_platform_tenant_id(session.tenant_id):
            # The platform's own namespace is never a seat's tenant.
            logger.error("valkey_gateway_platform_tenant_lease_refused", seat_id=user)
            return None
        role = _ROLE_BY_REGISTRY.get(session.role)
        if role is None:
            logger.warning("valkey_gateway_role_refused", seat_id=user, role=session.role)
            return None
        if role == MCP_SERVER_ROLE:
            # A seat that serves its own stream link: its own streams and nothing else.
            return Identity(seat_id=user, tenant_id=session.tenant_id, role=role, source="lease")
        if role == "bundle":
            # Its rules name its bundle.
            if not session.bundle_id:
                logger.warning("valkey_gateway_bundle_seat_without_bundle", seat_id=user)
                return None
            return Identity(seat_id=user, tenant_id=session.tenant_id, role=role, source="lease",
                            bundle_id=session.bundle_id, namespace=session.namespace)
        return Identity(seat_id=user, tenant_id=session.tenant_id, role=role, source="lease")

    def _claim(self, worker_id: str) -> Optional[Identity]:
        from motet.core.distributed.seats.registry import get_seat_registry

        record = get_seat_registry().get(worker_id)
        if record is not None and record.role == MCP_SERVER_ROLE:
            # An MCP server seat is never a worker, whatever it claims to be.
            from motet.core.distributed.tenant_keys import is_platform_tenant_id

            tenant = "" if is_platform_tenant_id(record.tenant_id) else record.tenant_id
            return Identity(seat_id=worker_id, tenant_id=tenant, role=MCP_SERVER_ROLE, source="claim")
        from motet.core.distributed.worker_readiness import get_readiness_service
        from motet.core.distributed.worker_tenancy import MISMATCH, routing_tenant

        info = get_readiness_service().get_worker_info(worker_id)
        tenant = routing_tenant(worker_id, getattr(info, "assigned_tenant_id", None) if info else None)
        if not tenant or tenant in (MISMATCH, "unassigned"):
            tenant = ""
        return Identity(seat_id=worker_id, tenant_id=tenant, role="worker", source="claim")


__all__ = ["Authenticator", "CLAIM_PASSWORD", "FLEET_NOWAKE_PREFIX", "FLEET_PREFIX", "fleet_tenant"]
