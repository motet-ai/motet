"""
Motet - User grant revocations: disabled principals and revoked grants

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-18

Description:
    The revocation store user grants are checked against where the platform
    renews or honours them: the exchange (refresh and resume re-mint), the
    vault's resolve on a user's behalf, and minting for a root command or a
    scheduled fire. Two records per tenant, in Valkey and change-logged to
    ``records.kv`` (family ``user_grants``), so a lost Valkey gets them back
    with the tenant's other live data:

    - disabled principals: a set; a disabled principal gets no new grant and
      no credential resolved on its behalf, until it is enabled again;
    - revoked grants: one key per ``jti`` that expires when the grant it names
      would have, so the denylist never outgrows the live grants. A grant is
      also refused when its chain's first jti (its ``chain`` claim) is
      revoked: the revoke route denies a jti for a chain's life (a day), so
      revoking the grant a command was dispatched with stops every grant a
      seat traded from it.
    - revoked root commands: one key per root command id, for
      ``REVOKED_ROOT_SECONDS`` (30 days): every grant whose ``root`` it is is
      refused, whatever its jti or chain (children, re-mints, a resume).
      This is the revocation an admin makes from an audit row, which names
      the root command.

    A kept-awake workspace's renewal holds no grant: the platform asks
    ``principal_refusal`` before it reads, and sends a disabled person's
    hold with no value.

    Local acceptance checks on seats do not read it (no network call per
    command); a revoked grant stops at the next refresh or resolve, within
    its 15-minute life.

Dependencies:
    - motet.core.distributed.redis_manager: the platform's sync Valkey client
    - motet.core.distributed.tenant_keys: tenant-prefixed key names
    - motet.core.records.change_log: each write's change, on the same transaction

Usage:
    from motet.core.security.user_grant_revocations import disable_principal, refusal_for, revoke_grant

    disable_principal("acme", "user-1")
    revoke_grant("acme", claims.jti, claims.expires_at)
    refusal_for(claims)      # "principal_disabled" | "grant_revoked" | None

Notes:
    - Keys: ``{tid}:user_grants:disabled`` (set of principal ids) and
      ``{tid}:user_grants:revoked:{jti}`` (string, TTL to the grant's expiry
      plus the clock skew). Seats have no access to either.
    - A revoked grant's record row expires with the key, so a rebuild
      restores it with its remaining time and never one already dead.
    - The grants API's disable and enable routes call
      ``principal_cutoffs.disable_person`` / ``enable_person``, which change
      this store and the record the API checks an identity provider's token
      against. Removing a member (the People API) calls this module alone:
      the stack's own sign-in ends that person's token.
    - A read that fails is a refusal (``revocation_unknown``), never a pass;
      so is a read on a tenant whose Valkey lost the store before it is
      restored (its ``{tid}:kv:built`` marker is missing): one round trip
      reads the marker with the set and the grant.
"""

from __future__ import annotations

import time
from typing import Any, List, Optional

import structlog

from motet.core.utils.redis_decode import redis_text

logger = structlog.get_logger(__name__)

_CLIENT = "user_grants"
_SKEW_SECONDS = 120
CHANGE_FAMILY = "user_grants"
DISABLED_LOGICAL = "user_grants:disabled"


def _redis() -> Any:
    from motet.core.distributed.redis_manager import get_sync_redis_client

    return get_sync_redis_client(_CLIENT)


def _disabled_key(tenant_id: str) -> str:
    from motet.core.distributed.tenant_keys import tenant_key

    return tenant_key(tenant_id, DISABLED_LOGICAL)


def _revoked_logical(jti: str) -> str:
    return f"user_grants:revoked:{jti}"


def _revoked_key(tenant_id: str, jti: str) -> str:
    from motet.core.distributed.tenant_keys import tenant_key

    return tenant_key(tenant_id, _revoked_logical(jti))


#: How long a revoked root command stays refused: past any chain's day, and past a suspension that resumes later.
REVOKED_ROOT_SECONDS = 30 * 24 * 3600


def _revoked_root_logical(root: str) -> str:
    return f"user_grants:revoked_root:{root}"


def _revoked_root_key(tenant_id: str, root: str) -> str:
    from motet.core.distributed.tenant_keys import tenant_key

    return tenant_key(tenant_id, _revoked_root_logical(root))


def disable_principal(tenant_id: str, principal_id: str) -> bool:
    """Disable a principal; False when it was disabled already."""
    from motet.core.records import change_log

    pipe = _redis().pipeline()
    pipe.sadd(_disabled_key(tenant_id), principal_id)
    change_log.add_member(pipe, tenant_id, DISABLED_LOGICAL, principal_id, family=CHANGE_FAMILY)
    added = bool(pipe.execute()[0])
    logger.info("user_grant_principal_disabled", tenant_id=tenant_id, principal_id=principal_id, changed=added)
    return added


