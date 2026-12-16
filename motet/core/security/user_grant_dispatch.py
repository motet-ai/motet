"""
Motet - User grant dispatch: when a command gets a grant, and when it is re-minted

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-11

Description:
    The rules that attach user grants to commands on the platform side.

    - A root command (no command executing in this process) that the API
      or the platform worker dispatches for a product tenant's principal
      gets a grant minted for it: ``root`` is its own command id.
    - A scheduled fire gets one for the schedule's owner (``mint_for``).
    - Before a command with a grant is stored for dispatch, a grant with
      under two minutes left is verified and re-minted with the same claims,
      so a child never starts on a grant about to expire. A grant that does
      not verify is never re-signed. A seat cannot mint: it presents the
      grant with its lease to ``POST /api/v1/grants/exchange``.
    - A resumed slice whose grant expired while suspended is re-minted with
      the same claims when its suspend journal is live (``remint_for_resume``).
      So is one that resumes on another seat than the one its grant is bound
      to: the grant is moved to this seat's lease, which the exchange allows
      only to the seat the resume was enqueued to.
    - Before a command is stored for one worker, its grant is re-bound for
      that worker (``bind_for_target``): into a bundle seat, narrowed to the
      seat's bundle and bound to its lease; out of a bundle seat, bound to
      the target seat's lease, keeping the narrowing. A grant narrowed to one
      bundle never travels to another; a grant that cannot travel is dropped.
      A whole-fleet process reads the seat registry and mints; a seat asks
      the exchange (``target_seat_id``) and reuses the answer per grant and
      target. A seat that cannot read the target's roster row drops the
      grant (it may be a bundle seat).
    - An MCP request carries no grant: the worker that sends it reads the
      caller's credential under its own command's grant and hands the
      server its environment (``motet.core.mcp.stream_link_client``).

    Children inherit their parent's grant when they are built
    (``DistributedCommand._create_context``); nothing here copies grants.
    Only a whole-fleet process mints: a seat keeps what it was given.

Dependencies:
    - motet.core.security.user_grants: minting, the refresh test, unverified claims
    - motet.core.security.user_grant_keys: the signing ring
    - motet.core.config: MOTET_USER_GRANT_MODE (off | log | enforce), the platform default
    - motet.core.tenancy.tenant_domains: a tenant's own mode (cached record read)
    - motet.core.distributed.seats.registry: a target seat's role, bundle and lease hash

Usage:
    from motet.core.security.user_grant_dispatch import ensure_root_grant, refresh_if_due

    ensure_root_grant(command)   # the invoker, before routing a root command
    refresh_if_due(command)      # serialization, before the payload is stored
    fresh = refreshed_grant(grant, tenant_id="acme")   # a fresh grant, same claims and chain (raises if refused)

Notes:
    - ``mint_for(..., run_as_bundle=)`` marks the work as that bundle's
      service-principal work (the grant's ``runas``); every re-mint and
      binding keeps the mark.
    - Mode ``off`` (the default) mints nothing; ``log`` and ``enforce`` mint.
      The mode is per tenant: the tenant record's ``user_grant_mode`` when
      set, else MOTET_USER_GRANT_MODE (``user_grant_mode(tenant_id)``).
    - A seat backend starts a seat with ``seat_grant_settings(tenant_id)``:
      the tenant's mode and, when grants are on, the public keys.
    - A failure to mint is logged and the command runs without a grant: in
      ``log`` the missing grant is counted where it is checked; under
      ``enforce`` the check refuses it there.
    - The ``roles`` claim is the principal's roles as the API recorded them
      on the command (``metadata.principal_roles``).
    - Every mint and re-mint consults the revocation store
      (``user_grant_revocations``): a disabled principal or a revoked grant
      gets nothing new.
    - Every re-mint of the same claims keeps the chain's start
      (``root_iat``) and refuses a chain over a day old (``chain_too_old``):
      ``refreshed_grant`` (a command's refresh before dispatch), the
      exchange, and a re-bind for a target seat. Every re-mint keeps ``chain`` (the jti a
      revocation of the whole chain names). A resume re-mint restarts the
      clock, also for a grant with time left whose chain is past its day.
"""

from __future__ import annotations

from motet.core.distributed.tenant_keys import normalize_tenant_id
from typing import Any, Dict, Iterable, Optional, Tuple

import structlog

