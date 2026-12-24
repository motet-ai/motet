"""
Motet - User grants API

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-18

Description:
    The exchange a seat uses to refresh a user grant it holds. A seat
    cannot mint: when a grant it would copy to a child has under two
    minutes left, it presents the grant with its vault lease and gets a
    fresh one with the same claims. A resumed slice whose grant expired
    while suspended names its command (``resume_command_id``): the expired
    grant is re-minted when that command's suspend journal is resuming,
    and restarts the chain's clock. A slice resumed on another seat than
    the one its grant is bound to names its command the same way: the grant
    is bound to the presenting seat's lease when that command is resuming
    and its resume was enqueued to that seat. Any other exchange keeps the grant's chain
    (``root_iat``) and refuses one that began more than a day ago
    (``chain_too_old``), so no seat keeps a grant alive past that. The API
    and the platform worker mint in-process and never call this.

Dependencies:
    - motet.interfaces.api.shared.auth: seat-lease authentication
    - motet.core.security.user_grants / user_grant_keys: verification and minting
    - motet.core.security.user_grant_dispatch: MOTET_USER_GRANT_MODE
    - motet.core.security.principal_cutoffs: disabling, enabling and signing out a principal
    - motet.core.security.sign_in_sessions: the sign-in sessions a sign-out ends

Usage:
    POST /api/v1/grants/exchange
    Authorization: Bearer sl_<seat lease>
    {"grant": "<compact JWT>"}

    POST /api/v1/grants/principals/{principal_id}/disable   (tenant admin)
    POST /api/v1/grants/principals/{principal_id}/enable    (tenant admin)
    POST /api/v1/grants/principals/{principal_id}/sign-out  (tenant admin)
    GET  /api/v1/grants/principals/disabled                 (tenant admin)
    POST /api/v1/grants/revoke {"jti": "...", "root_command_id": "..."}  (tenant admin)

Notes:
    - Only a seat lease authenticates the exchange; a user JWT is 401.
    - The revocation endpoints need ``tenant-admin`` of the tenant (a
      platform admin may name any tenant; the default is the caller's); they write the revocation store the
      exchange, the resolve and every mint consult.
    - The grant must verify (signature, audience, expiry within the skew),
      name the lease's tenant, and, when it carries ``cnf``, the lease
      presenting it, or another lease when it moves with a resume (above). A service principal's grant is never issued to a seat.
    - 404 while grants are off.
    - Disabling takes any id, so a person already removed can still be cut
      off; the answer's ``seen`` says whether the organization's directory
      has the id, and ``changed`` whether the call changed anything. A jti
      is not checked against anything: grants are not listed when issued.
    - Disabling and enabling also write the cut-off record the API reads
      for every principal a token authenticates (``principal_cutoffs``): a
      disabled principal is refused on every route within 5 s, and after
      enabling, a token issued before it stays refused. If that record
      cannot be written the answer is 503; a disable has already stopped
      the principal's commands by then. Nobody disables themself.
    - Signing a person out refuses every token issued to them before that
      moment and, when the organization's directory has them, ends the
      sign-in sessions Motet holds for them (every browser and CLI) at the
      identity provider too. They stay enabled and sign in again.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Union

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
import structlog

from motet.core.types import Principal
from motet.interfaces.api.shared.auth import (
    get_authenticated_principal,
    get_seat_lease_principal,
    lease_bundle_id,
    require_tenant_admin,
)

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/api/v1/grants", tags=["grants"])


class GrantExchangeRequest(BaseModel):
    """A user grant a seat holds and wants refreshed."""

    grant: str = Field(
        ...,
        description="The compact user grant JWT the seat holds (it may be close to expiry)",
        json_schema_extra={"example": "eyJhbGciOiJFZERTQSIsImtpZCI6Ii4uLiJ9.e30.sig"},
    )
    resume_command_id: str = Field(
        default="",
        description=(
            "For a resumed slice: the suspended command. An expired grant is then re-minted when that "
            "command's suspend journal is live under the grant's tenant, principal and root; a grant bound to "
            "another seat is bound to this seat's lease when that command's resume was enqueued to this seat"
        ),
        json_schema_extra={"example": "5ae48bf8-e46a-46de-887e-2d85e70541f1"},
    )
    target_seat_id: str = Field(
        default="",
        description=(
            "The seat the grant is about to be sent to. Into a bundle seat the fresh grant is narrowed to "
            "that seat's bundle and bound to its lease; out of a bundle seat it is bound to the target "
            "seat's lease, keeping its narrowing. A grant narrowed to another bundle is refused"
        ),
        json_schema_extra={"example": "bundle_22893838e0"},
    )


class GrantExchangeResponse(BaseModel):
    """A fresh user grant with the same claims."""

    grant: str = Field(
        ...,
        description="The fresh compact user grant JWT",
        json_schema_extra={"example": "eyJhbGciOiJFZERTQSIsImtpZCI6Ii4uLiJ9.e30.sig"},
    )
    expires_at: int = Field(
        ..., description="Expiry of the fresh grant, Unix seconds", json_schema_extra={"example": 1790000900}
    )


@router.post(
    "/exchange",
    response_model=GrantExchangeResponse,
    summary="Refresh or re-bind a user grant held by a seat",
    responses={
        200: {"description": "A fresh grant with the same claims"},
        401: {"description": "No valid seat lease"},
        403: {"description": "The grant does not verify, names another tenant or seat, or is a service grant"},
        404: {"description": "User grants are off"},
    },
)
async def exchange_grant(
    body: GrantExchangeRequest, principal: Principal = Depends(get_seat_lease_principal)
) -> GrantExchangeResponse:
    """Verify the grant a seat presents and return a fresh one, with the same claims or bound for a target seat.

    The seat is identified by its vault lease. The grant must be one this
    platform signed and that has not expired beyond the clock skew, for the
    lease's tenant, and bound to this lease when it is bound at all. A
    bundle seat exchanges only a grant narrowed to its own bundle and bound
    to its lease: the grants it holds for the users who invoked it. With a
    target seat, the fresh grant is narrowed and bound for that seat. The
    fresh grant keeps the chain's start, and a grant whose chain began more
    than a day ago is refused (``chain_too_old``); a resume restarts the
    clock, only while the command's journal is resuming.
    """
    from motet.core.security.user_grant_dispatch import user_grant_mode
    from motet.core.security.user_grant_keys import grant_key_ring
    from motet.core.security.user_grants import UserGrantError, mint_user_grant, verify_user_grant

    if user_grant_mode(principal.tenant_id) == "off":
        raise HTTPException(status_code=404, detail="User grants are off")
    claims_of_seat = principal.claims or {}
    ring = grant_key_ring()
    resume_asked = bool(body.resume_command_id)
    own_cnf = claims_of_seat.get("lease_hash")
    seat_id = str(claims_of_seat.get("seat_id") or "")
    moving = False
    try:
        claims = verify_user_grant(body.grant, ring.jwks(), tenant_id=principal.tenant_id,
                                   cnf=own_cnf, allow_expired=resume_asked)
    except UserGrantError as exc:
        if exc.reason != "cnf_mismatch" or not resume_asked or body.target_seat_id:
            logger.warning("user_grant_exchange_refused", seat_id=seat_id, reason=exc.reason)
            raise HTTPException(status_code=403, detail=f"Grant refused: {exc.reason}")
        # A slice resumed on another seat than the one its grant is bound to: the grant moves to this
        # seat's lease only when the resume was enqueued to this seat under a live journal (below).
        from motet.core.security.user_grant_token import unverified_claims

        try:
            claims = verify_user_grant(body.grant, ring.jwks(), tenant_id=principal.tenant_id,
                                       cnf=unverified_claims(body.grant).get("cnf"), allow_expired=True)
        except UserGrantError as again:
            logger.warning("user_grant_exchange_refused", seat_id=seat_id, reason=again.reason)
            raise HTTPException(status_code=403, detail=f"Grant refused: {again.reason}")
        moving = True
    import time

    from motet.core.security.user_grant_token import GRANT_REFRESH_BEFORE_SECONDS
    from motet.core.security.user_grants import chain_too_old

    # A resume re-mints only a grant that needs it (expired or about to, or a chain past its day); any other
    # exchange that names a resume is a plain refresh, which keeps the chain's clock.
    resuming = resume_asked and (claims.expires_at - time.time() < GRANT_REFRESH_BEFORE_SECONDS
                                 or chain_too_old(claims))
    if resuming or moving:
        from motet.core.security.user_grant_check import journal_covers

        if not journal_covers(claims, body.resume_command_id, resumed_on=seat_id if moving else None):
            reason = "cnf_mismatch" if moving else "no_live_journal"
            logger.warning("user_grant_exchange_refused", seat_id=seat_id, reason=reason)
            raise HTTPException(
                status_code=403,
                detail=("Grant refused: cnf_mismatch (bound to another seat, and that command's resume was not "
                        "enqueued to this one)" if moving else
                        "Grant refused: no live suspend journal for that command"),
            )
    own_bundle = lease_bundle_id(principal)
    if own_bundle is not None and (not claims.cnf or claims.bundle != own_bundle):
        # Bundle code can read its tenant's other commands; a grant it found
        # there (another seat's, unbound) must not become one for itself.
        logger.warning("user_grant_exchange_refused", seat_id=claims_of_seat.get("seat_id"), reason="bundle_scope",
                       grant_bundle=claims.bundle, bound=bool(claims.cnf))
        raise HTTPException(
            status_code=403, detail="Grant refused: a bundle seat exchanges only a grant narrowed to its bundle and bound to it"
        )
    if claims.service:
        # A service principal's grant is for platform-originated work only.
        raise HTTPException(status_code=403, detail="Grant refused: service grants are not issued to seats")
    from motet.core.security.user_grant_revocations import refusal_for

    revoked = refusal_for(claims)
    if revoked:
        logger.warning("user_grant_exchange_refused", seat_id=claims_of_seat.get("seat_id"), reason=revoked)
        raise HTTPException(status_code=403, detail=f"Grant refused: {revoked}")
    if not resuming and chain_too_old(claims):
        # Exchanging before each expiry would otherwise keep a grant alive for ever.
        logger.warning("user_grant_exchange_refused", seat_id=claims_of_seat.get("seat_id"), reason="chain_too_old",
                       root=claims.root)
        raise HTTPException(status_code=403, detail="Grant refused: chain_too_old")
    bundle, cnf = claims.bundle, (own_cnf if moving else claims.cnf)
    if body.target_seat_id:
        from motet.core.security.user_grant_dispatch import GrantBindingRefused, target_binding

        try:
            bundle, cnf = target_binding(claims, body.target_seat_id, principal.tenant_id)
        except GrantBindingRefused as exc:
            logger.warning("user_grant_exchange_refused", seat_id=claims_of_seat.get("seat_id"),
                           target=body.target_seat_id, reason=str(exc))
            raise HTTPException(status_code=403, detail=f"Grant refused: {exc}")
    fresh = mint_user_grant(
        ring, tenant_id=claims.tenant_id, principal_id=claims.principal_id, root=claims.root,
        roles=claims.roles, bundle=bundle, cnf=cnf, run_as=claims.run_as, maker=claims.maker,
        # A resume restarts the chain's clock (its live journal authorizes it); anything else carries the chain's
        # start. Every re-mint keeps the chain itself, so a revoked chain stays revoked.
        root_issued_at=None if resuming else claims.root_issued_at, chain=claims.chain,
    )
    refreshed = verify_user_grant(fresh, ring.jwks(), cnf=cnf)
    logger.info("user_grant_exchanged", seat_id=claims_of_seat.get("seat_id"), root=claims.root, jti=refreshed.jti)
    return GrantExchangeResponse(grant=fresh.reveal(), expires_at=refreshed.expires_at)


class DisabledPrincipalsResponse(BaseModel):
    """The principals of a tenant that get no new user grant and no credential resolved on their behalf."""

    tenant_id: str = Field(..., description="The tenant", json_schema_extra={"example": "acme"})
    principals: List[str] = Field(..., description="Disabled principal ids", json_schema_extra={"example": ["user-1"]})


class PrincipalStateResponse(BaseModel):
    """A principal's grant state after a change."""

    tenant_id: str = Field(..., description="The tenant", json_schema_extra={"example": "acme"})
    principal_id: str = Field(..., description="The principal", json_schema_extra={"example": "user-1"})
    disabled: bool = Field(..., description="Whether the principal is now disabled", json_schema_extra={"example": True})
    changed: bool = Field(
        ...,
        description="Whether this call changed anything: false when the principal was already disabled, or was not disabled",
        json_schema_extra={"example": True},
    )
    seen: Optional[bool] = Field(
        None,
        description=(
            "Whether the organization's directory has this principal (someone who has signed in, or a service "
            "account that has called the API). False usually means a mistyped id; the principal is disabled all "
            "the same. Null when the directory could not be read"
        ),
        json_schema_extra={"example": True},
    )


