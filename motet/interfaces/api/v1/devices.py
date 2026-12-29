"""
Motet - Devices API

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    A person registers, lists and revokes their own devices: the machines
    whose files, commands and clipboard their agents can reach through the
    device runtime (``motet device``). The list says for each device
    whether a relay holds it now (``connected``) and which device tools it
    offered the last time the broker held its link (``tools``; null before
    that), which Chat Explorer shows. They keep their own command rules
    for each device (``/{device_id}/rules``): a command pattern
    (``git push *``) and ``allow``, ``ask`` or ``deny``. Inside the
    device's sandbox a command no rule matches runs without asking, so
    ``ask`` and ``deny`` add prompts and refusals and ``allow`` saves the
    prompt a device without a sandbox would show. The organization's
    rules still come first: a person's ``allow`` never lifts an
    organization's ``ask`` or ``deny``.

        GET    /api/v1/devices/{device_id}/rules             the device's rules
        POST   /api/v1/devices/{device_id}/rules             add one
        DELETE /api/v1/devices/{device_id}/rules/{rule_id}   remove one

    Registration takes the device's static public key (X25519, made on the
    device) and returns, once, the device token the device presents to the
    device relay, with what the device needs to open its link: the relay's
    public address (``MOTET_DEVICE_RELAY_PUBLIC_ADDRESS``), the PEM of the
    CA its TLS is verified with when the stack has its own
    (``MOTET_DEVICE_RELAY_CA_FILE``), and the organization's device broker
    public key, which the device holds its Noise session to.

Dependencies:
    - fastapi: router and HTTP errors
    - motet.core.devices.registry: DeviceRegistry
    - motet.core.devices.keys: the organization's broker public key
    - motet.interfaces.api.v1.vault: the API's vault service (the broker key row)
    - motet_sdk.link.noise: public keys as base64 text, checked

Usage:
    from motet.interfaces.api.v1.devices import router

Notes:
    - A device belongs to the person who registered it, in their
      organization; only they revoke it or see its rules. The
      organization's admin lists every live device in it
      (``GET /api/v1/devices/organization``): owner, name, dates,
      connected now, sandboxed, how many rules; never a key or a rule.
    - A stack without ``MOTET_DEVICE_RELAY_PUBLIC_ADDRESS`` refuses
      registration (503): a device could not connect.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Sequence

import structlog
from fastapi import APIRouter, Depends, HTTPException, Response, status
from pydantic import BaseModel, Field

from ..shared.auth import get_authenticated_principal
from ..shared.models import PrincipalLabel
from ..shared.principals import resolve_principals
from ..shared.scope import ManageAppScope, get_manage_app_scope, organization_admin
from ....core.devices.registry import DeviceRecord, DeviceRegistry, DeviceRule
from ....core.types import Principal
from motet_sdk.link.noise import decode_public_key, encode_public_key

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/api/v1/devices", tags=["devices"])

ENV_RELAY_PUBLIC_ADDRESS = "MOTET_DEVICE_RELAY_PUBLIC_ADDRESS"
ENV_RELAY_CA_FILE = "MOTET_DEVICE_RELAY_CA_FILE"


class DeviceRegistrationRequest(BaseModel):
    """A device to register for the signed-in person."""

    device_name: str = Field(
        default="device",
        min_length=1,
        max_length=120,
        description="The device's name, as the person will see it in their device list",
        json_schema_extra={"example": "matt-macbook"},
    )
    public_key: str = Field(
        ...,
        description="The device's static X25519 public key, base64 (32 bytes); the device keeps the private key",
        json_schema_extra={"example": "q0z8wCqH3fV0mG2Yb5vH1n8oW0d4b2k3r9y7x6t5s4c="},
    )


class DeviceRegistrationResponse(BaseModel):
    """A registered device and what it needs to open its link (the token is shown once)."""

    device_id: str = Field(..., description="The device's id", json_schema_extra={"example": "3f1c2a9e-..."})
    device_token: str = Field(..., description="The device's secret token for the device relay; shown once",
                              json_schema_extra={"example": "ld_..."})
    principal_id: str = Field(..., description="The person the device belongs to")
    tenant_id: str = Field(..., description="The organization the device belongs to")
    relay_address: str = Field(..., description="The device relay's public host:port (TLS)",
                               json_schema_extra={"example": "devices.motet.dev:6393"})
    relay_ca_pem: Optional[str] = Field(
        None, description="PEM of the CA the relay's certificate is verified with, when the stack has its own CA")
    broker_public_key: str = Field(
        ..., description="The organization's device broker public key (X25519, base64) the device opens its link to")


class DeviceInfo(BaseModel):
    """One of the person's devices (no secret)."""

    device_id: str = Field(..., description="The device's id")
    device_name: str = Field(..., description="The device's name")
    tenant_id: str = Field(..., description="The organization the device belongs to")
    created_at: str = Field(..., description="When it was registered (ISO 8601)")
    last_connected_at: Optional[str] = Field(
        default=None, description="When it last connected to a relay (ISO 8601), if it has",
        json_schema_extra={"example": "2026-10-17T20:11:00Z"},
    )
    connected: bool = Field(
        default=False, description="A relay holds its link now, so the person's agents can use it",
        json_schema_extra={"example": True},
    )
    tools: Optional[List[str]] = Field(
        default=None,
        description="The device tools it offered the last time the organization's device broker held its link, "
                    "which is what its owner shares; null when the broker has not held it yet (a device is "
                    "connected before its first use)",
        json_schema_extra={"example": ["core.device_clipboard_read", "core.device_clipboard_write"]},
    )


