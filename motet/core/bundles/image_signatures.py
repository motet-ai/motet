"""
Motet - MCP Server Image Signatures

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-16

Description:
    What publish records about a tenant's MCP server image's signature,
    read with Sigstore's ``cosign`` (pinned in the platform image) on the
    image the source names, before it is copied:

    - ``verified``: the source names a signer (``source.signed_by``:
      certificate identity and OIDC issuer) and a keyless signature from
      that signer verifies; a signer named that does not verify, or a
      stack that cannot check it, refuses the publish;
    - ``signed``: no signer named, and the image carries a keyless
      signature that verifies; its signers are recorded where cosign
      reports them (cosign 3's bundle format does not);
    - ``unsigned``: no signature found;
    - ``unchecked``: cosign is not installed, or the check failed for
      another reason (recorded), with no signer named.

    A signature is not required: most public MCP images are unsigned.

Dependencies:
    - cosign on PATH (the platform worker image's platform-deps stage)
    - motet.core.utils.async_helpers: the subprocess off the loop

Usage:
    signature = signature_status("ghcr.io/x/y@sha256:...", signed_by={
        "identity": "https://github.com/x/y/.github/workflows/release.yml@refs/tags/v1.2.0",
        "issuer": "https://token.actions.githubusercontent.com"})
    # {"status": "verified", "signers": [{"subject": ..., "issuer": ...}]}

Notes:
    - cosign verifies against Sigstore's public trust root, which it
      fetches into ``TUF_ROOT`` (a directory of its own under /tmp) and
      Rekor; the registry is read anonymously.
    - A check takes at most ``COSIGN_TIMEOUT_SECONDS``.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from typing import Any, Dict, List, Optional

import structlog

logger = structlog.get_logger(__name__)

COSIGN = "cosign"
COSIGN_TIMEOUT_SECONDS = 90
TUF_ROOT = "/tmp/motet-sigstore"
_NO_SIGNATURE = ("no signatures found", "no matching signatures")


class SignatureRefused(Exception):
    """The source named a signer, and its signature did not verify (or could not be checked)."""


def _signers(stdout: str) -> List[Dict[str, str]]:
    """Each verified signature's certificate subject and issuer, where ``cosign verify --output json`` gives them.

    cosign 3's bundle-format signatures carry neither in that output, so a signed image may list no signers; a
    signer named in ``signed_by`` is still checked exactly.
    """
    try:
        found = json.loads(stdout or "[]")
    except json.JSONDecodeError:
        return []
    out: List[Dict[str, str]] = []
    for item in found if isinstance(found, list) else []:
        optional = item.get("optional") if isinstance(item, dict) else None
        if isinstance(optional, dict) and optional.get("Subject"):
            signer = {"subject": str(optional.get("Subject") or ""), "issuer": str(optional.get("Issuer") or "")}
            if signer not in out:
                out.append(signer)
    return out


def _cosign(argv: List[str]) -> subprocess.CompletedProcess:
    from motet.core.utils.async_helpers import run_blocking_io
    from motet.core.utils.tool_environment import tool_environment

    env = tool_environment({"TUF_ROOT": TUF_ROOT})
    return run_blocking_io(subprocess.run, argv, capture_output=True, text=True, timeout=COSIGN_TIMEOUT_SECONDS,
                           check=False, env=env)


def signature_status(image_ref: str, *, signed_by: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """What publish records of ``image_ref``'s signature; raises ``SignatureRefused`` for a named signer that fails."""
    if shutil.which(COSIGN) is None:
        if signed_by:
            raise SignatureRefused("this stack cannot check signatures (cosign is not installed), and the source "
                                   "names its signer")
        return {"status": "unchecked", "reason": "cosign is not installed on this stack"}
    if signed_by:
        who = ["--certificate-identity", str(signed_by.get("identity") or ""),
               "--certificate-oidc-issuer", str(signed_by.get("issuer") or "")]
    else:
        who = ["--certificate-identity-regexp", ".+", "--certificate-oidc-issuer-regexp", ".+"]
    try:
        proc = _cosign([COSIGN, "verify", "--output", "json", *who, image_ref])
    except subprocess.TimeoutExpired:
        proc = None
    if proc is not None and proc.returncode == 0:
        return {"status": "verified" if signed_by else "signed", "signers": _signers(proc.stdout)}
    if proc is None:
        text = "cosign did not answer in time"
    else:
        lines = (proc.stderr or proc.stdout or "").strip().splitlines()
        text = (lines[-1] if lines else "cosign failed")[:300]
    logger.info("mcp_image_signature_not_verified", image_ref=image_ref, signer_named=bool(signed_by), reason=text)
    if signed_by:
        raise SignatureRefused(f"the image's signature from {signed_by.get('identity')!r} did not verify: {text}")
    if any(marker in text.lower() for marker in _NO_SIGNATURE):
        return {"status": "unsigned"}
    return {"status": "unchecked", "reason": text}


__all__ = ["COSIGN", "SignatureRefused", "signature_status"]