class PrincipalSignOutResponse(BaseModel):
    """A principal signed out everywhere."""

    tenant_id: str = Field(..., description="The tenant", json_schema_extra={"example": "acme"})
    principal_id: str = Field(..., description="The principal", json_schema_extra={"example": "user-1"})
    signed_out: bool = Field(..., description="True: every token issued to the principal before now is refused in the tenant",
                             json_schema_extra={"example": True})
    sessions_ended: int = Field(
        ...,
        description=(
            "How many sign-in sessions of the person (a browser or a CLI signed in through the stack's own sign-in) "
            "were ended. 0 for a person an organization's identity provider signs in, who has none here, and when "
            "the organization's directory does not have the person"
        ),
        json_schema_extra={"example": 2},
    )
    seen: Optional[bool] = Field(
        None,
        description=(
            "Whether the organization's directory has this principal. False usually means a mistyped id: its "
            "tokens are refused all the same, and no sign-in session is ended. Null when the directory could not "
            "be read"
        ),
        json_schema_extra={"example": True},
    )


class GrantRevokeRequest(BaseModel):
    """A user grant to deny before it expires (its jti), or all of one root command's work (its id); at least one."""

    jti: Optional[str] = Field(None, description="The grant's jti (audit.command_events.grant_jti); refuses that grant and every grant traded from it when it began a chain", json_schema_extra={"example": "9f2c1e0a4b"})
    root_command_id: Optional[str] = Field(None, description="A root command id (audit.command_events.root_command_id, or command_id for a root): refuses every grant of that command's work for 30 days, its children and resumes included", json_schema_extra={"example": "7c1d2e3f-4a5b-6c7d-8e9f-0a1b2c3d4e5f"})