class OrganizationDevice(BaseModel):
    """One of the organization's devices, as its admin sees it: metadata only, never a key or a rule."""

    device_id: str = Field(..., description="The device's id")
    device_name: str = Field(..., description="The device's name", json_schema_extra={"example": "ada-laptop"})
    principal_id: str = Field(..., description="The person who registered it", json_schema_extra={"example": "ada"})
    created_at: str = Field(..., description="When it was registered (ISO 8601)")
    last_connected_at: Optional[str] = Field(default=None, description="When it last connected to a relay (ISO 8601)")
    connected: bool = Field(..., description="A relay holds its link now")
    sandboxed: Optional[bool] = Field(
        default=None, description="Whether it runs commands in its sandbox, as it said when it last linked; null "
                                  "when it has not linked yet")
    runs_outside_sandbox: bool = Field(
        default=False, description="Its owner lets it run a command outside its sandbox when they approve it")
    rule_count: int = Field(0, description="How many command rules its owner keeps for it")


class OrganizationDevices(BaseModel):
    """The organization's live devices and the owners' names."""

    tenant_id: str = Field(..., description="The organization", json_schema_extra={"example": "acme"})
    devices: List[OrganizationDevice] = Field(default_factory=list, description="By owner, then name")
    principals: Dict[str, PrincipalLabel] = Field(default_factory=dict, description="Names for the owners")


class DeviceRuleView(BaseModel):
    """One of the person's command rules for a device."""

    rule_id: str = Field(..., description="The rule's id")
    pattern: str = Field(..., description="Command pattern: words, a last * for any further words",
                         json_schema_extra={"example": "git push *"})
    effect: str = Field(..., description="allow, ask or deny", json_schema_extra={"example": "ask"})
    created_at: str = Field("", description="When it was added (ISO 8601)")


class DeviceRuleCreate(BaseModel):
    """A command rule to add to one of the person's devices."""

    pattern: str = Field(..., min_length=1, max_length=200,
                         description="Command pattern: words compared one by one, * within a word, a last * for any "
                                     "further words", json_schema_extra={"example": "git push *"})
    effect: Literal["allow", "ask", "deny"] = Field(..., description="allow (no prompt), ask (you decide each time) "
                                                                      "or deny (never runs)",
                                                     json_schema_extra={"example": "ask"})


def _rule_view(rule: DeviceRule) -> DeviceRuleView:
    return DeviceRuleView(rule_id=rule.rule_id, pattern=rule.pattern, effect=rule.effect.value,
                          created_at=rule.created_at)


def _info(record: DeviceRecord, *, connected: bool = False, tools: Optional[Sequence[str]] = None) -> DeviceInfo:
    return DeviceInfo(device_id=record.device_id, device_name=record.device_name, tenant_id=record.tenant_id,
                      created_at=record.created_at, last_connected_at=record.last_connected_at,
                      connected=connected, tools=None if tools is None else list(tools))


