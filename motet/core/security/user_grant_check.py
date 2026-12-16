"""
Motet - User grant checks: acceptance of a command on a worker or seat

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-11

Description:
    Two checks. Before a worker or seat runs a command for a product
    tenant's user (``check_command_grant``), and before the vault resolves a
    credential a seat asks for on a user's behalf (``check_resolve_grant``,
    the grant in the ``X-Motet-User-Grant`` header).

    Before a worker or seat runs a command for a product tenant's user, it
    checks the command's user grant: signed by the platform, not expired
    beyond the clock skew, naming the command's tenant and principal, with
    ``root`` this command or one of its cancel scopes (children carry the
    root command id there), and bound to this seat's lease when it is bound
    at all. A hosted bundle's seat accepts only a grant narrowed to its own
    bundle and bound to its lease; the vault holds a bundle seat's lease to
    the same when it resolves on a user's behalf. The check is local: public
    keys, no network call. A command whose grant holds takes the grant's
    signed roles as its ``principal_roles`` (metadata, and an agent turn's
    context), over whatever roles it arrived with.

    ``MOTET_USER_GRANT_MODE`` decides what a failed check does: ``log``
    logs it (``user_grant_check_failed``) and runs the command; ``enforce``
    refuses it. Work that expects no grant (the platform tenant, ``system``,
    seat and service principals) is not checked. A seat or service
    principal's command runs with no roles in any mode: nothing signs roles
    for it, so roles in its metadata or an agent turn's context are cleared.

Dependencies:
    - motet.core.security.user_grants: verification (PyJWT)
    - motet.core.security.user_grant_keys: the public keys this process verifies with
    - motet.core.security.user_grant_dispatch: the mode and which work expects a grant

Usage:
    from motet.core.security.user_grant_check import check_command_grant

    refusal = check_command_grant(command)   # None: run it; a reason: refuse (enforce only)

Notes:
    - ``verified_run_as`` and ``verified_maker`` read a grant's ``runas``
      and ``maker`` only when the grant verifies for the principal and the
      lease; ``resolve_grant_outcome`` answers ``made_by_another`` for a
      grant whose ``maker`` is not its principal (a schedule made for
      another person), so no seat resolves that person's credentials under
      it; ``check_tenant_grant`` is
      the check of a read made as the organization (no person named): a
      grant that verifies for the tenant, whoever it names.
    - The outcome codes are the verification reasons (``missing``,
      ``expired``, ``unknown_kid``, ``tid_mismatch``, ``sub_mismatch``,
      ``cnf_mismatch``, ``root_mismatch``, ``bundle_mismatch``, ``unbound``,
      ...), logged with the command's
      type, id and tenant, never the grant.
"""

from __future__ import annotations

import os
from typing import Any, Callable, Optional, Tuple

import structlog

logger = structlog.get_logger(__name__)

#: How every refusal for a user grant begins (``user grant refused: <outcome>``): a seat that reads it in a 403
#: knows the read could not be made, which is never "the person has no entry".
USER_GRANT_REFUSED = "user grant refused"
#: The outcome for a grant whose work someone else made for its principal (its ``maker``).
MADE_BY_ANOTHER = "made_by_another"


def own_lease_hash() -> Optional[str]:
    """This seat's lease hash, for a grant bound to one seat; None on a process without a lease."""
    lease = (os.environ.get("MOTET_VAULT_AUTH_TOKEN") or "").strip()
    if not lease:
        return None
    from motet.core.security.user_grants import lease_confirmation

    return lease_confirmation(lease)


def _verified(grant: Any, *, tenant_id: str, principal_id: str, cnf: Optional[str]) -> Tuple[str, Any]:
    """(``ok``, claims), or (the reason it does not verify, None)."""
    from motet.core.security.user_grant_keys import verifier_jwks
    from motet.core.security.user_grants import UserGrantError, verify_user_grant

    try:
        return "ok", verify_user_grant(grant, verifier_jwks(), tenant_id=tenant_id, principal_id=principal_id, cnf=cnf)
    except UserGrantError as exc:
        return exc.reason, None


def journal_covers(claims: Any, command_id: str, *, resumed_on: Optional[str] = None) -> bool:
    """True when ``command_id`` is resuming under these claims' tenant, principal and root.

    A resumed slice's grant may have expired while it waited; the live
    journal is what lets it be re-minted with the same claims. The node must
    be ``resuming`` (its slice was enqueued and has not started: the re-mint
    runs before the slice claims it), its stored envelope must name the
    grant's principal, and the grant's root must be the command or one of
    its cancel scopes. Which seat asks is not checked: a resume re-routed
    to another worker leaves the node ``resuming`` at a new epoch, and the
    first seat's stale slice is then dropped by its epoch guard, not
    refused here. ``resumed_on`` names a seat that must be the one the
    resume was enqueued to: a grant bound to another seat moves only there.
    """
    import json

    from motet.core.commands.continuation import load_node

    node = load_node(command_id, claims.tenant_id)
    if not node or node.get("status") != "resuming":
        return False
    try:
        envelope = (json.loads(node.get("transport") or "{}").get("envelope") or {})
    except ValueError:
        return False
    if str(envelope.get("tenant_id") or "") != claims.tenant_id or str(envelope.get("principal_id") or "") != claims.principal_id:
        return False
    if resumed_on is not None and (not resumed_on or str(node.get("resume_worker_id") or "") != resumed_on):
        return False
    return claims.root in {command_id, *(envelope.get("cancel_scopes") or [])}


