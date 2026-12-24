"""
Motet SDK - Vault credential ids that belong to the platform

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-18

Description:
    The vault ids no command or bundle code reads or changes through
    ``motet.vault``, whatever its manifest's ``credentials`` names:

    - platform-shared credentials (``PLATFORM_VAULT_CREDENTIAL_IDS``: the
      platform's own provider keys and configuration, such as
      ``openai_api_key``);
    - platform-private credentials (``platform:…``, such as the user grant
      signing key);
    - tenant key-encryption keys (``encryption:tenant:{tid}`` and its kept
      versions ``:v{n}``);
    - a tenant's own provider keys (``provider:{provider}``, such as
      ``provider:openai``): only runtime model inference reads them, so no
      bundle, the tenant's own included, receives one;
    - a tenant's webhook signing secrets (``webhook:{source}``): only the
      API's webhook receiver reads them, so no bundle, seat or device can
      forge a delivery;
    - a tenant's device broker key (``device_broker:key``): only the
      tenant's device broker seat reads it, so nothing else can stand in
      for the broker its devices trust;
    - a remote MCP server's key (``mcp_server:{server}:key``): set through
      the remote servers API and read only by the tenant's worker seats,
      which send it sealed to that server's seat;
    - a person's own entries: their sign-in to a service
      (``oauth:tokens:…``) and a token they saved in their Lockbox
      (``lockbox:entry:…``). They belong to that person and are used only
      through the Lockbox, by an MCP server or a tools bundle the person
      allowed. Code that needs to act as a person at a service calls that
      server's tool, or ``motet.lockbox.use``; no ``motet.vault`` method
      reads one;
    - an organization's own Lockbox entry (``lockbox:org:…``): a token a
      tenant admin saved for the organization, used only through the
      Lockbox by the servers an admin allowed, as the principals an admin
      shared it with. No ``motet.vault`` method reads or changes one.

    The check is on the id the vault reads, not the argument:
    ``get_api_key("openai")`` reads ``openai_api_key`` and
    ``get_bearer_token(s)`` ``{s}_bearer_token``. Each is a shared row
    the organization stored under that id.

    Pure: no I/O, no environment, no runtime. The seat's ``motet.vault``
    helper, the platform's vault API and the local runtime stand-in
    (``motet_sdk.testing.LocalRuntime``) all ask these functions, so a
    refusal on a laptop is the refusal a seat gives, word for word.

Dependencies:
    - typing: the optional refusal message

Usage:
    from motet_sdk.vault_ids import is_platform_only_credential, is_tenant_kek_credential, vault_platform_refusal

    is_platform_only_credential("openai_api_key")        # True
    is_platform_shared_credential("openai_api_key")      # True: one row for every tenant
    is_tenant_kek_credential("encryption:tenant:acme")   # True
    is_provider_credential("provider:openai")            # True: a tenant's own key
    vault_platform_refusal("get_api_key", "openai")
    # "motet.vault.get_api_key() cannot read 'openai_api_key': platform credentials ..."
    vault_platform_refusal("get_credential", "github")   # None
    is_person_entry_credential("oauth:tokens:google_workspace:acme:default:ada")   # True: a person's sign-in
    person_entry_refusal("get_shared_credential", "oauth:tokens:google_workspace:acme:default:ada")
    # "motet.vault.get_shared_credential() cannot read 'oauth:tokens:…': a person's sign-in ..."

Notes:
    - ``motet.vault`` raises ``PermissionError(vault_platform_refusal(...))``
      before the bundle permission check. On a seat a hosted bundle's
      upcall is judged by the manifest first (``PermissionRefused``) and
      the helper's ``PermissionError`` comes back as the builtin.
    - A person's entry is refused with the same words by the permission
      policy too (``motet_sdk.permissions.refusal``, before the manifest
      is read), so the answer does not depend on what a manifest's
      ``credentials`` names: ``"*"``, a glob or the id itself.
"""

from __future__ import annotations

from typing import Dict, Optional

# Shared platform vault credential ids: one row, ``motet:vault:…``, that the
# runtime reads for every tenant. A tenant's own rows live under
# ``{tid}:vault:…`` and are never read across tenants.
PLATFORM_VAULT_CREDENTIAL_IDS: frozenset[str] = frozenset(
    {
        "openai_api_key",
        "anthropic_api_key",
        "xai_api_key",
        "gemini_api_key",
        "moonshot_api_key",
        "deepseek_api_key",
        "meta_api_key",
        "github_personal_token",
        "langfuse",
        "system_config",
    }
)

