"""
Motet SDK - Webhook sources: signatures, event types, event kinds

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-08

Description:
    A tenant registers a webhook source (a name and a kind); the platform
    receives ``POST /api/v1/events/{source}`` for it, checks the request
    with this module, and appends the payload to the tenant's event stream
    as ``webhook.{source}.{type}``, which bundle event handlers
    (``@motet.on("webhook.github.pull_request")``) subscribe to.

    Three kinds of source, each with the sender's own signature scheme:

    ==========  =====================================================  ============================  =================================
    Kind        Signature                                              Event type                    Delivery id
    ==========  =====================================================  ============================  =================================
    ``github``  ``X-Hub-Signature-256: sha256=HMAC(secret, body)``     ``X-GitHub-Event``            ``X-GitHub-Delivery``
    ``stripe``  ``Stripe-Signature: t=..,v1=HMAC(secret, "t.body")``   the body's ``type``           the body's ``id``
    ``generic`` ``X-Motet-Signature: sha256=HMAC(secret, "ts.body")``  ``X-Motet-Event``, the        ``X-Motet-Delivery``, else the
                with ``X-Motet-Timestamp: ts``                         body's ``type``, ``received`` signature
    ==========  =====================================================  ============================  =================================

    Stripe and generic signatures carry a time and are refused outside
    ``TOLERANCE_SECONDS`` (300) of now, so a captured request cannot be
    replayed later; every delivery id is accepted once (the platform keeps
    the ids it saw for a day). An event type becomes a kind segment
    (``normalize_type``: lower case, ``[a-z0-9_]``, at most 64 characters:
    Stripe's ``invoice.paid`` is ``invoice_paid``).

    ``sign_generic`` gives a sender of a ``generic`` source the headers to
    send with a body.

    Pure: no I/O, no environment, no runtime. The platform's receiver and
    a sender's own code use the same functions.

Dependencies:
    - hmac / hashlib: HMAC-SHA256 and constant-time comparison
    - json: the Stripe and generic bodies' ``type`` and ``id``

Usage:
    from motet_sdk.webhooks import sign_generic, verify, webhook_kind, WebhookRefused

    headers = sign_generic(secret, body, event_type="order.created")   # a sender of a generic source
    verified = verify("generic", secret, headers, body)                  # the platform
    webhook_kind("shop-orders", verified.event_type)                     # "webhook.shop-orders.order_created"

Notes:
    - Header names compare without case.
    - A body is bytes as received; a signature over anything else (a
      re-serialized JSON) does not verify.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import time
from dataclasses import dataclass
from typing import Any, Dict, Mapping, Optional

KIND_GITHUB = "github"
KIND_STRIPE = "stripe"
KIND_GENERIC = "generic"
SOURCE_KINDS = (KIND_GITHUB, KIND_STRIPE, KIND_GENERIC)
TOLERANCE_SECONDS = 300
NAMESPACE = "webhook"
SOURCE_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
_TYPE_CHARS = re.compile(r"[^a-z0-9_]+")


class WebhookRefused(Exception):
    """A request the platform does not accept; ``status`` is the HTTP answer."""

    def __init__(self, reason: str, status: int = 401) -> None:
        super().__init__(reason)
        self.reason = reason
        self.status = status


@dataclass(frozen=True)
class Verified:
    """What a verified request says: its event type (normalized) and its delivery id."""

    event_type: str
    delivery_id: str


def source_name_problem(name: Any) -> Optional[str]:
    """Why ``name`` cannot name a webhook source, or None."""
    if not isinstance(name, str) or not SOURCE_NAME.match(name):
        return "a source name is 1 to 40 of a-z, 0-9 and -, starting with a letter or digit"
    return None


def normalize_type(raw: Any) -> str:
    """An event type as a kind segment: lower case, ``[a-z0-9_]``, at most 64 characters; ``received`` when empty."""
    text = _TYPE_CHARS.sub("_", str(raw or "").strip().lower()).strip("_")[:64].strip("_")
    return text or "received"


def webhook_kind(source: str, event_type: str) -> str:
    """The event kind a delivery is appended as: ``webhook.{source}.{type}``."""
    return f"{NAMESPACE}.{source}.{normalize_type(event_type)}"


def _header(headers: Mapping[str, Any], name: str) -> str:
    wanted = name.lower()
    for key, value in headers.items():
        if str(key).lower() == wanted:
            return str(value or "").strip()
    return ""


def _hmac(secret: str, message: bytes) -> str:
    return hmac.new(str(secret).encode("utf-8"), message, hashlib.sha256).hexdigest()


def _body_json(body: bytes) -> Dict[str, Any]:
    try:
        parsed = json.loads(body.decode("utf-8")) if body else {}
    except (UnicodeDecodeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _fresh(timestamp: str, now: float) -> None:
    try:
        sent = int(timestamp)
    except (TypeError, ValueError):
        raise WebhookRefused("the signature carries no valid timestamp") from None
    if abs(now - sent) > TOLERANCE_SECONDS:
        raise WebhookRefused(f"the signature's timestamp is more than {TOLERANCE_SECONDS} s from now")


def _verify_github(secret: str, headers: Mapping[str, Any], body: bytes) -> Verified:
    signature = _header(headers, "X-Hub-Signature-256")
    if not signature.startswith("sha256="):
        raise WebhookRefused("missing X-Hub-Signature-256")
    if not hmac.compare_digest(signature[len("sha256="):], _hmac(secret, body)):
        raise WebhookRefused("the signature does not match")
    delivery = _header(headers, "X-GitHub-Delivery")
    if not delivery:
        raise WebhookRefused("missing X-GitHub-Delivery", status=400)
    return Verified(normalize_type(_header(headers, "X-GitHub-Event")), delivery)


def _verify_stripe(secret: str, headers: Mapping[str, Any], body: bytes, now: float) -> Verified:
    parts: Dict[str, list] = {}
    for item in _header(headers, "Stripe-Signature").split(","):
        key, _, value = item.strip().partition("=")
        if key and value:
            parts.setdefault(key, []).append(value)
    timestamp = (parts.get("t") or [""])[0]
    if not timestamp or not parts.get("v1"):
        raise WebhookRefused("missing Stripe-Signature")
    expected = _hmac(secret, timestamp.encode("utf-8") + b"." + body)
    if not any(hmac.compare_digest(candidate, expected) for candidate in parts["v1"]):
        raise WebhookRefused("the signature does not match")
    _fresh(timestamp, now)
    payload = _body_json(body)
    delivery = str(payload.get("id") or "")
    if not delivery:
        raise WebhookRefused("the Stripe event has no id", status=400)
    return Verified(normalize_type(payload.get("type")), delivery)


def _verify_generic(secret: str, headers: Mapping[str, Any], body: bytes, now: float) -> Verified:
    signature = _header(headers, "X-Motet-Signature")
    timestamp = _header(headers, "X-Motet-Timestamp")
    if not signature.startswith("sha256=") or not timestamp:
        raise WebhookRefused("missing X-Motet-Signature or X-Motet-Timestamp")
    if not hmac.compare_digest(signature[len("sha256="):], _hmac(secret, timestamp.encode("utf-8") + b"." + body)):
        raise WebhookRefused("the signature does not match")
    _fresh(timestamp, now)
    event_type = _header(headers, "X-Motet-Event") or str(_body_json(body).get("type") or "")
    delivery = _header(headers, "X-Motet-Delivery") or signature[len("sha256="):]
    return Verified(normalize_type(event_type), delivery)


def verify(kind: str, secret: str, headers: Mapping[str, Any], body: bytes, *, now: Optional[float] = None) -> Verified:
    """Check a request for a source of ``kind`` signed with ``secret``; ``WebhookRefused`` when it does not hold."""
    if not secret:
        raise WebhookRefused("the source has no signing secret", status=503)
    moment = time.time() if now is None else float(now)
    if kind == KIND_GITHUB:
        return _verify_github(secret, headers, body)
    if kind == KIND_STRIPE:
        return _verify_stripe(secret, headers, body, moment)
    if kind == KIND_GENERIC:
        return _verify_generic(secret, headers, body, moment)
    raise WebhookRefused(f"unknown source kind {kind!r}", status=500)


def unsigned(kind: str, headers: Mapping[str, Any], body: bytes) -> Verified:
    """The event type and delivery id of a request authenticated another way (a service account's token)."""
    payload = _body_json(body)
    if kind == KIND_GITHUB:
        return Verified(normalize_type(_header(headers, "X-GitHub-Event")),
                        _header(headers, "X-GitHub-Delivery") or hashlib.sha256(body).hexdigest())
    if kind == KIND_STRIPE:
        return Verified(normalize_type(payload.get("type")), str(payload.get("id") or hashlib.sha256(body).hexdigest()))
    event_type = _header(headers, "X-Motet-Event") or str(payload.get("type") or "")
    return Verified(normalize_type(event_type), _header(headers, "X-Motet-Delivery") or hashlib.sha256(body).hexdigest())


def sign_generic(secret: str, body: bytes, *, event_type: str = "", delivery_id: str = "",
                 timestamp: Optional[int] = None) -> Dict[str, str]:
    """The headers a sender of a ``generic`` source sends with ``body``."""
    ts = str(int(time.time()) if timestamp is None else int(timestamp))
    headers = {"X-Motet-Timestamp": ts,
               "X-Motet-Signature": "sha256=" + _hmac(secret, ts.encode("utf-8") + b"." + body),
               "Content-Type": "application/json"}
    if event_type:
        headers["X-Motet-Event"] = event_type
    if delivery_id:
        headers["X-Motet-Delivery"] = delivery_id
    return headers


__all__ = [
    "KIND_GENERIC",
    "KIND_GITHUB",
    "KIND_STRIPE",
    "NAMESPACE",
    "SOURCE_KINDS",
    "TOLERANCE_SECONDS",
    "Verified",
    "WebhookRefused",
    "normalize_type",
    "sign_generic",
    "source_name_problem",
    "unsigned",
    "verify",
    "webhook_kind",
]
