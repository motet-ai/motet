"""
Motet - Seat Artifact Credentials

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-11

Description:
    How a Firecracker seat reaches its tenant's artifacts in S3 without
    holding a key to the bucket. Two halves:

    - The API side (``issue_seat_credentials``): for a seat's vault lease,
      assume the stack's seat artifact role (``seat_artifact_role_arn``)
      with a session policy that allows object get, put and delete under
      ``{prefix}/tenant/{tenant}/`` and listing with that prefix, and
      return the temporary credentials. The session is named after the
      seat, so CloudTrail says which seat used them.
    - The seat side (``SeatLeaseCredentialProvider``): the obstore
      credential provider the S3 transport uses when
      ``artifact_store_s3_credential_source`` is ``seat_lease``. It asks
      ``POST /api/v1/artifacts/seat-credentials`` (beside the vault resolve
      URL the seat already has) with its lease, on the first object
      operation and again when fewer than five minutes are left.

Dependencies:
    - boto3: STS AssumeRole on the API (the instance role's session)
    - httpx: the seat's call to the API
    - motet.core.config: role, lifetime, bucket and prefix

Usage:
    # API (the seat-credentials endpoint)
    creds = issue_seat_credentials("acme", seat_id="core_ab12cd34")

    # Seat (the S3 transport builds it from config)
    provider = SeatLeaseCredentialProvider()
    credential = provider()   # obstore S3Credential

Notes:
    - Tenant ids are checked before they go into a policy: a tenant id with
      a character outside ``[a-z0-9._-]`` is refused, so no wildcard or path
      separator can widen the prefix.
    - Credentials live in the provider, inside the transport, inside the
      artifact store singleton, which is dropped before every snapshot; the
      lease itself is scrubbed at quiesce. No snapshot holds either.
    - An instance-role session that assumes a role gets at most one hour.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, Optional

import structlog

from motet.core.config import Config, get_config

logger = structlog.get_logger(__name__)

SEAT_CREDENTIALS_PATH = "/api/v1/artifacts/seat-credentials"
_RESOLVE_PATH = "/api/v1/vault/resolve"
# Refetch when fewer than this many seconds are left.
REFRESH_MARGIN_SECONDS = 300.0
_TENANT_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,127}$")
_SESSION_NAME_RE = re.compile(r"[^\w+=,.@-]")


class SeatCredentialError(RuntimeError):
    """Seat artifact credentials could not be issued or fetched."""


# --- the API side ---------------------------------------------------------


def tenant_object_prefix(tenant_id: str, config: Optional[Config] = None) -> str:
    """``{prefix}/tenant/{tenant}/``: where every object of the tenant lives (``S3ArtifactStore._object_key``)."""
    config = config or get_config()
    # A validator, not a normalizer: an id that is not already canonical is refused.
    tenant = str(tenant_id or "").strip()
    if not _TENANT_RE.match(tenant):
        raise SeatCredentialError(f"tenant id {tenant_id!r} cannot scope artifact credentials")
    prefix = str(config.artifact_store_s3_prefix or "artifacts").strip("/")
    return f"{prefix}/tenant/{tenant}/"


def session_policy(bucket: str, object_prefix: str) -> Dict[str, Any]:
    """The inline session policy: one tenant's objects, and listing only under them."""
    return {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Action": ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"],
                "Resource": f"arn:aws:s3:::{bucket}/{object_prefix}*",
            },
            {
                "Effect": "Allow",
                "Action": "s3:ListBucket",
                "Resource": f"arn:aws:s3:::{bucket}",
                "Condition": {"StringLike": {"s3:prefix": f"{object_prefix}*"}},
            },
        ],
    }


def _session_name(seat_id: str) -> str:
    """An STS RoleSessionName (2..64 of ``[\\w+=,.@-]``) naming the seat."""
    name = _SESSION_NAME_RE.sub("-", f"seat-{seat_id or 'unknown'}")
    return name[:64]


def _sts_client(config: Config) -> Any:
    import boto3

    return boto3.session.Session().client("sts", region_name=config.artifact_store_s3_region or None)


