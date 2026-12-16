"""
Motet - Principals an Identity Provider Vouches For

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-07

Description:
    How a person signed in by one of an organization's identity providers
    is named. Their principal id is ``idp:{provider_id}:{subject}``, and
    their principal carries the claim ``provider`` with the provider's id.
    The id alone says which provider vouched for them, so code that holds
    only a principal id (a worker counting spend) can tell.

Dependencies:
    - none (standard library only; importable on every worker)

Usage:
    from motet.core.security.provider_principals import principal_provider, provider_id_of

    principal_provider(principal)             # "portal", or None for anyone else
    provider_id_of("idp:portal:user-17")      # "portal"

Notes:
    - A provider id holds no colon (``[a-z0-9-]``), so the id splits at
      the first colon after the prefix; the subject may hold colons
"""

from __future__ import annotations

from typing import Any, Optional

PRINCIPAL_PREFIX = "idp:"
PROVIDER_CLAIM = "provider"


def provider_principal_id(provider_id: str, subject: str) -> str:
    """The principal id of ``subject`` as ``provider_id`` vouches for it."""
    return f"{PRINCIPAL_PREFIX}{provider_id}:{subject}"


def provider_id_of(principal_id: Optional[str]) -> Optional[str]:
    """The provider a principal id names (``idp:{provider_id}:{subject}``), or None for any other id."""
    text = str(principal_id or "")
    if not text.startswith(PRINCIPAL_PREFIX):
        return None
    provider_id, separator, subject = text[len(PRINCIPAL_PREFIX):].partition(":")
    return provider_id if provider_id and separator and subject else None


def principal_provider(principal: Any) -> Optional[str]:
    """The id of the identity provider that vouched for ``principal``, or None for everyone else."""
    claims = getattr(principal, "claims", None) or {}
    provider = claims.get(PROVIDER_CLAIM)
    return str(provider) if provider and str(getattr(principal, "id", "")).startswith(PRINCIPAL_PREFIX) else None


__all__ = ["PRINCIPAL_PREFIX", "PROVIDER_CLAIM", "principal_provider", "provider_id_of", "provider_principal_id"]