def _command_grant(command: Any) -> Tuple[str, Any]:
    """``("ok", claims)`` when the command's grant verifies for it and is rooted in it, else ``(reason, None)``."""
    ctx = command.distributed_context
    grant = getattr(ctx, "user_grant", None)
    if grant is None:
        return "missing", None
    outcome, claims = _verified(grant, tenant_id=ctx.tenant_id, principal_id=ctx.principal_id, cnf=own_lease_hash())
    if outcome != "ok":
        return outcome, None
    if claims.root not in {command.command_id, *(getattr(ctx, "cancel_scopes", None) or [])}:
        return "root_mismatch", None
    return "ok", claims


def grant_outcome(command: Any) -> str:
    """``ok``, ``not_expected``, or the reason the command's grant does not hold."""
    from motet.core.security.user_grant_dispatch import grant_expected

    ctx = command.distributed_context
    if not grant_expected(ctx.tenant_id, ctx.principal_id):
        return "not_expected"
    outcome, claims = _command_grant(command)
    if outcome != "ok":
        return outcome
    outcome = _bundle_seat_outcome(claims, _own_bundle())
    if outcome == "ok":
        replace_roles(command, claims.roles)
    return outcome


def verified_grant_roles(command: Any) -> list:
    """The roles ``command``'s own grant signs, whatever its tenant's grant mode; PermissionError when it does not hold.

    For an operation that acts on a role (an admin's request to the
    platform): the grant must be present, verify for the command's tenant
    and principal, have the command as its root or in its cancel scopes,
    and not be revoked. Nothing on the command is changed.
    """
    from motet.core.security.user_grant_revocations import refusal_for

    outcome, claims = _command_grant(command)
    refused = refusal_for(claims) if outcome == "ok" else outcome
    if refused:
        raise PermissionError(f"{USER_GRANT_REFUSED}: {refused}")
    return [str(r) for r in (claims.roles or []) if r]


def replace_roles(command: Any, roles: Any) -> None:
    """``roles`` replace whatever roles the command carries: a verified grant's, or a schedule fire's owner's
    current roles read from the identity provider.

    The command's own ``principal_roles`` and single ``role`` hint (its
    metadata, and an agent turn's ``context``) are only as trustworthy as
    whoever wrote the command; the grant's are signed by the platform.
    Tools read the metadata; the agent turn reads its context first. The
    hint is cleared: the signed list already holds the user's roles.
    """
    signed = [str(r) for r in (roles or []) if r]
    metadata = getattr(command.distributed_context, "metadata", None)
    context = getattr(getattr(command, "data", None), "context", None)
    for carrier, always in ((metadata, True), (context, False)):
        if not isinstance(carrier, dict):
            continue
        if always or "principal_roles" in carrier:
            carrier["principal_roles"] = list(signed)
        if carrier.get("role"):
            carrier["role"] = ""


def _own_bundle() -> Optional[str]:
    """The bundle this process serves when it is a hosted bundle's seat; None otherwise."""
    from motet.core.bundles.hosting import worker_bundle_id

    return worker_bundle_id() or None


def _bundle_seat_outcome(claims: Any, bundle_id: Optional[str]) -> str:
    """A bundle seat holds only a grant narrowed to its bundle and bound to its lease."""
    if not bundle_id:
        return "ok"
    if claims.bundle != bundle_id:
        return "bundle_mismatch"
    if not claims.cnf:
        return "unbound"
    return "ok"


def resolve_grant_outcome(grant: Optional[str], *, tenant_id: str, principal_id: str, lease_hash: Optional[str],
                          bundle_id: Optional[str] = None) -> str:
    """``ok``, ``not_expected``, or why the grant a seat presented does not cover resolving for ``principal_id``.

    ``bundle_id`` names the bundle of a bundle seat's lease: its grant must be
    narrowed to that bundle and bound to the lease.
    """
    from motet.core.security.user_grant_dispatch import grant_expected

    if not grant_expected(tenant_id, principal_id):
        return "not_expected"
    if not grant:
        return "missing"
    outcome, claims = _verified(grant, tenant_id=tenant_id, principal_id=principal_id, cnf=lease_hash)
    if outcome != "ok":
        return outcome
    bundle_outcome = _bundle_seat_outcome(claims, bundle_id)
    if bundle_outcome != "ok":
        return bundle_outcome
    if claims.maker and claims.maker != claims.principal_id:
        # Work someone else made for this person is refused their credentials, as work with no person is.
        return MADE_BY_ANOTHER
    # The vault runs on the platform: it also honours revocations.
    from motet.core.security.user_grant_revocations import refusal_for

    return refusal_for(claims) or "ok"