class GrantRevokeResponse(BaseModel):
    """The revoked grant."""

    tenant_id: str = Field(..., description="The tenant", json_schema_extra={"example": "acme"})
    jti: Optional[str] = Field(None, description="The revoked grant's jti", json_schema_extra={"example": "9f2c1e0a4b"})
    root_command_id: Optional[str] = Field(None, description="The revoked root command",
                                           json_schema_extra={"example": "7c1d2e3f-4a5b-6c7d-8e9f-0a1b2c3d4e5f"})


def _admin_tenant(principal: Principal, tenant_id: Optional[str]) -> str:
    return require_tenant_admin(principal, tenant_id)


def _seen(tenant_id: str, principal_id: str) -> Optional[bool]:
    """Whether the organization's directory has the principal; None when it cannot say."""
    from motet.core.security.principal_directory import directory_enabled, get_principal_directory

    if not directory_enabled():
        return None
    try:
        return principal_id in get_principal_directory().lookup([tenant_id], [principal_id])
    except Exception as exc:
        logger.warning("grant_principal_lookup_failed", tenant_id=tenant_id, principal_id=principal_id,
                       error=str(exc), error_type=type(exc).__name__)
        return None


_ADMIN_RESPONSES: Dict[Union[int, str], Dict[str, Any]] = {
    401: {"description": "Not authenticated"}, 403: {"description": "Not the tenant's admin"}}