logger = structlog.get_logger(__name__)

_MODES = ("off", "log", "enforce")
_NO_GRANT_PRINCIPALS = ("system",)
SERVICE_PRINCIPAL_PREFIX = "service:"
_NO_GRANT_PREFIXES = ("seat:", SERVICE_PRINCIPAL_PREFIX)


def tenant_service_principal(tenant_id: str) -> str:
    """The principal of platform work done for ``tenant_id`` with no user behind it.

    A bundle reload, an unload or a claim the platform sends a tenant's seat
    is the platform's act, not a user's: it carries this principal, which
    expects no grant and can resolve no user's credentials.
    """
    tenant = normalize_tenant_id(tenant_id)
    if not tenant:
        raise ValueError("a tenant service principal needs a tenant id")
    return f"{SERVICE_PRINCIPAL_PREFIX}{tenant}"


def holds_no_roles(principal_id: Optional[str]) -> bool:
    """A seat or service principal: no user grant ever signs roles for it, so it holds none."""
    return str(principal_id or "").startswith(_NO_GRANT_PREFIXES)


def user_grant_mode(tenant_id: Optional[str] = None) -> str:
    """The user grant mode for ``tenant_id``: off, log or enforce.

    On a whole-fleet process (the API, the platform worker, the scheduler),
    the tenant's own ``user_grant_mode`` when its record sets one, else
    MOTET_USER_GRANT_MODE. A seat runs for one tenant and holds that tenant's
    mode in its environment (set from its wake payload), so it reads the
    environment. An unknown value reads as ``off``; a tenant record that
    cannot be read (logged by the lookup) falls back to the platform default.
    """
    import os

    mode = (os.environ.get("MOTET_USER_GRANT_MODE") or "off").strip().lower()
    mode = mode if mode in _MODES else "off"
    if not tenant_id or not _mints_here():
        return mode
    from motet.core.tenancy.tenant_domains import tenant_user_grant_mode

    return tenant_user_grant_mode(tenant_id) or mode


def seat_grant_settings(tenant_id: Optional[str] = None) -> Tuple[str, Optional[Dict[str, Any]]]:
    """What a seat backend hands a seat it starts for ``tenant_id``: the tenant's mode and the public keys.

    The mode is always given, ``off`` included, so a seat started after a
    switch back to ``off`` stops checking. The keys are given when grants
    are on; when they cannot be read the seat gets the mode without them
    (logged), and its checks fail rather than pass.
    """
    mode = user_grant_mode(tenant_id or None)
    if mode == "off":
        return mode, None
    try:
        from motet.core.security.user_grant_keys import grant_jwks

        return mode, grant_jwks()
    except Exception as exc:
        logger.error("seat_grant_keys_unavailable", tenant_id=tenant_id, error=str(exc),
                     error_type=type(exc).__name__, exc_info=True)
        return mode, None


def _mints_here() -> bool:
    from motet.core.workers.worker_assignment import serves_whole_fleet

    return serves_whole_fleet()


def grant_expected(tenant_id: Optional[str], principal_id: Optional[str]) -> bool:
    """A product tenant's user: not the platform, not a seat or a service principal."""
    if not tenant_id or not principal_id:
        return False
    from motet.core.distributed.tenant_keys import is_platform_tenant_id

    if is_platform_tenant_id(tenant_id):
        return False
    return principal_id not in _NO_GRANT_PRINCIPALS and not principal_id.startswith(_NO_GRANT_PREFIXES)


def _roles_of(command: Any) -> Iterable[str]:
    metadata = getattr(command.distributed_context, "metadata", None) or {}
    roles = metadata.get("principal_roles") if isinstance(metadata, dict) else None
    return [str(r) for r in roles or [] if r]


def needs_a_calling_grant(principal_id: Optional[str], tenant_id: Optional[str] = None) -> bool:
    """True when reading ``principal_id``'s credentials must wait for a call that carries its grant.

    With grants on, a process that is not handling a user's call (a timer, an
    event) does not read that user's credentials: it drops what it would have
    rebuilt and the next call rebuilds it under its grant.
    """
    return bool(principal_id) and user_grant_mode(tenant_id) != "off"


