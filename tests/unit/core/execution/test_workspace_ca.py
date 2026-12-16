"""
Motet - Workspace Certificate Authority Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-16

Description:
    A workspace's certificate authority signs leaf certificates and
    nothing that could sign in turn; a leaf names one host, is valid for a
    day and is accepted by a TLS client that trusts only that workspace's
    authority, and by no client that trusts another's; the worker's cache
    hands the same leaf back until it nears its expiry; neither the
    authority's key nor a leaf's shows in a repr. A workspace's own
    authority is derived from the tenant's key and its id: the same key
    every time, in certificates a client takes for one authority.

Dependencies:
    - motet.core.execution.workspace_ca
    - cryptography, ssl: reading the certificates back and a real handshake

Usage:
    pytest tests/unit/core/execution/test_workspace_ca.py -q
"""

from __future__ import annotations

import socket
import ssl
import threading
from pathlib import Path
from typing import Optional

import pytest
from cryptography import x509
from cryptography.x509.oid import ExtendedKeyUsageOID

from motet.core.execution.workspace_ca import (
    AUTHORITY_DAYS, LEAF_DAYS, LeafCache, WorkspaceAuthority, derive_authority, mint_authority, mint_leaf,
)

pytestmark = pytest.mark.unit


def _certificate(pem: str) -> x509.Certificate:
    return x509.load_pem_x509_certificate(pem.encode("ascii"))


def test_an_authority_signs_leaves_and_nothing_below_them() -> None:
    authority = mint_authority("conv-1")
    certificate = _certificate(authority.certificate_pem)
    constraints = certificate.extensions.get_extension_for_class(x509.BasicConstraints).value
    assert constraints.ca is True and constraints.path_length == 0
    assert certificate.extensions.get_extension_for_class(x509.KeyUsage).value.key_cert_sign is True
    # No name constraint: the key stays with the worker, and only this workspace trusts it.
    with pytest.raises(x509.ExtensionNotFound):
        certificate.extensions.get_extension_for_class(x509.NameConstraints)
    assert "conv-1" in certificate.subject.rfc4514_string()
    lifetime = certificate.not_valid_after_utc - certificate.not_valid_before_utc
    assert AUTHORITY_DAYS <= lifetime.days <= AUTHORITY_DAYS + 1
    assert abs(authority.not_after - certificate.not_valid_after_utc.timestamp()) < 2
    assert "PRIVATE KEY" in authority.key_pem and "PRIVATE KEY" not in repr(authority)
    # Two workspaces never share one.
    assert mint_authority("conv-1").fingerprint != authority.fingerprint


def test_a_leaf_names_one_host_for_a_day() -> None:
    authority = mint_authority("conv-1")
    leaf = mint_leaf(authority, "API.GitHub.com.")
    assert leaf.index("BEGIN CERTIFICATE") < leaf.index("PRIVATE KEY")  # the form the proxy loads
    certificate = _certificate(leaf)
    names = certificate.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert names.get_values_for_type(x509.DNSName) == ["api.github.com"]
    assert certificate.extensions.get_extension_for_class(x509.BasicConstraints).value.ca is False
    usage = certificate.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
    assert list(usage) == [ExtendedKeyUsageOID.SERVER_AUTH]
    assert certificate.issuer == _certificate(authority.certificate_pem).subject
    assert (certificate.not_valid_after_utc - certificate.not_valid_before_utc).days == LEAF_DAYS
    # Each leaf has a key of its own, never the authority's.
    assert leaf.split("-----BEGIN PRIVATE KEY-----")[1] != authority.key_pem.split("-----BEGIN PRIVATE KEY-----")[1]
    wildcard = _certificate(mint_leaf(authority, "*.googleapis.com"))
    assert wildcard.extensions.get_extension_for_class(x509.SubjectAlternativeName).value.get_values_for_type(
        x509.DNSName) == ["*.googleapis.com"]


@pytest.mark.parametrize("host", ["", "*", "*.com", "a..b", "*.*.example.com", "api.*.com"])
def test_a_leaf_is_not_made_for_something_that_is_not_one_host(host: str) -> None:
    with pytest.raises(ValueError, match="not a host a leaf certificate can be made for"):
        mint_leaf(mint_authority("conv-1"), host)