# Platform-private vault credential ids: rows only the API and the platform
# worker read in-process, such as the user grant signing key.
PLATFORM_PRIVATE_CREDENTIAL_PREFIX = "platform:"

# Tenant key-encryption keys: ``encryption:tenant:{tid}`` and its kept versions ``…:v{n}``.
TENANT_KEK_CREDENTIAL_PREFIX = "encryption:tenant:"

# A tenant's own provider keys: ``provider:{provider}`` in the tenant's home.
PROVIDER_CREDENTIAL_PREFIX = "provider:"

# A tenant's webhook signing secrets: ``webhook:{source}`` in the tenant's home.
WEBHOOK_SECRET_PREFIX = "webhook:"

# A tenant's device broker key pair: ``device_broker:key`` in the tenant's home,
# read only by the tenant's device broker seat.
DEVICE_BROKER_CREDENTIAL_PREFIX = "device_broker:"
DEVICE_BROKER_KEY_ID = "device_broker:key"

# A remote MCP server's key: ``mcp_server:{server}:key`` in the tenant's (or a project's) home,
# read only by the tenant's worker seats.
MCP_SERVER_CREDENTIAL_PREFIX = "mcp_server:"

# A person's own entries: their sign-in to a service and a token they saved in their Lockbox.
PERSON_SIGN_IN_CREDENTIAL_PREFIX = "oauth:tokens:"
LOCKBOX_ENTRY_CREDENTIAL_PREFIX = "lockbox:entry:"
# An organization's own entry: a token a tenant admin saved, ``lockbox:org:{entry}:{tenant}:{project|_all}``.
ORGANIZATION_ENTRY_CREDENTIAL_PREFIX = "lockbox:org:"

# ``motet.vault`` method -> the credential id it reads or changes, from its argument.
VAULT_METHOD_IDS: Dict[str, str] = {
    "get_credential": "{}",
    "store_credential": "{}",
    "delete_credential": "{}",
    "get_api_key": "{}_api_key",
    "get_bearer_token": "{}_bearer_token",
}
_VAULT_WRITES = frozenset({"store_credential", "delete_credential"})


def is_platform_private_credential(credential_id: str) -> bool:
    """True for a credential no seat lease may resolve, as itself or anyone."""
    return (credential_id or "").strip().startswith(PLATFORM_PRIVATE_CREDENTIAL_PREFIX)


def is_platform_shared_credential(credential_id: str) -> bool:
    """True for a platform-shared credential (``PLATFORM_VAULT_CREDENTIAL_IDS``, or one of their sub-ids): one row, read for every tenant."""
    key = (credential_id or "").strip()
    return TENANT_KEK_CREDENTIAL_PREFIX not in key and key.split(":", 1)[0] in PLATFORM_VAULT_CREDENTIAL_IDS


def is_platform_only_credential(credential_id: str) -> bool:
    """True for a credential only the platform writes or deletes: platform-shared and ``platform:`` ids."""
    key = (credential_id or "").strip()
    return is_platform_private_credential(key) or key.split(":", 1)[0] in PLATFORM_VAULT_CREDENTIAL_IDS


def is_tenant_kek_credential(credential_id: str) -> bool:
    """True for a tenant key-encryption key (``encryption:tenant:{tid}`` and its kept versions ``:v{n}``)."""
    return (credential_id or "").strip().startswith(TENANT_KEK_CREDENTIAL_PREFIX)


def is_provider_credential(credential_id: str) -> bool:
    """True for a tenant's own provider key (``provider:{provider}``): read only by runtime model inference."""
    return (credential_id or "").strip().startswith(PROVIDER_CREDENTIAL_PREFIX)


def is_webhook_secret_credential(credential_id: str) -> bool:
    """True for a tenant's webhook signing secret (``webhook:{source}``): read only by the API's webhook receiver."""
    return (credential_id or "").strip().startswith(WEBHOOK_SECRET_PREFIX)


def is_device_broker_credential(credential_id: str) -> bool:
    """True for a tenant's device broker key (``device_broker:…``): read only by its device broker seat."""
    return (credential_id or "").strip().startswith(DEVICE_BROKER_CREDENTIAL_PREFIX)


def is_mcp_server_credential(credential_id: str) -> bool:
    """True for a remote MCP server's key (``mcp_server:…``): read only by the tenant's worker seats."""
    return (credential_id or "").strip().startswith(MCP_SERVER_CREDENTIAL_PREFIX)