_CUT_OFF_RESPONSES: Dict[Union[int, str], Dict[str, Any]] = {
    **_ADMIN_RESPONSES, 503: {"description": "The change could not be recorded; try again"}}


def _cut_off_change(change: Any, tenant_id: str, principal_id: str, actor: str) -> bool:
    """Run ``disable_person``, ``enable_person`` or ``sign_out_person``; 503 when the record cannot be written."""
    from motet.core.records.postgres import RecordError

    try:
        return bool(change(tenant_id, principal_id, actor=actor))
    except RecordError as exc:
        logger.error("principal_cut_off_unrecorded", tenant_id=tenant_id, principal_id=principal_id,
                     error=str(exc), error_type=type(exc).__name__, exc_info=True)
        raise HTTPException(status_code=503, detail="The change could not be recorded; try again") from exc


@router.post("/principals/{principal_id}/disable", response_model=PrincipalStateResponse,
             summary="Disable a principal",
             responses={200: {"description": "Disabled"}, 400: {"description": "The caller named themself"},
                        **_CUT_OFF_RESPONSES})
async def disable_principal(
    principal_id: str,
    tenant_id: Optional[str] = Query(None, description="Tenant (defaults to the caller's)"),
    principal: Principal = Depends(get_authenticated_principal),
) -> PrincipalStateResponse:
    """Stop issuing and renewing grants for a principal, and stop resolving credentials on its behalf.

    Grants it already holds stop at their next refresh or resolve, within their 15-minute life.
    The principal is also refused on every API route within 5 seconds, whatever token it holds
    and however it signs in.
    Any id is disabled, known or not, so that someone already removed can be cut off; `seen` says
    whether the organization's directory has it. Nobody disables themself.
    """
    import asyncio

    from motet.core.security.principal_cutoffs import disable_person

    tid = _admin_tenant(principal, tenant_id)
    if principal_id == principal.id:
        raise HTTPException(status_code=400, detail="You cannot disable yourself; ask another admin")
    changed = await asyncio.to_thread(_cut_off_change, disable_person, tid, principal_id, principal.id)
    seen = await asyncio.to_thread(_seen, tid, principal_id)
    return PrincipalStateResponse(tenant_id=tid, principal_id=principal_id, disabled=True, changed=changed, seen=seen)


