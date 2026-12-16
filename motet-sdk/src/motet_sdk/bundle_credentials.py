"""
Motet SDK - A bundle's private credential space and its declared secrets

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-16

Description:
    Every bundle has a private credential space in its tenant's vault.
    ``motet.vault.get_credential``, ``store_credential`` and
    ``delete_credential`` called from a bundle's code take a short name
    (``"api_key"``) and reach the vault id this module maps it to:

    - ``bundle:{bundle_id}:{name}`` for the tenant scope (the default):
      one value the bundle keeps for its tenant;
    - ``bundle:{bundle_id}:user:{principal_id}:{name}`` for
      ``scope="user"``: one value per user, the user running the command.

    A name is a short word (letters, digits, ``_``, ``.``, ``-``; no
    ``:``), so no bundle can name another bundle's space or a shared row.
    The tenant's shared credentials (the values the organization stored
    for its bundles to share: API keys, tokens, credentials under a name
    it chose) are read with ``get_shared_credential``, ``get_api_key``
    and ``get_bearer_token``, only for names the
    manifest's ``permissions.credentials`` declares, and never written by a
    bundle. A person's sign-in and the tokens in a person's Lockbox are
    that person's, not shared credentials, and no vault method reads
    them (``motet_sdk.vault_ids.person_entry_refusal``); to act as a
    person at a service a bundle calls an MCP server's tool, or uses the
    person's entry with ``motet.lockbox.use`` (``motet_sdk.lockbox``).

    The manifest's ``secrets:`` list declares the values an admin sets on
    the bundle (name, description, required). They are stored in the
    bundle's space as ``{"value": "..."}`` and read with
    ``get_credential(name)``; a required secret that is missing raises
    ``BundleSecretMissing``, naming it.

    Pure: no I/O, no environment, no runtime. The seat's ``motet.vault``
    helper, the bundle process's upcall servicer, the platform's vault and
    bundle APIs and the local runtime stand-in
    (``motet_sdk.testing.LocalRuntime``) all call these functions, so a
    laptop resolves the same id a seat resolves.

Dependencies:
    - re: the name and bundle id patterns
    - dataclasses: the parsed id and the declared secret

Usage:
    from motet_sdk.bundle_credentials import (
        bundle_credential_id, parse_bundle_credential, parse_secrets,
    )

    bundle_credential_id("weather", "api_key")                       # "bundle:weather:api_key"
    bundle_credential_id("weather", "token", scope="user", principal_id="ada")
    # "bundle:weather:user:ada:token"
    parse_bundle_credential("bundle:weather:user:ada:token")
    # BundleCredentialRef(bundle_id="weather", name="token", principal_id="ada")
    secrets, problems = parse_secrets({"secrets": [{"name": "api_key", "required": True}]})

Notes:
    - The mapped id is never a platform credential or a tenant key: the
      ``bundle:`` prefix is the bundle's alone. Command code outside a
      bundle and the generic vault API are refused ``bundle:`` ids
      (``bundle_space_refusal``); a bundle's values are set on the bundle.
    - A principal id may hold ``:``; the name never does, so the last
      segment of a user-scope id is always the name.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

BUNDLE_CREDENTIAL_PREFIX = "bundle:"
USER_SEGMENT = "user"
SCOPE_TENANT = "tenant"
SCOPE_USER = "user"
SCOPES: Tuple[str, ...] = (SCOPE_TENANT, SCOPE_USER)
SECRETS_KEY = "secrets"
SECRET_VALUE_FIELD = "value"
NAME_MAX_LENGTH = 128
SECRET_DESCRIPTION_MAX_LENGTH = 500

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]*$")
_BUNDLE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
_WRITES = ("store_credential", "delete_credential")


class BundleSecretMissing(LookupError):
    """A secret the bundle's manifest declares as required has not been set for this tenant."""

    def __init__(self, bundle_id: str, name: str, *, message: Optional[str] = None) -> None:
        super().__init__(message or secret_missing_message(bundle_id, name))
        self.bundle_id = bundle_id
        self.name = name

    def details(self) -> Dict[str, str]:
        """What an error reply carries for it across the bundle process session."""
        return {"exception": type(self).__name__, "message": str(self), "bundle_id": self.bundle_id,
                "name": self.name}


