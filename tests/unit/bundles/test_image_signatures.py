"""
Motet - MCP Server Image Signatures Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-01

Description:
    What publish records of a tenant's MCP server image's signature, with
    cosign's answers faked: a named signer that verifies is ``verified``,
    one that does not (or a stack without cosign) refuses the publish; with
    no signer named a keyless signature is ``signed`` with its signers, none
    is ``unsigned``, another failure or no cosign is ``unchecked``. Publish
    records it before the copy and keeps a stored version's.

Dependencies:
    - pytest
    - motet.core.bundles.image_signatures: the module under test
    - motet.core.bundles.deploy: where publish records it

Usage:
    pytest tests/unit/bundles/test_image_signatures.py -q
"""

from __future__ import annotations

import json
import subprocess
from typing import Any, List

import pytest

from motet.core.bundles import image_signatures as sig

pytestmark = pytest.mark.unit

REF = "ghcr.io/acme/crm-mcp@sha256:" + "ab" * 32
SIGNER = {"identity": "https://github.com/acme/crm/.github/workflows/release.yml@refs/tags/v1",
          "issuer": "https://token.actions.githubusercontent.com"}
VERIFIED = json.dumps([{"critical": {}, "optional": {"Subject": SIGNER["identity"], "Issuer": SIGNER["issuer"]}}])


def _fake(monkeypatch: pytest.MonkeyPatch, returncode: int, stdout: str = "", stderr: str = "") -> List[List[str]]:
    seen: List[List[str]] = []

    def run(argv: List[str]) -> Any:
        seen.append(argv)
        return subprocess.CompletedProcess(argv, returncode, stdout, stderr)

    monkeypatch.setattr(sig.shutil, "which", lambda name: "/usr/local/bin/cosign")
    monkeypatch.setattr(sig, "_cosign", run)
    return seen


def test_a_named_signer_that_verifies_is_verified_and_one_that_does_not_refuses(monkeypatch) -> None:
    seen = _fake(monkeypatch, 0, VERIFIED)
    assert sig.signature_status(REF, signed_by=SIGNER) == {"status": "verified", "signers": [
        {"subject": SIGNER["identity"], "issuer": SIGNER["issuer"]}]}
    assert seen[0][:4] == ["cosign", "verify", "--output", "json"] and SIGNER["identity"] in seen[0]
    _fake(monkeypatch, 1, stderr="Error: no matching signatures: certificate identity mismatch")
    with pytest.raises(sig.SignatureRefused, match="did not verify: Error: no matching signatures"):
        sig.signature_status(REF, signed_by=SIGNER)


def test_with_no_signer_named_a_signature_is_recorded_not_required(monkeypatch) -> None:
    seen = _fake(monkeypatch, 0, VERIFIED)
    assert sig.signature_status(REF)["status"] == "signed"
    assert "--certificate-identity-regexp" in seen[0]
    # cosign 3 (bundle format, dev-ovh 2026-11-01): the output names the image and its git version, no signer.
    bundle = json.dumps([{"critical": {"type": "https://sigstore.dev/cosign/sign/v1"}, "optional": {"GIT_VERSION": "v3"}}])
    _fake(monkeypatch, 0, bundle)
    assert sig.signature_status(REF) == {"status": "signed", "signers": []}
    _fake(monkeypatch, 1, stderr="Error: no signatures found")
    assert sig.signature_status(REF) == {"status": "unsigned"}
    _fake(monkeypatch, 1, stderr="Error: fetching TUF root: dial tcp: timeout")
    assert sig.signature_status(REF) == {"status": "unchecked", "reason": "Error: fetching TUF root: dial tcp: timeout"}


def test_without_cosign_nothing_is_checked_and_a_named_signer_refuses(monkeypatch) -> None:
    monkeypatch.setattr(sig.shutil, "which", lambda name: None)
    assert sig.signature_status(REF)["status"] == "unchecked"
    with pytest.raises(sig.SignatureRefused, match="cannot check signatures"):
        sig.signature_status(REF, signed_by=SIGNER)


def test_publish_records_it_before_the_copy_and_keeps_a_stored_versions(monkeypatch) -> None:
    from motet.core.bundles.deploy import BundleDeployError, _tenant_server_signature

    monkeypatch.setenv("MOTET_DEPLOYER_BUILD_REGISTRY", "localhost:5050")
    _fake(monkeypatch, 0, VERIFIED)
    server = {"source": {"kind": "image", "ref": REF, "signed_by": SIGNER}, "exec_image": REF}
    assert _tenant_server_signature("crm", "1", server, {"type": "mcp"})["server_signature"]["status"] == "verified"
    stored = {"type": "mcp", "server_signature": {"status": "signed"}}
    pinned = {**server, "exec_image": "localhost:5050/motet-mcp-crm@sha256:" + "cd" * 32}
    assert _tenant_server_signature("crm", "2", pinned, stored) == stored
    _fake(monkeypatch, 1, stderr="Error: no matching signatures")
    with pytest.raises(BundleDeployError, match="did not verify"):
        _tenant_server_signature("crm", "1", server, {"type": "mcp"})