def _handshake(leaf_pem: str, trust_pem: str, host: str, tmp_path: Path) -> Optional[str]:
    """A real TLS handshake with the leaf, by a client that trusts only ``trust_pem``; the error, or None."""
    leaf_file = tmp_path / "leaf.pem"
    leaf_file.write_text(leaf_pem, encoding="ascii")
    server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_context.load_cert_chain(str(leaf_file))
    client_context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    client_context.load_verify_locations(cadata=trust_pem)
    ours, theirs = socket.socketpair()
    failure: list = []

    def serve() -> None:
        try:
            with server_context.wrap_socket(theirs, server_side=True) as served:
                served.recv(1)
        except (ssl.SSLError, OSError):
            pass  # the client refused the certificate: the client's side reports it

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        with client_context.wrap_socket(ours, server_hostname=host) as client:
            client.sendall(b"x")
    except (ssl.SSLError, OSError) as exc:
        failure.append(type(exc).__name__)
    thread.join(5)
    return failure[0] if failure else None


def test_only_the_workspace_that_trusts_the_authority_accepts_its_leaf(tmp_path: Path) -> None:
    authority, other = mint_authority("conv-1"), mint_authority("conv-2")
    leaf = mint_leaf(authority, "api.github.com")
    assert _handshake(leaf, authority.certificate_pem, "api.github.com", tmp_path) is None
    # Another workspace's authority, and another host's name, are both refused by the client.
    assert _handshake(leaf, other.certificate_pem, "api.github.com", tmp_path) == "SSLCertVerificationError"
    assert _handshake(leaf, authority.certificate_pem, "github.com", tmp_path) == "SSLCertVerificationError"


def test_the_cache_hands_back_a_leaf_until_it_nears_its_expiry() -> None:
    authority, other = mint_authority("conv-1"), mint_authority("conv-2")
    cache = LeafCache()
    first = cache.leaf(authority, "api.github.com", now=1_000_000.0)
    assert cache.leaf(authority, "API.github.com", now=1_000_000.0 + 3600) == first
    assert cache.leaves(authority, ["api.github.com", "github.com"], now=1_000_100.0)["api.github.com"] == first
    # Another workspace's authority gets its own, signed by it.
    theirs = cache.leaf(other, "api.github.com", now=1_000_000.0)
    assert theirs != first and _certificate(theirs).issuer == _certificate(other.certificate_pem).subject
    # Inside the last hour of its day it is minted again.
    renewed = cache.leaf(authority, "api.github.com", now=1_000_000.0 + 86400 - 1800)
    assert renewed != first
    assert cache.leaf(other, "api.github.com", now=1_000_200.0) == theirs


TENANT_KEY = bytes(range(32))


def test_a_workspaces_authority_is_derived_from_the_tenants_key_and_stored_nowhere(tmp_path: Path) -> None:
    first = derive_authority(TENANT_KEY, "acme", "conv-1")
    again = derive_authority(TENANT_KEY, "acme", "conv-1")  # another worker, or the same one later
    # The same key, in two certificates that differ in serial, dates and signature.
    assert first.key_pem == again.key_pem and first.fingerprint == again.fingerprint
    assert first.certificate_pem != again.certificate_pem
    # A process that loaded the first certificate accepts a leaf signed after the second was made.
    assert _handshake(mint_leaf(again, "api.github.com"), first.certificate_pem, "api.github.com", tmp_path) is None
    # Another workspace, another tenant and another tenant key each give another authority.
    others = [derive_authority(TENANT_KEY, "acme", "conv-2"), derive_authority(TENANT_KEY, "globex", "conv-1"),
              derive_authority(bytes(32), "acme", "conv-1"), derive_authority(TENANT_KEY, "acme", "conv-1\x1fx")]
    assert len({first.fingerprint, *(o.fingerprint for o in others)}) == 5
    assert _handshake(mint_leaf(others[0], "api.github.com"), first.certificate_pem, "api.github.com",
                      tmp_path) == "SSLCertVerificationError"
    constraints = _certificate(first.certificate_pem).extensions.get_extension_for_class(x509.BasicConstraints).value
    assert constraints.ca is True and constraints.path_length == 0
    # The cache knows the two certificates as one authority.
    cache = LeafCache()
    assert cache.leaf(first, "api.github.com", now=1_000_000.0) == cache.leaf(again, "api.github.com", now=1_000_100.0)


@pytest.mark.parametrize("key, tenant, workspace", [
    (b"", "acme", "conv-1"), (b"short", "acme", "conv-1"), (None, "acme", "conv-1"), ("text-key-text-key-text", "acme", "c"),
    (TENANT_KEY, "", "conv-1"), (TENANT_KEY, "acme", " "),
])
def test_an_authority_is_not_derived_without_a_key_a_tenant_and_a_workspace(key, tenant, workspace) -> None:
    with pytest.raises(ValueError, match="a workspace's authority is derived"):
        derive_authority(key, tenant, workspace)


def test_an_authority_says_when_it_is_about_to_end() -> None:
    authority = mint_authority("conv-1", days=2)
    assert not authority.expires_within(86400) and authority.expires_within(3 * 86400)
    assert isinstance(authority, WorkspaceAuthority)