def mint_for(command: Any, *, principal_id: Optional[str] = None, run_as_bundle: Optional[str] = None,
             maker: Optional[str] = None) -> bool:
    """Attach a fresh grant naming ``command`` as the root; True when one was minted.

    ``run_as_bundle`` marks the work as that bundle's service-principal work
    (a schedule or event handler it runs as its ``run_as``): the grant's
    ``runas``, which is what lets the work use an organization entry shared
    with that principal. ``maker`` names who made the work when that is not
    the principal (a schedule made for another person): the grant's
    ``maker``, which refuses the work the principal's Lockbox entries.
    """
    ctx = command.distributed_context
    if not _mints_here() or user_grant_mode(ctx.tenant_id) == "off":
        return False
    principal = principal_id or ctx.principal_id
    if not grant_expected(ctx.tenant_id, principal):
        return False
    from motet.core.security.user_grant_revocations import principal_refusal

    refused = principal_refusal(ctx.tenant_id, principal)
    if refused:
        logger.warning("user_grant_mint_refused", tenant_id=ctx.tenant_id, command_id=command.command_id, reason=refused)
        return False
    try:
        from motet.core.security.user_grant_keys import grant_key_ring
        from motet.core.security.user_grants import mint_user_grant

        ctx.user_grant = mint_user_grant(
            grant_key_ring(), tenant_id=ctx.tenant_id, principal_id=principal, root=command.command_id,
            roles=_roles_of(command), run_as=run_as_bundle or None,
            maker=maker if maker and maker != principal else None,
        )
        return True
    except Exception as exc:
        logger.error("user_grant_mint_failed", tenant_id=ctx.tenant_id, command_id=command.command_id,
                     error=str(exc), error_type=type(exc).__name__)
        return False


def ensure_root_grant(command: Any) -> None:
    """Mint for a root command dispatched here without a grant; a child keeps what it inherited."""
    if getattr(command.distributed_context, "user_grant", None) is not None:
        return
    from motet.core.workers.invoker_context import get_current_command_id

    if get_current_command_id() is not None:
        return
    mint_for(command)


def _exchange_url() -> Optional[str]:
    """The API's grant exchange, beside the vault resolve URL a leased seat already has."""
    import os

    resolve = (os.environ.get("MOTET_VAULT_RESOLVE_URL") or "").strip()
    marker = "/api/v1/vault/resolve"
    return resolve[: resolve.index(marker)] + "/api/v1/grants/exchange" if marker in resolve else None


def _exchange_on_seat(grant: Any, *, resume_command_id: str = "", target_seat_id: str = "") -> Optional[Any]:
    """A seat's refresh, resume re-mint or re-bind for a target seat: present the grant with its lease; the fresh grant, or None."""
    import os

    import httpx

    from motet.core.security.user_grant_token import UserGrantToken

    url, lease = _exchange_url(), (os.environ.get("MOTET_VAULT_AUTH_TOKEN") or "").strip()
    if not url or not lease:
        return None
    body = {"grant": grant.reveal(), **({"resume_command_id": resume_command_id} if resume_command_id else {}),
            **({"target_seat_id": target_seat_id} if target_seat_id else {})}
    response = httpx.post(url, json=body, headers={"Authorization": f"Bearer {lease}"}, timeout=5.0)
    response.raise_for_status()
    return UserGrantToken(str(response.json()["grant"]))