@dataclass(frozen=True)
class BundleCredentialRef:
    """A vault id in a bundle's space: whose space, which name, and the user for a user-scope value."""

    bundle_id: str
    name: str
    principal_id: str = ""

    @property
    def scope(self) -> str:
        return SCOPE_USER if self.principal_id else SCOPE_TENANT


@dataclass(frozen=True)
class DeclaredSecret:
    """One entry of the manifest's ``secrets:``."""

    name: str
    description: str = ""
    required: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {"name": self.name, "description": self.description, "required": self.required}


def credential_name_refusal(name: Any) -> Optional[str]:
    """Why ``name`` cannot name a value in a bundle's space, or None when it can."""
    text = name if isinstance(name, str) else ""
    if not text:
        return "a credential name is a non-empty string"
    if len(text) > NAME_MAX_LENGTH:
        return f"a credential name is at most {NAME_MAX_LENGTH} characters"
    if ":" in text:
        return (f"{text!r} is not a credential name: a bundle names its own values with a short name "
                "(letters, digits, '_', '.', '-'; no ':')")
    if not _NAME_RE.match(text):
        return (f"{text!r} is not a credential name: letters, digits, '_', '.', '-', "
                "starting with a letter or digit")
    return None


def bundle_space_prefix(bundle_id: str) -> str:
    """The prefix every vault id in ``bundle_id``'s space starts with."""
    return f"{BUNDLE_CREDENTIAL_PREFIX}{bundle_id}:"


def bundle_credential_id(bundle_id: str, name: str, *, scope: str = SCOPE_TENANT, principal_id: str = "") -> str:
    """The vault id ``motet.vault`` reaches for ``name`` in ``bundle_id``'s space; ValueError when it cannot.

    ``scope="tenant"`` (the default) is one value for the tenant;
    ``scope="user"`` one value for ``principal_id``, which is then required.
    """
    bundle = str(bundle_id or "").strip()
    if not _BUNDLE_ID_RE.match(bundle):
        raise ValueError(f"{bundle_id!r} is not a bundle name")
    reason = credential_name_refusal(name)
    if reason:
        raise ValueError(reason)
    if scope == SCOPE_TENANT:
        return f"{bundle_space_prefix(bundle)}{name}"
    if scope == SCOPE_USER:
        principal = str(principal_id or "").strip()
        if not principal:
            raise ValueError("scope='user' needs the command's principal, and this command has none")
        return f"{bundle_space_prefix(bundle)}{USER_SEGMENT}:{principal}:{name}"
    raise ValueError(f"scope is one of {', '.join(SCOPES)}, not {scope!r}")


def is_bundle_credential(credential_id: Any) -> bool:
    """True for a vault id in some bundle's space (``bundle:…``)."""
    return isinstance(credential_id, str) and credential_id.strip().startswith(BUNDLE_CREDENTIAL_PREFIX)


def parse_bundle_credential(credential_id: Any) -> Optional[BundleCredentialRef]:
    """The bundle, name and user of a ``bundle:`` vault id; None when it is not a well-formed one."""
    if not is_bundle_credential(credential_id):
        return None
    rest = credential_id.strip()[len(BUNDLE_CREDENTIAL_PREFIX):]
    bundle, sep, tail = rest.partition(":")
    if not sep or not _BUNDLE_ID_RE.match(bundle):
        return None
    user_prefix = f"{USER_SEGMENT}:"
    if tail.startswith(user_prefix) and ":" in tail[len(user_prefix):]:
        principal, _, name = tail[len(user_prefix):].rpartition(":")
        if not principal or credential_name_refusal(name):
            return None
        return BundleCredentialRef(bundle_id=bundle, name=name, principal_id=principal)
    if credential_name_refusal(tail):
        return None
    return BundleCredentialRef(bundle_id=bundle, name=tail)


def bundle_of_credential(credential_id: Any) -> Optional[str]:
    """The bundle whose space a ``bundle:`` vault id is in; None for any other id."""
    ref = parse_bundle_credential(credential_id)
    return ref.bundle_id if ref else None