@router.post("/principals/{principal_id}/enable", response_model=PrincipalStateResponse,
             summary="Enable a principal again", responses={200: {"description": "Enabled"}, **_CUT_OFF_RESPONSES})
async def enable_principal(
    principal_id: str,
    tenant_id: Optional[str] = Query(None, description="Tenant (defaults to the caller's)"),
    principal: Principal = Depends(get_authenticated_principal),
) -> PrincipalStateResponse:
    """Let a disabled principal get grants and credential resolves again; `changed` is false when it was not disabled.

    A token issued to the principal before this moment stays refused, so nothing it held while
    disabled works again: the person signs in again, or their application fetches a new token.
    """
    import asyncio

    from motet.core.security.principal_cutoffs import enable_person

    tid = _admin_tenant(principal, tenant_id)
    changed = await asyncio.to_thread(_cut_off_change, enable_person, tid, principal_id, principal.id)
    # Enabling checks no directory: an id that was disabled is enabled whoever it is.
    return PrincipalStateResponse(tenant_id=tid, principal_id=principal_id, disabled=False, changed=changed, seen=None)


def _end_sign_in_sessions(principal_id: str) -> List[str]:
    """End the sign-in sessions Motet holds for the person; their identity-provider refresh tokens."""
    from motet.core.distributed.redis_manager import get_sync_redis_client
    from motet.core.security import sign_in_sessions

    return sign_in_sessions.end_person(get_sync_redis_client("auth"), principal_id)


@router.post("/principals/{principal_id}/sign-out", response_model=PrincipalSignOutResponse,
             summary="Sign a principal out everywhere",
             responses={200: {"description": "Signed out"}, **_CUT_OFF_RESPONSES})