def remint_for_resume(command: Any) -> None:
    """A resumed slice's grant, re-minted with the same claims when it expired while suspended or is bound elsewhere.

    A slice can resume on another seat than the one that suspended it, and a
    grant bound to that seat's lease does not hold on this one: it is moved
    to this process's lease (none on a platform process). Platform-signed and
    covered by the command's live suspend journal
    (``user_grant_check.journal_covers``); in-process on a platform process,
    through the exchange (``resume_command_id``) on a seat, which moves a
    grant only to the seat the resume was enqueued to. Anything else is left
    for the acceptance check to report.
    """
    ctx = command.distributed_context
    grant = getattr(ctx, "user_grant", None)
    if grant is None or int(getattr(ctx, "resume_epoch", 0) or 0) <= 0:
        return
    from motet.core.security.user_grant_check import own_lease_hash
    from motet.core.security.user_grant_token import needs_refresh, unverified_claims

    bound_to = unverified_claims(grant).get("cnf")
    here = own_lease_hash()
    moved = bool(bound_to) and bound_to != here
    if not moved and not needs_refresh(grant) and not _chain_looks_old(grant):
        return
    try:
        if not _mints_here():
            fresh = _exchange_on_seat(grant, resume_command_id=command.command_id)
            if fresh is not None:
                ctx.user_grant = fresh
            return
        if user_grant_mode(ctx.tenant_id) == "off":
            return
        from motet.core.security.user_grant_check import journal_covers
        from motet.core.security.user_grant_keys import grant_key_ring
        from motet.core.security.user_grants import chain_too_old, mint_user_grant, verify_user_grant

        ring = grant_key_ring()
        claims = verify_user_grant(grant, ring.jwks(), tenant_id=ctx.tenant_id, principal_id=ctx.principal_id,
                                   cnf=unverified_claims(grant).get("cnf"), allow_expired=True)
        if not journal_covers(claims, command.command_id):
            logger.warning("user_grant_resume_remint_refused", command_id=command.command_id, reason="no_live_journal")
            return
        from motet.core.security.user_grant_revocations import refusal_for

        refused = refusal_for(claims)
        if refused:
            logger.warning("user_grant_resume_remint_refused", command_id=command.command_id, reason=refused)
            return
        expiring = needs_refresh(grant) or chain_too_old(claims)
        # A live journal re-authorizes the work: the chain's clock restarts (when it was due), and its
        # revocation still holds. A grant bound to another seat is bound to this process's lease.
        ctx.user_grant = mint_user_grant(ring, tenant_id=claims.tenant_id, principal_id=claims.principal_id,
                                         root=claims.root, roles=claims.roles, bundle=claims.bundle,
                                         cnf=here if moved else claims.cnf, run_as=claims.run_as, maker=claims.maker,
                                         root_issued_at=None if expiring else claims.root_issued_at,
                                         chain=claims.chain)
    except Exception as exc:
        logger.error("user_grant_resume_remint_failed", command_id=command.command_id, error=str(exc),
                     error_type=type(exc).__name__)


def _chain_looks_old(grant: Any) -> bool:
    """Whether a grant's chain is past its day, read without verifying (a resume decides whether to re-mint)."""
    import time

    from motet.core.security.user_grant_token import unverified_claims
    from motet.core.security.user_grants import GRANT_CHAIN_MAX_SECONDS

    claims = unverified_claims(grant)
    try:
        started = float(claims.get("root_iat") or claims.get("iat") or 0)
    except (TypeError, ValueError):
        return False
    return bool(started) and time.time() - started > GRANT_CHAIN_MAX_SECONDS


class GrantBindingRefused(Exception):
    """A grant cannot travel to that worker: another tenant's, or another bundle than the one it is narrowed to."""


def target_binding(claims: Any, target_worker_id: str, tenant_id: str) -> Tuple[Optional[str], Optional[str]]:
    """The (bundle, cnf) a grant needs to run on ``target_worker_id``; read on a whole-fleet process.

    Into a bundle seat: narrowed to that seat's bundle and bound to its
    lease. A grant already narrowed to another bundle is re-narrowed to the
    target only when the bundle it came from declares the target in its
    manifest's ``depends_on`` (read from the tenant's bundle registry);
    otherwise it is refused, never widened. Out of a bundle seat (a bound
    or narrowed grant): bound to the target seat's lease, keeping the
    narrowing; to a worker without a lease (a Compose or platform worker),
    unbound but still narrowed. An unbound, unnarrowed grant to a worker
    seat is left as it is.
    """
    from motet.core.distributed.seats.registry import BUNDLE_SEAT_ROLE, get_seat_registry

    bundle = claims.get("bundle") if isinstance(claims, dict) else getattr(claims, "bundle", None)
    cnf = claims.get("cnf") if isinstance(claims, dict) else getattr(claims, "cnf", None)
    record = get_seat_registry().get(str(target_worker_id))
    if record is None:
        return (bundle, None) if (bundle or cnf) else (bundle, cnf)
    if record.tenant_id and record.tenant_id != tenant_id:
        raise GrantBindingRefused(f"{target_worker_id} is another tenant's seat")
    if record.role == BUNDLE_SEAT_ROLE:
        target_bundle = str((record.fields or {}).get("bundle_id") or "")
        if not target_bundle or not record.lease_hash:
            raise GrantBindingRefused(f"bundle seat {target_worker_id} has no bundle or lease on its record")
        if bundle and bundle != target_bundle and not declares_dependency(tenant_id, bundle, target_bundle):
            raise GrantBindingRefused(
                f"a grant narrowed to {bundle!r} does not travel to bundle {target_bundle!r}: "
                f"{bundle!r}'s manifest does not name it in depends_on"
            )
        return target_bundle, record.lease_hash
    if bundle or cnf:
        return bundle, record.lease_hash or None
    return bundle, cnf