def issue_seat_credentials(
    tenant_id: str, *, seat_id: str, config: Optional[Config] = None, sts_client: Any = None
) -> Dict[str, Any]:
    """Temporary credentials for one tenant's artifact objects, for the seat ``seat_id``.

    Raises ``SeatCredentialError`` when the platform issues none (no role,
    no S3 store), the tenant id cannot scope a policy, or STS refuses.
    """
    config = config or get_config()
    role_arn = str(config.seat_artifact_role_arn or "").strip()
    bucket = str(config.artifact_store_s3_bucket or "").strip()
    if not role_arn or str(config.artifact_store_backend or "").lower() != "s3" or not bucket:
        raise SeatCredentialError("this platform issues no seat artifact credentials")
    object_prefix = tenant_object_prefix(tenant_id, config)
    client = sts_client or _sts_client(config)
    try:
        answer = client.assume_role(
            RoleArn=role_arn,
            RoleSessionName=_session_name(seat_id),
            Policy=json.dumps(session_policy(bucket, object_prefix), separators=(",", ":")),
            DurationSeconds=int(config.seat_artifact_credential_seconds),
        )
    except Exception as exc:
        logger.error("seat_artifact_credentials_refused", tenant_id=tenant_id, seat_id=seat_id,
                     error=str(exc), error_type=type(exc).__name__)
        raise SeatCredentialError(f"STS refused the seat artifact role: {type(exc).__name__}") from exc
    creds = answer["Credentials"]
    expiration = creds["Expiration"]
    expires_at = expiration.timestamp() if isinstance(expiration, datetime) else float(expiration)
    logger.info("seat_artifact_credentials_issued", tenant_id=tenant_id, seat_id=seat_id,
                expires_in_s=round(expires_at - time.time()))
    return {
        "access_key_id": creds["AccessKeyId"],
        "secret_access_key": creds["SecretAccessKey"],
        "session_token": creds["SessionToken"],
        "expires_at": expires_at,
        "bucket": bucket,
        "prefix": object_prefix,
    }


# --- the seat side --------------------------------------------------------


def seat_credentials_url() -> Optional[str]:
    """The API's seat-credentials endpoint, beside the vault resolve URL a leased seat has; None without one."""
    resolve = (os.environ.get("MOTET_VAULT_RESOLVE_URL") or "").strip()
    if _RESOLVE_PATH not in resolve:
        return None
    return resolve[: resolve.index(_RESOLVE_PATH)] + SEAT_CREDENTIALS_PATH


class SeatLeaseCredentialProvider:
    """obstore ``S3CredentialProvider``: the tenant's credentials, fetched with the seat's lease and kept until near expiry."""

    def __init__(self, *, timeout_seconds: float = 10.0) -> None:
        self._timeout = float(timeout_seconds)
        self._lock = threading.Lock()
        self._cached: Optional[Dict[str, Any]] = None
        self._expires_at = 0.0

    def __call__(self) -> Dict[str, Any]:
        with self._lock:
            if self._cached is not None and self._expires_at - time.time() > REFRESH_MARGIN_SECONDS:
                return self._cached
            self._cached, self._expires_at = self._fetch()
            return self._cached

    def _fetch(self) -> tuple:
        import httpx

        url = seat_credentials_url()
        lease = (os.environ.get("MOTET_VAULT_AUTH_TOKEN") or "").strip()
        if not url or not lease:
            raise SeatCredentialError("this seat has no vault lease or resolve URL to ask for artifact credentials")
        started = time.perf_counter()
        try:
            response = httpx.post(url, headers={"Authorization": f"Bearer {lease}"}, timeout=self._timeout)
            response.raise_for_status()
            body = response.json()
        except Exception as exc:
            logger.error("seat_artifact_credentials_fetch_failed", error=str(exc), error_type=type(exc).__name__)
            raise SeatCredentialError(f"artifact credentials unavailable: {type(exc).__name__}") from exc
        expires_at = float(body["expires_at"])
        logger.info("seat_artifact_credentials_fetched", expires_in_s=round(expires_at - time.time()),
                    duration_ms=round((time.perf_counter() - started) * 1000, 1))
        credential = {
            "access_key_id": str(body["access_key_id"]),
            "secret_access_key": str(body["secret_access_key"]),
            "token": str(body["session_token"]),
            "expires_at": datetime.fromtimestamp(expires_at, timezone.utc),
        }
        return credential, expires_at


__all__ = [
    "REFRESH_MARGIN_SECONDS", "SEAT_CREDENTIALS_PATH", "SeatCredentialError", "SeatLeaseCredentialProvider",
    "issue_seat_credentials", "seat_credentials_url", "session_policy", "tenant_object_prefix",
]
