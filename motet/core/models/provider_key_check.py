"""
Motet - Provider Key Validation Call

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-12

Description:
    One cheap authenticated call to a provider (listing its models) that
    says whether a tenant's key works before it is stored, and again when
    an admin tests it. A key the provider refuses (401/403), or an
    endpoint that does not answer as the provider would, is reported with
    a message the admin reads; the key is never in the message or a log.

    A key without a ``base_url`` is checked from wherever this runs (the
    API). A key with one is checked only in a process bound to the tenant
    (``tenant_bound_process``): the providers API stages it and asks the
    tenant's own worker seat to run ``core.provider_key_check``.

Dependencies:
    - motet.core.tools.portal_http: the HTTP call (awaits on a command portal)
    - motet.core.models.provider_keys: the key document, endpoint rules

Usage:
    from motet.core.models.provider_key_check import check_provider_key

    result = check_provider_key("openai", document)
    if not result.ok:
        raise HTTPException(400, result.message)

Notes:
    - Providers answer ``GET {base}/models``; Anthropic takes ``x-api-key``
      and ``anthropic-version``, Gemini ``x-goog-api-key``, the rest a
      bearer token (OpenAI also its organization and project headers).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple

import structlog

from motet.core.models.provider_keys import PROVIDER_LABELS, ProviderKeyDocument, tenant_bound_process, validate_base_url

logger = structlog.get_logger(__name__)

# The provider's own endpoint.
_DEFAULT_BASES: Dict[str, str] = {
    "openai": "https://api.openai.com/v1",
    "anthropic": "https://api.anthropic.com/v1",
    "gemini": "https://generativelanguage.googleapis.com/v1beta",
    "xai": "https://api.x.ai/v1",
    "moonshot": "https://api.moonshot.ai/v1",
    "deepseek": "https://api.deepseek.com",
    "meta": "https://api.meta.ai/v1",
}

_TIMEOUT_SECONDS = 15.0


@dataclass(frozen=True)
class KeyCheck:
    """The outcome of one validation call."""

    ok: bool
    message: str
    status_code: Optional[int] = None
    models: Tuple[str, ...] = ()

    def as_dict(self) -> Dict[str, Any]:
        return {"ok": self.ok, "message": self.message, "status_code": self.status_code, "models": list(self.models)}


def _model_ids(response: Any) -> Tuple[str, ...]:
    """The model ids a ``/models`` answer lists (OpenAI-style ``data``, Anthropic ``data``, Gemini ``models``)."""
    try:
        import json

        body = json.loads(getattr(response, "text", "") or "{}")
    except ValueError:
        return ()
    if not isinstance(body, dict):
        return ()
    rows = body.get("data") or body.get("models") or []
    ids: List[str] = []
    for row in rows if isinstance(rows, list) else []:
        name = (row.get("id") or row.get("name") or "") if isinstance(row, dict) else ""
        if name:
            ids.append(str(name).split("/", 1)[-1] if str(name).startswith("models/") else str(name))
    return tuple(ids[:500])


def unpriced_models(provider: str, doc: ProviderKeyDocument, listed: Tuple[str, ...]) -> List[str]:
    """Of the models a key's own endpoint lists, those with neither a catalog price nor a price on the key."""
    if not doc.base_url:
        return []
    from motet.core.cost.pricing import get_model_pricing

    out = [m for m in listed if m not in doc.models and get_model_pricing(provider, m) is None]
    return sorted(out)[:50]


def _label(provider: str) -> str:
    return PROVIDER_LABELS.get(provider, provider)


def _headers(provider: str, doc: ProviderKeyDocument) -> Dict[str, str]:
    if provider == "anthropic":
        return {"x-api-key": doc.api_key, "anthropic-version": "2023-06-01"}
    if provider == "gemini":
        return {"x-goog-api-key": doc.api_key}
    headers = {"Authorization": f"Bearer {doc.api_key}"}
    if doc.organization:
        headers["OpenAI-Organization"] = doc.organization
    if doc.project:
        headers["OpenAI-Project"] = doc.project
    return headers


def check_provider_key(
    provider: str,
    doc: ProviderKeyDocument,
    *,
    request: Optional[Callable[..., Any]] = None,
) -> KeyCheck:
    """List the provider's models with ``doc``'s key (and endpoint): ok, or why not."""
    provider = (provider or "").strip().lower()
    if provider not in _DEFAULT_BASES:
        return KeyCheck(False, f"Unknown provider {provider!r}")
    if doc.base_url:
        if not tenant_bound_process():
            return KeyCheck(False, f"{_label(provider)} endpoints are checked only from the organization's own seat")
        refusal = validate_base_url(doc.base_url)
        if refusal:
            return KeyCheck(False, f"The endpoint is refused: {refusal}")
    base = (doc.base_url or _DEFAULT_BASES[provider]).rstrip("/")
    if request is None:
        from motet.core.tools.portal_http import portal_request as request
    try:
        response = request("GET", f"{base}/models", headers=_headers(provider, doc), timeout=_TIMEOUT_SECONDS)
    except Exception as exc:
        logger.warning("provider_key_check_unreachable", provider=provider, endpoint=base,
                       error_type=type(exc).__name__)
        return KeyCheck(False, f"Could not reach {_label(provider)} at {base} ({type(exc).__name__})")
    status = int(getattr(response, "status_code", 0) or 0)
    logger.info("provider_key_checked", provider=provider, status_code=status, own_endpoint=bool(doc.base_url),
                last_four=doc.last_four)
    if 200 <= status < 300:
        return KeyCheck(True, f"{_label(provider)} accepted the key", status, _model_ids(response))
    if status in (401, 403):
        return KeyCheck(False, f"{_label(provider)} rejected the key (HTTP {status})", status)
    return KeyCheck(False, f"{_label(provider)} answered HTTP {status} to listing its models; the key was not "
                           "confirmed", status)


__all__ = ["KeyCheck", "check_provider_key", "unpriced_models"]