def declares_dependency(tenant_id: str, bundle: str, target_bundle: str) -> bool:
    """Whether ``bundle``, as ``tenant_id`` has it installed, names ``target_bundle`` in its manifest's ``depends_on``.

    Read from the tenant's bundle registry on a whole-fleet process: the
    declaration is part of the package, fixed at publish and shown at
    install, so a bundle cannot widen it at run time.
    """
    try:
        from motet.core.bundles import bundle_registry as registry
        from motet.core.distributed.redis_manager import get_sync_redis_client

        redis_client = get_sync_redis_client()
        install = registry.get_install(redis_client, tenant_id, bundle)
        if install is None:
            return False
        package = registry.get_package(redis_client, tenant_id, bundle, install.bundle_version)
    except Exception as exc:
        logger.error("user_grant_dependency_unreadable", tenant_id=tenant_id, bundle=bundle,
                     target_bundle=target_bundle, error=str(exc), error_type=type(exc).__name__)
        return False
    if package is None:
        return False
    declared = {str(n).strip().lower() for n in (package.catalog.get("depends_on") or [])}
    return str(target_bundle).strip().lower() in declared


# (grant jti, target) -> the rebound grant, reused while it has time left (a seat asks the exchange once per pair).
_BOUND: Dict[Tuple[str, str], Any] = {}


def _remember_bound(key: Tuple[str, str], grant: Any) -> None:
    """Keep a rebound grant for reuse, dropping the ones about to expire (a grant lives 15 minutes)."""
    from motet.core.security.user_grant_token import needs_refresh

    for stale in [k for k, g in _BOUND.items() if needs_refresh(g)]:
        _BOUND.pop(stale, None)
    _BOUND[key] = grant


def _target_is_bundle_seat(target_worker_id: str) -> bool:
    """What this seat can see of the target: its roster row serves ``bundle:<id>``.

    A roster read error raises: callers drop the grant rather than send the
    wider one to what may be a bundle seat.
    """
    from motet.core.distributed.worker_readiness import get_readiness_service
    from motet.core.workers.components import BUNDLE_PREFIX

    info = get_readiness_service().get_worker_info(target_worker_id)

    return any(str(c).startswith(BUNDLE_PREFIX) for c in (getattr(info, "serves", None) or ()))


def grant_bound_for(grant: Any, *, tenant_id: str, target_worker_id: str) -> Any:
    """``grant`` as it may travel to ``target_worker_id`` (ADR-0158 §9): re-bound when it must be, else unchanged.

    Raises when it may not travel there (refused, or the seat's exchange
    failed); the caller drops it rather than send a wider grant.
    """
    from motet.core.security.user_grant_token import needs_refresh, unverified_claims

    claims = unverified_claims(grant)
    if _mints_here():
        if user_grant_mode(tenant_id) == "off":
            return grant
        want_bundle, want_cnf = target_binding(claims, target_worker_id, tenant_id)
        if (claims.get("bundle"), claims.get("cnf")) == (want_bundle, want_cnf):
            return grant
        from motet.core.security.user_grant_keys import grant_key_ring
        from motet.core.security.user_grant_revocations import refusal_for
        from motet.core.security.user_grants import mint_user_grant, verify_user_grant

        ring = grant_key_ring()
        verified = verify_user_grant(grant, ring.jwks(), tenant_id=tenant_id, cnf=claims.get("cnf"))
        refused = refusal_for(verified)
        if refused:
            raise GrantBindingRefused(refused)
        from motet.core.security.user_grants import chain_too_old

        if chain_too_old(verified):
            raise GrantBindingRefused("chain_too_old")
        return mint_user_grant(
            ring, tenant_id=verified.tenant_id, principal_id=verified.principal_id, root=verified.root,
            roles=verified.roles, bundle=want_bundle, cnf=want_cnf, run_as=verified.run_as, maker=verified.maker,
            root_issued_at=verified.root_issued_at, chain=verified.chain,
        )
    if not (claims.get("cnf") or claims.get("bundle") or _target_is_bundle_seat(target_worker_id)):
        return grant
    key = (str(claims.get("jti") or ""), str(target_worker_id))
    cached = _BOUND.get(key)
    if cached is not None and not needs_refresh(cached):
        return cached
    fresh = _exchange_on_seat(grant, target_seat_id=str(target_worker_id))
    if fresh is None:
        return grant
    _remember_bound(key, fresh)
    return fresh


