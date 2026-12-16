"""
Motet - Boot Manifest Signing (platform side)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    A Firecracker host boots nothing from the runtime bucket that the
    platform has not signed. When the platform publishes a bundle disk (a
    hosted bundle's packages, a workspace image stack), the host pushes the
    disk and its manifest and answers with the manifest the bucket now
    holds; the platform signs that manifest here and writes the signature
    beside it (``<manifest>.sig``). The deployer signs the bake set the same
    way at each golden cut.

    The key is an ECDSA P-256 key in AWS KMS (``boot_signing_key_id``):
    it never leaves KMS, and the identity the platform workers sign with
    (``boot_signing_aws_*``) may only sign with it. No host holds either;
    hosts hold the public key. The signature is over the manifest's
    canonical JSON (keys sorted, no spaces), sent to KMS as its SHA-256
    digest (``ECDSA_SHA_256``).

Dependencies:
    - boto3: KMS ``Sign`` (in the ``core`` dependency group, so in every
      image the platform workers run)
    - motet.core.artifacts.s3_transport: writing the signature object
    - motet.core.config: the key and its identity

Usage:
    from motet.core.security.boot_signing import sign_published_manifest

    sign_published_manifest("s3://bucket/runtime/bundle-ab12.sqsh.manifest.json", manifest)

Notes:
    - A platform without the key configured cannot publish a bundle disk:
      ``BootSigningError``, and the publish fails.
    - The host agent's ``motet_firecracker.boot_signing.canonical`` and the
      deployer's build the same bytes; a unit test holds them to one form.
"""

from __future__ import annotations

import base64
import hashlib
import json
from typing import Any, Dict, Optional

import structlog

from motet.core.config import Config, get_config

logger = structlog.get_logger(__name__)

SIGNATURE_SUFFIX = ".sig"
SIGNING_ALGORITHM = "ECDSA_SHA_256"


class BootSigningError(RuntimeError):
    """The platform could not sign a boot manifest (no key configured, KMS refused, the signature not written)."""


def canonical(manifest: Dict[str, Any]) -> bytes:
    """The bytes a manifest's signature covers: its JSON with keys sorted and no spaces."""
    return json.dumps(manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _kms_client(config: Config) -> Any:
    import boto3

    if not (config.boot_signing_aws_access_key_id and config.boot_signing_aws_secret_access_key):
        raise BootSigningError("no boot-signing identity (MOTET_BOOT_SIGNING_AWS_ACCESS_KEY_ID and its secret)")
    region = str(config.boot_signing_region or config.artifact_store_s3_region or "").strip()
    if not region:
        raise BootSigningError("no boot-signing region (MOTET_BOOT_SIGNING_REGION)")
    return boto3.session.Session(
        aws_access_key_id=config.boot_signing_aws_access_key_id,
        aws_secret_access_key=config.boot_signing_aws_secret_access_key,
        region_name=region,
    ).client("kms")


def sign_manifest(manifest: Dict[str, Any], *, kms_client: Any = None, config: Optional[Config] = None) -> str:
    """The platform's signature over ``manifest`` (base64 DER), made in KMS."""
    config = config or get_config()
    key_id = str(config.boot_signing_key_id or "").strip()
    if not key_id:
        raise BootSigningError("no boot-signing key (MOTET_BOOT_SIGNING_KEY_ID): the platform cannot sign what hosts boot")
    client = kms_client or _kms_client(config)
    try:
        answer = client.sign(KeyId=key_id, Message=hashlib.sha256(canonical(manifest)).digest(), MessageType="DIGEST",
                             SigningAlgorithm=SIGNING_ALGORITHM)
    except Exception as exc:
        logger.error("boot_signing_kms_sign_failed", key_id=key_id, error=str(exc), error_type=type(exc).__name__)
        raise BootSigningError(f"KMS did not sign: {exc}") from exc
    return base64.b64encode(answer["Signature"]).decode("ascii")


def sign_published_manifest(manifest_key: str, manifest: Dict[str, Any], *, kms_client: Any = None,
                            transport: Any = None) -> str:
    """Sign the manifest the bucket holds at ``manifest_key`` (``s3://bucket/path``) and write ``<key>.sig``; its key."""
    if not manifest_key.startswith("s3://") or not isinstance(manifest, dict) or not manifest:
        raise BootSigningError(f"nothing to sign at {manifest_key!r}")
    bucket, _, path = manifest_key[len("s3://"):].partition("/")
    signature = sign_manifest(manifest, kms_client=kms_client)
    if transport is None:
        from motet.core.artifacts.s3_transport import make_s3_transport

        transport = make_s3_transport(get_config(), bucket=bucket)
    try:
        transport.put(path + SIGNATURE_SUFFIX, signature.encode("ascii"), content_type="text/plain")
    except Exception as exc:
        logger.error("boot_signing_signature_write_failed", key=manifest_key, error=str(exc),
                     error_type=type(exc).__name__)
        raise BootSigningError(f"the signature for {manifest_key} was not written: {exc}") from exc
    logger.info("boot_manifest_signed", key=manifest_key)
    return manifest_key + SIGNATURE_SUFFIX