def _verified_claims(grant: Optional[str], *, tenant_id: str, principal_id: str, lease_hash: Optional[str]) -> Any:
    """A seat's grant's claims when it verifies for ``principal_id`` in ``tenant_id`` and the seat's lease and is not
    revoked; None otherwise."""
    if not grant:
        return None
    outcome, claims = _verified(grant, tenant_id=tenant_id, principal_id=principal_id, cnf=lease_hash)
    if outcome != "ok" or claims is None:
        return None
    from motet.core.security.user_grant_revocations import refusal_for

    return None if refusal_for(claims) else claims


def verified_run_as(grant: Optional[str], *, tenant_id: str, principal_id: str, lease_hash: Optional[str]) -> str:
    """The bundle a seat's grant marks its work as (``runas``), when the grant verifies for ``principal_id`` in
    ``tenant_id`` and the seat's lease; "" otherwise. Never trusted from anything but a verified grant."""
    claims = _verified_claims(grant, tenant_id=tenant_id, principal_id=principal_id, lease_hash=lease_hash)
    return str(claims.run_as or "") if claims is not None else ""


def verified_maker(grant: Optional[str], *, tenant_id: str, principal_id: str, lease_hash: Optional[str]) -> str:
    """Who made the work a seat's grant covers (``maker``) when that is not ``principal_id``, when the grant
    verifies for ``principal_id`` in ``tenant_id`` and the seat's lease; "" otherwise."""
    claims = _verified_claims(grant, tenant_id=tenant_id, principal_id=principal_id, lease_hash=lease_hash)
    return str(claims.maker or "") if claims is not None else ""


def check_tenant_grant(grant: Optional[str], *, tenant_id: str, lease_hash: Optional[str], credential_key: str,
                       seat_id: Optional[str]) -> Optional[str]:
    """For a read the vault serves to a seat as the organization (no person named): None to serve it; under
    ``enforce``, the refusal unless the running command's grant verifies for the tenant and the lease, whoever it
    names. The read happens inside a command, never outside one."""
    def _outcome() -> str:
        if not grant:
            return "missing"
        from motet.core.security.user_grant_keys import verifier_jwks
        from motet.core.security.user_grants import UserGrantError, verify_user_grant

        try:
            claims = verify_user_grant(grant, verifier_jwks(), tenant_id=tenant_id, cnf=lease_hash)
        except UserGrantError as exc:
            return exc.reason
        from motet.core.security.user_grant_revocations import refusal_for

        return refusal_for(claims) or "ok"

    return _decide("user_grant_tenant_check_failed", _outcome, tenant_id=tenant_id, credential_key=credential_key,
                   seat_id=seat_id)


def _decide(event: str, outcome_of: Callable[[], str], **fields: Any) -> Optional[str]:
    """Run a check under the mode: None to go ahead, the refusal reason under ``enforce``."""
    from motet.core.security.user_grant_dispatch import user_grant_mode

    mode = user_grant_mode(fields.get("tenant_id"))
    if mode == "off":
        return None
    try:
        outcome = outcome_of()
    except Exception as exc:
        # A check that cannot run is a failed check, never a pass.
        outcome = f"check_error:{type(exc).__name__}"
    if outcome in ("ok", "not_expected"):
        return None
    logger.warning(event, outcome=outcome, mode=mode, **fields)
    return f"{USER_GRANT_REFUSED}: {outcome}" if mode == "enforce" else None


def check_command_grant(command: Any) -> Optional[str]:
    """None when the command may run; the refusal reason when it may not (only under ``enforce``).

    A seat or service principal's command runs with no roles, whatever the
    grant mode: no grant signs roles for it, so roles it carries (in its
    metadata, or an agent turn's context) were written by code, not the
    platform, and a bundle could write any.
    """
    from motet.core.security.user_grant_dispatch import holds_no_roles

    ctx = command.distributed_context
    if holds_no_roles(ctx.principal_id):
        replace_roles(command, [])
    return _decide("user_grant_check_failed", lambda: grant_outcome(command), command_id=command.command_id,
                   command_type=command.get_command_type(), tenant_id=ctx.tenant_id)


def check_resolve_grant(grant: Optional[str], *, tenant_id: str, principal_id: str, lease_hash: Optional[str],
                        credential_key: str, seat_id: Optional[str], bundle_id: Optional[str] = None) -> Optional[str]:
    """For the vault's resolve on a user's behalf: None to serve it; the refusal reason under ``enforce``."""
    return _decide(
        "user_grant_resolve_check_failed",
        lambda: resolve_grant_outcome(grant, tenant_id=tenant_id, principal_id=principal_id, lease_hash=lease_hash,
                                      bundle_id=bundle_id),
        tenant_id=tenant_id, credential_key=credential_key, seat_id=seat_id,
    )


__all__ = [
    "MADE_BY_ANOTHER", "USER_GRANT_REFUSED", "check_command_grant", "check_resolve_grant", "check_tenant_grant", "verified_run_as", "grant_outcome", "journal_covers", "resolve_grant_outcome",
    "replace_roles", "verified_grant_roles", "verified_maker",
]