def bind_for_target(command: Any, target_worker_id: Optional[str]) -> None:
    """Re-bind the command's grant for the worker it is about to be sent to (ADR-0158 §9); never raises.

    A grant that cannot travel there is dropped, so a check that expects one
    refuses the command rather than running it with a wider grant.
    """
    ctx = command.distributed_context
    grant = getattr(ctx, "user_grant", None)
    if grant is None or not target_worker_id:
        return
    try:
        ctx.user_grant = grant_bound_for(grant, tenant_id=ctx.tenant_id, target_worker_id=str(target_worker_id))
    except Exception as exc:
        # Refused, or the exchange failed: never send a grant wider than the target may hold.
        logger.warning("user_grant_bind_refused", command_id=command.command_id, target=target_worker_id,
                       error=str(exc), error_type=type(exc).__name__)
        ctx.user_grant = None



def refresh_if_due(command: Any) -> None:
    """Re-mint, with the same claims, a grant about to expire: in-process on a platform process, by exchange on a seat."""
    ctx = command.distributed_context
    grant = getattr(ctx, "user_grant", None)
    if grant is None:
        return
    from motet.core.security.user_grant_token import needs_refresh

    if not needs_refresh(grant):
        return
    try:
        fresh = refreshed_grant(grant, tenant_id=ctx.tenant_id)
    except Exception as exc:
        logger.error("user_grant_refresh_failed", command_id=command.command_id, error=str(exc),
                     error_type=type(exc).__name__)
        return
    if fresh is not None:
        ctx.user_grant = fresh


def refreshed_grant(grant: Any, *, tenant_id: Optional[str]) -> Optional[Any]:
    """A fresh grant with the same claims and the same chain: by exchange on a seat, re-minted on a platform process.

    None when there is nothing to ask (grants off, or no exchange on this
    process). Raises when it is refused: a grant that does not verify, a
    revoked one or one of a disabled person, and a chain older than
    ``GRANT_CHAIN_MAX_SECONDS`` (``chain_too_old``); the exchange's refusal
    raises ``httpx.HTTPStatusError``.
    """
    if not _mints_here():
        # The exchange answers 404 while grants are off; nothing to ask then.
        return _exchange_on_seat(grant)
    if user_grant_mode(tenant_id) == "off":
        return None
    from motet.core.security.user_grant_keys import grant_key_ring
    from motet.core.security.user_grant_revocations import refusal_for
    from motet.core.security.user_grant_token import unverified_claims
    from motet.core.security.user_grants import UserGrantError, chain_too_old, mint_user_grant, verify_user_grant

    ring = grant_key_ring()
    # Re-sign only what this platform signed and has not expired: a grant
    # can arrive from a seat, and an unverified one must never be laundered.
    claims = verify_user_grant(grant, ring.jwks(), cnf=unverified_claims(grant).get("cnf"))
    refused = refusal_for(claims)
    if refused:
        logger.warning("user_grant_refresh_refused", root=claims.root, reason=refused)
        raise UserGrantError(refused)
    if chain_too_old(claims):
        logger.warning("user_grant_refresh_refused", root=claims.root, reason="chain_too_old")
        raise UserGrantError("chain_too_old")
    return mint_user_grant(
        ring, tenant_id=claims.tenant_id, principal_id=claims.principal_id, root=claims.root,
        roles=claims.roles, bundle=claims.bundle, service=claims.service, cnf=claims.cnf, run_as=claims.run_as,
        maker=claims.maker, root_issued_at=claims.root_issued_at, chain=claims.chain,
    )


__all__ = [
    "GrantBindingRefused", "bind_for_target", "ensure_root_grant", "grant_bound_for", "grant_expected",
    "mint_for", "needs_a_calling_grant", "refresh_if_due", "refreshed_grant", "remint_for_resume",
    "seat_grant_settings", "target_binding", "user_grant_mode", "holds_no_roles"]