def bundle_space_refusal(method: str, credential_id: str) -> Optional[str]:
    """The ``PermissionError`` message for code that names a bundle's space directly, else None.

    Command code outside a bundle, a bundle's shared reads, and the generic
    vault API never reach ``bundle:`` ids: a bundle reaches its own space
    by short name, and an admin sets a bundle's secrets on the bundle.
    """
    if not is_bundle_credential(credential_id):
        return None
    verb = "change" if method in _WRITES else "read"
    return (f"motet.vault.{method}() cannot {verb} {credential_id.strip()!r}: a bundle's credentials are "
            "reached by the bundle's own code, and its secrets are set on the bundle")


def secret_missing_message(bundle_id: str, name: str) -> str:
    """What a command of a bundle that needs setup is told when it reads a required secret that is not set."""
    return (f"bundle {bundle_id!r} needs setup: its required secret {name!r} is not set "
            f"(set it on the bundle: Manage, or motet bundle secrets set {bundle_id} {name})")


def secret_hint(value: Any) -> str:
    """The last four characters of a secret value, for the status the API and Manage show; '' when short."""
    text = value if isinstance(value, str) else ""
    return text[-4:] if len(text) >= 8 else ""


def secret_value(credential_data: Any) -> Optional[str]:
    """The string a secret holds (``{"value": ...}``), or None."""
    if isinstance(credential_data, dict):
        value = credential_data.get(SECRET_VALUE_FIELD)
        return value if isinstance(value, str) else None
    return None


def parse_secrets(manifest: Any) -> Tuple[List[DeclaredSecret], List[str]]:
    """The manifest's ``secrets:`` as declared secrets, and a problem for each entry that was dropped."""
    raw = manifest.get(SECRETS_KEY) if isinstance(manifest, dict) else None
    if raw is None:
        return [], []
    if not isinstance(raw, (list, tuple)):
        return [], ["secrets is a list of {name, description, required}"]
    out: List[DeclaredSecret] = []
    problems: List[str] = []
    seen: set = set()
    for index, entry in enumerate(raw):
        if isinstance(entry, str):
            entry = {"name": entry}
        if not isinstance(entry, dict):
            problems.append(f"secrets[{index}] is a mapping with a name")
            continue
        unknown = sorted(set(entry) - {"name", "description", "required"})
        if unknown:
            problems.append(f"secrets[{index}] has unknown keys: {', '.join(unknown)}")
            continue
        name = entry.get("name")
        reason = credential_name_refusal(name)
        if reason:
            problems.append(f"secrets[{index}]: {reason}")
            continue
        if name in seen:
            problems.append(f"secrets[{index}]: {name!r} is declared twice")
            continue
        description = entry.get("description", "")
        if description is None:
            description = ""
        if not isinstance(description, str) or len(description) > SECRET_DESCRIPTION_MAX_LENGTH:
            problems.append(f"secrets[{index}]: description is text of at most {SECRET_DESCRIPTION_MAX_LENGTH} characters")
            continue
        required = entry.get("required", False)
        if not isinstance(required, bool):
            problems.append(f"secrets[{index}]: required is true or false")
            continue
        seen.add(name)
        out.append(DeclaredSecret(name=name, description=description.strip(), required=required))
    return out, problems


def declared_secrets_of(manifest: Any) -> List[Dict[str, Any]]:
    """The manifest's valid ``secrets:`` entries as the catalog carries them."""
    return [secret.to_dict() for secret in parse_secrets(manifest)[0]]


def required_secret_names(manifest: Any) -> List[str]:
    """The names of the secrets the manifest declares as required."""
    return [secret.name for secret in parse_secrets(manifest)[0] if secret.required]


__all__ = [
    "BUNDLE_CREDENTIAL_PREFIX",
    "BundleCredentialRef",
    "BundleSecretMissing",
    "DeclaredSecret",
    "NAME_MAX_LENGTH",
    "SCOPES",
    "SCOPE_TENANT",
    "SCOPE_USER",
    "SECRETS_KEY",
    "SECRET_VALUE_FIELD",
    "bundle_credential_id",
    "bundle_of_credential",
    "bundle_space_prefix",
    "bundle_space_refusal",
    "credential_name_refusal",
    "declared_secrets_of",
    "is_bundle_credential",
    "parse_bundle_credential",
    "parse_secrets",
    "required_secret_names",
    "secret_hint",
    "secret_missing_message",
    "secret_value",
]