async def sign_out_principal(
    principal_id: str,
    tenant_id: Optional[str] = Query(None, description="Tenant (defaults to the caller's)"),
    principal: Principal = Depends(get_authenticated_principal),
) -> PrincipalSignOutResponse:
    """Refuse every token issued to a principal before now, and end the person's sign-in sessions.

    For a lost device or a token that leaked. The principal stays enabled: the person signs in
    again, or their application fetches a new token from the organization's identity provider.
    Tokens are refused in this tenant within 5 seconds. When the organization's directory has the
    person, the sign-in sessions the stack holds for them (each browser and CLI) are ended too,
    here and at the stack's identity provider, which signs them out of every organization they
    belong to. Work already running as the principal is not stopped; disable the principal for that.
    """
    import asyncio

    from motet.core.config import get_config
    from motet.core.security.principal_cutoffs import sign_out_person
    from motet.interfaces.api.v1.auth import _end_at_identity_provider

    tid = _admin_tenant(principal, tenant_id)
    await asyncio.to_thread(_cut_off_change, sign_out_person, tid, principal_id, principal.id)
    seen = await asyncio.to_thread(_seen, tid, principal_id)
    refresh_tokens: List[str] = []
    if seen:
        refresh_tokens = await asyncio.to_thread(_end_sign_in_sessions, principal_id)
        await _end_at_identity_provider(get_config(), refresh_tokens)
    logger.info("principal_sign_out", tenant_id=tid, principal_id=principal_id, by=principal.id,
                sessions_ended=len(refresh_tokens), seen=seen)
    return PrincipalSignOutResponse(tenant_id=tid, principal_id=principal_id, signed_out=True,
                                    sessions_ended=len(refresh_tokens), seen=seen)


@router.get("/principals/disabled", response_model=DisabledPrincipalsResponse,
            summary="List a tenant's disabled principals", responses={200: {"description": "The list"}, **_ADMIN_RESPONSES})
async def list_disabled_principals(
    tenant_id: Optional[str] = Query(None, description="Tenant (defaults to the caller's)"),
    principal: Principal = Depends(get_authenticated_principal),
) -> DisabledPrincipalsResponse:
    """The principals of the tenant that currently get no grants."""
    from motet.core.security.user_grant_revocations import disabled_principals

    tid = _admin_tenant(principal, tenant_id)
    return DisabledPrincipalsResponse(tenant_id=tid, principals=disabled_principals(tid))


@router.post("/revoke", response_model=GrantRevokeResponse, summary="Revoke one user grant",
             responses={200: {"description": "Revoked"}, **_ADMIN_RESPONSES})
async def revoke_grant(
    body: GrantRevokeRequest,
    tenant_id: Optional[str] = Query(None, description="Tenant (defaults to the caller's)"),
    principal: Principal = Depends(get_authenticated_principal),
) -> GrantRevokeResponse:
    """Deny a grant (by jti), or all of one root command's work (by its id), at the exchange and the resolve.

    A jti is denied for a chain's life (a day), and with it every grant
    traded from it when it began a chain. A root command id denies every
    grant of that command's work for 30 days: its children, their re-mints
    and a resume, whatever their jti. An audit row
    names both. Neither id is checked: grants are not listed when they are
    issued, so a jti no grant has is denied like any other.
    """
    import time

    from motet.core.security.user_grant_revocations import revoke_grant as _revoke
    from motet.core.security.user_grants import GRANT_CHAIN_MAX_SECONDS

    from motet.core.security.user_grant_revocations import revoke_root

    jti, root = (body.jti or "").strip(), (body.root_command_id or "").strip()
    if not jti and not root:
        raise HTTPException(status_code=400, detail="Name a grant's jti, a root command id, or both")
    tid = _admin_tenant(principal, tenant_id)
    if jti:
        # The jti alone does not say when the grant expires or whether it began a chain: deny for a chain's life.
        _revoke(tid, jti, time.time() + GRANT_CHAIN_MAX_SECONDS)
    if root:
        revoke_root(tid, root)
    return GrantRevokeResponse(tenant_id=tid, jti=jti or None, root_command_id=root or None)