def is_person_sign_in_credential(credential_id: str) -> bool:
    """True for a person's sign-in to a service (``oauth:tokens:…``): that person's, used only through the Lockbox."""
    return (credential_id or "").strip().startswith(PERSON_SIGN_IN_CREDENTIAL_PREFIX)


def is_lockbox_entry_credential(credential_id: str) -> bool:
    """True for a token a person saved in their Lockbox (``lockbox:entry:…``)."""
    return (credential_id or "").strip().startswith(LOCKBOX_ENTRY_CREDENTIAL_PREFIX)


def is_organization_entry_credential(credential_id: str) -> bool:
    """True for an organization's own Lockbox entry (``lockbox:org:…``): used only through the Lockbox."""
    return (credential_id or "").strip().startswith(ORGANIZATION_ENTRY_CREDENTIAL_PREFIX)


def is_person_entry_credential(credential_id: str) -> bool:
    """True for a person's own entry: their sign-in or a token in their Lockbox."""
    return is_person_sign_in_credential(credential_id) or is_lockbox_entry_credential(credential_id)


def mcp_server_key_id(server_id: str) -> str:
    """The vault id of a remote MCP server's key (``mcp_server:linear:key``)."""
    return f"{MCP_SERVER_CREDENTIAL_PREFIX}{(server_id or '').strip()}:key"


def webhook_secret_id(source: str) -> str:
    """The vault id of a webhook source's signing secret (``webhook:github``)."""
    return f"{WEBHOOK_SECRET_PREFIX}{(source or '').strip().lower()}"


def provider_credential_id(provider: str) -> str:
    """The vault id of a tenant's key for ``provider`` (``provider:openai``)."""
    return f"{PROVIDER_CREDENTIAL_PREFIX}{(provider or '').strip().lower()}"


def vault_credential_id(method: str, name: str) -> str:
    """The id ``motet.vault.<method>(name)`` reads or changes (``get_api_key("openai")`` is ``openai_api_key``)."""
    return VAULT_METHOD_IDS.get(method, "{}").format(name)


def person_entry_refusal(method: str, name: str) -> Optional[str]:
    """The ``PermissionError`` message ``motet.vault.<method>(name)`` raises for a person's own entry, else None.

    A person's sign-in to a service and a token in their Lockbox are never
    given to command or bundle code, whatever a manifest declares.
    """
    credential_id = vault_credential_id(method, name)
    if not is_person_entry_credential(credential_id):
        return None
    verb = "change" if method in _VAULT_WRITES else "read"
    what = "a person's sign-in" if is_person_sign_in_credential(credential_id) else "a person's Lockbox entry"
    return (
        f"motet.vault.{method}() cannot {verb} {credential_id!r}: {what} is that person's own and no vault "
        "method reads or changes it; to act as the person at the service, call an MCP server's tool or, in a "
        "tools bundle's code, motet.lockbox.use(), each only when the person has allowed it"
    )


def vault_platform_refusal(method: str, name: str) -> Optional[str]:
    """The ``PermissionError`` message ``motet.vault.<method>(name)`` raises for a row it never reaches (a
    platform row, a key only one reader holds, a person's own entry), else None."""
    credential_id = vault_credential_id(method, name)
    verb = "change" if method in _VAULT_WRITES else "read"
    person = person_entry_refusal(method, name)
    if person:
        return person
    if is_organization_entry_credential(credential_id):
        return (
            f"motet.vault.{method}() cannot {verb} {credential_id!r}: an organization's Lockbox entry is used "
            "only through the Lockbox, by the MCP servers an admin allowed; call that server's tool"
        )
    if is_provider_credential(credential_id):
        return (
            f"motet.vault.{method}() cannot {verb} {credential_id!r}: "
            "provider keys are used only by the model commands; call a model through them"
        )
    if is_webhook_secret_credential(credential_id):
        return (
            f"motet.vault.{method}() cannot {verb} {credential_id!r}: "
            "webhook signing secrets are the platform's webhook receiver's; handle deliveries with @motet.on"
        )
    if is_device_broker_credential(credential_id):
        return (
            f"motet.vault.{method}() cannot {verb} {credential_id!r}: "
            "the device broker key is the tenant's device broker seat's own"
        )
    if is_mcp_server_credential(credential_id):
        return (
            f"motet.vault.{method}() cannot {verb} {credential_id!r}: "
            "a remote MCP server's key reaches only that server; call its tools"
        )
    if not (is_platform_only_credential(credential_id) or is_tenant_kek_credential(credential_id)):
        return None
    return (
        f"motet.vault.{method}() cannot {verb} {credential_id!r}: "
        "platform credentials and tenant encryption keys belong to the platform"
    )