def _person_devices(tenant_id: str, principal_id: str) -> List[DeviceInfo]:
    """The person's devices, each with whether a relay holds it now and the tools it offered at its last link."""
    from motet_sdk.link.device import DEVICE_TOOL_NAMES, device_tool_name

    from ....core.devices.presence import described, online_devices

    records = DeviceRegistry().list_devices(tenant_id, principal_id)
    online = set(online_devices(tenant_id, principal_id))
    offers = described(tenant_id, [r.device_id for r in records])
    rows: List[DeviceInfo] = []
    for record in records:
        offer = offers.get(record.device_id)
        tools = sorted({device_tool_name(leaf) for leaf in offer.tools} & DEVICE_TOOL_NAMES) if offer else None
        rows.append(_info(record, connected=record.device_id in online, tools=tools))
    return rows


def _relay_ca_pem() -> Optional[str]:
    path = (os.getenv(ENV_RELAY_CA_FILE) or "").strip()
    if not path:
        return None
    try:
        return Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        logger.error("device_relay_ca_unreadable", path=path, error=str(exc))
        raise HTTPException(status_code=503, detail="The device relay's CA certificate is not readable") from exc


def _person(principal: Principal) -> tuple:
    """(tenant, principal id) of a signed-in person; 400 without an organization."""
    tenant_id = str(principal.tenant_id or "").strip()
    if not tenant_id:
        raise HTTPException(status_code=400, detail="This sign-in carries no organization")
    return tenant_id, principal.id


@router.post(
    "/register",
    response_model=DeviceRegistrationResponse,
    status_code=status.HTTP_201_CREATED,
    responses={
        201: {"description": "Device registered; the token is in the response, once"},
        400: {"description": "No organization on the sign-in, or the public key is not a base64 X25519 key"},
        401: {"description": "Not signed in"},
        503: {"description": "This stack has no device relay for devices to reach"},
    },
)
async def register_device(body: DeviceRegistrationRequest,
                          principal: Principal = Depends(get_authenticated_principal)) -> DeviceRegistrationResponse:
    """Register a device for the signed-in person; returns its token once and what it needs to connect."""
    tenant_id, principal_id = _person(principal)
    relay_address = (os.getenv(ENV_RELAY_PUBLIC_ADDRESS) or "").strip()
    if not relay_address:
        raise HTTPException(status_code=503, detail=f"This stack has no device relay ({ENV_RELAY_PUBLIC_ADDRESS} is not set)")
    try:
        decode_public_key(body.public_key)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    from ....core.devices.keys import broker_public_key
    from .vault import get_vault_service

    broker_key = broker_public_key(get_vault_service(), tenant_id)
    record, token = DeviceRegistry().register(principal_id=principal_id, tenant_id=tenant_id,
                                              device_name=body.device_name, public_key=body.public_key)
    return DeviceRegistrationResponse(
        device_id=record.device_id, device_token=token, principal_id=principal_id, tenant_id=tenant_id,
        relay_address=relay_address, relay_ca_pem=_relay_ca_pem(),
        broker_public_key=encode_public_key(broker_key),
    )


@router.get(
    "",
    response_model=List[DeviceInfo],
    responses={200: {"description": "The signed-in person's devices"}, 401: {"description": "Not signed in"}},
)
async def list_devices(principal: Principal = Depends(get_authenticated_principal)) -> List[DeviceInfo]:
    """List the signed-in person's registered devices, each with whether it is connected now and what it offers."""
    import asyncio

    tenant_id, principal_id = _person(principal)
    return await asyncio.to_thread(_person_devices, tenant_id, principal_id)


@router.get(
    "/organization",
    response_model=OrganizationDevices,
    summary="List the organization's devices",
    description=(
        "Every live device registered in the organization, for its admin: the owner, name, when it registered "
        "and last connected, whether it is connected now, whether it runs commands in its sandbox (and whether "
        "its owner lets it run one outside), and how many rules its owner keeps. Never a key, token or rule. A "
        "platform admin names an organization with tenant_id."
    ),
    responses={200: {"description": "The organization's devices"}, 400: {"description": "No organization chosen"},
               401: {"description": "Not signed in"}, 403: {"description": "Not an admin of the organization"}},
)
async def list_organization_devices(
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_authenticated_principal),
) -> OrganizationDevices:
    """List every live device in the organization (its admin, or a platform admin naming it)."""
    import asyncio

    tenant_id, _platform_admin = organization_admin(principal, scope)
    devices = await asyncio.to_thread(_organization_devices, tenant_id)
    names = await resolve_principals([tenant_id], [d.principal_id for d in devices])
    return OrganizationDevices(tenant_id=tenant_id, devices=devices, principals=names)