def enable_principal(tenant_id: str, principal_id: str) -> bool:
    """Enable a principal again; False when it was not disabled."""
    from motet.core.records import change_log

    pipe = _redis().pipeline()
    pipe.srem(_disabled_key(tenant_id), principal_id)
    change_log.delete(pipe, tenant_id, DISABLED_LOGICAL, family=CHANGE_FAMILY, member=principal_id,
                      kind=change_log.KIND_MEMBER)
    removed = bool(pipe.execute()[0])
    logger.info("user_grant_principal_enabled", tenant_id=tenant_id, principal_id=principal_id, changed=removed)
    return removed


def disabled_principals(tenant_id: str) -> List[str]:
    members = _redis().smembers(_disabled_key(tenant_id)) or []
    return sorted(redis_text(m) for m in members)


def revoke_grant(tenant_id: str, jti: str, expires_at: float, *, now: Optional[float] = None) -> None:
    """Deny one grant until it would have expired anyway (plus the skew)."""
    from motet.core.records import change_log

    at = time.time() if now is None else now
    ttl = int(float(expires_at) - at) + _SKEW_SECONDS
    if ttl <= 0:
        return  # already dead
    pipe = _redis().pipeline()
    pipe.set(_revoked_key(tenant_id, jti), "1", ex=ttl)
    change_log.put_string(pipe, tenant_id, _revoked_logical(jti), "1", family=CHANGE_FAMILY, expires_at=at + ttl)
    pipe.execute()
    logger.info("user_grant_revoked", tenant_id=tenant_id, jti=jti, ttl_seconds=ttl)


def revoke_root(tenant_id: str, root: str, *, now: Optional[float] = None) -> None:
    """Deny every grant of one root command's work (its children, re-mints, exchanges, resumes and a workspace's
    renewal from it) for ``REVOKED_ROOT_SECONDS``."""
    from motet.core.records import change_log

    at = time.time() if now is None else now
    pipe = _redis().pipeline()
    pipe.set(_revoked_root_key(tenant_id, root), "1", ex=REVOKED_ROOT_SECONDS)
    change_log.put_string(pipe, tenant_id, _revoked_root_logical(root), "1", family=CHANGE_FAMILY,
                          expires_at=at + REVOKED_ROOT_SECONDS)
    pipe.execute()
    logger.info("user_grant_root_revoked", tenant_id=tenant_id, root=root, ttl_seconds=REVOKED_ROOT_SECONDS)


def refusal_for(claims: Any) -> Optional[str]:
    """``principal_disabled``, ``grant_revoked`` (the grant's jti, or its chain's first, was revoked),
    ``revocation_unknown`` (the store could not be read, or the tenant's Valkey lost it and it is not restored
    yet), or None."""
    chain = str(getattr(claims, "chain", "") or "")
    return _refusal(claims.tenant_id, claims.principal_id, claims.jti, chain if chain != claims.jti else None,
                    str(getattr(claims, "root", "") or "") or None)


def principal_refusal(tenant_id: str, principal_id: str) -> Optional[str]:
    """For minting, where there is no grant yet: ``principal_disabled``, ``revocation_unknown``, or None."""
    return _refusal(tenant_id, principal_id, None)


def _refusal(tenant_id: str, principal_id: str, jti: Optional[str], chain: Optional[str] = None,
             root: Optional[str] = None) -> Optional[str]:
    """One round trip: the restore marker, the disabled set and (with a grant) its, its chain's and its root's
    revocation."""
    from motet.core.records.change_log import built_marker_key

    try:
        pipe = _redis().pipeline(transaction=False)
        pipe.exists(built_marker_key(tenant_id))
        pipe.sismember(_disabled_key(tenant_id), principal_id)
        if jti:
            pipe.exists(_revoked_key(tenant_id, jti))
        if jti and chain:
            pipe.exists(_revoked_key(tenant_id, chain))
        if jti and root:
            pipe.exists(_revoked_root_key(tenant_id, root))
        whole, disabled, *revoked = pipe.execute()
    except Exception as exc:
        logger.error("user_grant_revocation_read_failed", tenant_id=tenant_id, error=str(exc),
                     error_type=type(exc).__name__)
        return "revocation_unknown"
    if not whole:
        # The tenant's Valkey lost the store and its restore has not run: an empty set is not a pass.
        logger.warning("user_grant_revocations_not_restored", tenant_id=tenant_id)
        return "revocation_unknown"
    if disabled:
        return "principal_disabled"
    if any(revoked):
        return "grant_revoked"
    return None


__all__ = [
    "REVOKED_ROOT_SECONDS", "revoke_root", "disable_principal", "disabled_principals", "enable_principal", "principal_refusal", "refusal_for", "revoke_grant",
]