def _organization_devices(tenant_id: str) -> List[OrganizationDevice]:
    from ....core.devices.presence import described, online_in_tenant
    from ....core.devices.shell_policy import DeviceShell

    registry = DeviceRegistry()
    records = registry.list_organization_devices(tenant_id)
    ids = [r.device_id for r in records]
    online = {d for ids_ in online_in_tenant(tenant_id).values() for d in ids_}
    offers = described(tenant_id, ids)
    counts = registry.rule_counts(tenant_id, ids)
    rows: List[OrganizationDevice] = []
    for record in records:
        offer = offers.get(record.device_id)
        shell = DeviceShell.from_described(record.device_id, offer.shell) if offer else None
        rows.append(OrganizationDevice(
            device_id=record.device_id, device_name=record.device_name, principal_id=record.principal_id,
            created_at=record.created_at, last_connected_at=record.last_connected_at,
            connected=record.device_id in online,
            sandboxed=shell.sandboxed if shell else None,
            runs_outside_sandbox=shell.escalation if shell else False,
            rule_count=counts.get(record.device_id, 0),
        ))
    return rows


@router.delete(
    "/{device_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    responses={204: {"description": "Device revoked"}, 401: {"description": "Not signed in"},
               404: {"description": "No such device of the signed-in person"}},
)
async def revoke_device(device_id: str, principal: Principal = Depends(get_authenticated_principal)) -> Response:
    """Revoke one of the signed-in person's devices: its token stops working and its link is refused."""
    tenant_id, principal_id = _person(principal)
    if not DeviceRegistry().revoke(tenant_id, principal_id, device_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Device not found")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


_RULE_ERRORS: Dict[int | str, Dict[str, Any]] = {401: {"description": "Not signed in"},
                                                 404: {"description": "No such device of the signed-in person"}}


@router.get("/{device_id}/rules", response_model=List[DeviceRuleView], summary="List a device's command rules",
            responses={200: {"description": "The device's rules, oldest first"}, **_RULE_ERRORS})
async def list_device_rules(device_id: str,
                            principal: Principal = Depends(get_authenticated_principal)) -> List[DeviceRuleView]:
    """The signed-in person's command rules for one of their devices."""
    tenant_id, principal_id = _person(principal)
    try:
        return [_rule_view(r) for r in DeviceRegistry().rules(tenant_id, principal_id, device_id)]
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("/{device_id}/rules", response_model=DeviceRuleView, status_code=status.HTTP_201_CREATED,
             summary="Add a command rule to a device",
             responses={201: {"description": "The rule (the existing one when it is there already)"},
                        422: {"description": "Not a command pattern, or the device has the most rules it keeps"},
                        **_RULE_ERRORS})
async def add_device_rule(device_id: str, body: DeviceRuleCreate,
                          principal: Principal = Depends(get_authenticated_principal)) -> DeviceRuleView:
    """Add a command rule to one of the signed-in person's devices."""
    from motet_sdk.shell_rules import Effect

    tenant_id, principal_id = _person(principal)
    try:
        rule = DeviceRegistry().add_rule(tenant_id, principal_id, device_id, pattern=body.pattern,
                                         effect=Effect(body.effect))
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    return _rule_view(rule)


@router.delete("/{device_id}/rules/{rule_id}", status_code=status.HTTP_204_NO_CONTENT, response_class=Response,
               summary="Remove a command rule from a device",
               responses={204: {"description": "Rule removed"}, 404: {"description": "No such device or rule"},
                          401: {"description": "Not signed in"}})
async def remove_device_rule(device_id: str, rule_id: str,
                             principal: Principal = Depends(get_authenticated_principal)) -> Response:
    """Remove one of the signed-in person's command rules for a device."""
    tenant_id, principal_id = _person(principal)
    try:
        removed = DeviceRegistry().remove_rule(tenant_id, principal_id, device_id, rule_id)
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    if not removed:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No such rule")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


__all__ = ["router"]
