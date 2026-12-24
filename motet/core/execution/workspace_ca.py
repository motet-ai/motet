"""
Motet - A workspace's certificate authority, and the leaf certificates its egress proxy serves

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-18

Description:
    A workspace that holds a person's credential reaches the credential's
    hosts through its egress proxy, which ends the TLS itself
    (``motet_sdk.process.egress_intercept``). For that the workspace's
    code has to trust a certificate the proxy presents for
    ``api.github.com``. This module mints what makes that true for one
    workspace and no other:

    - ``derive_authority`` is one workspace's certificate authority: an
      EC P-256 key and a self-signed CA certificate that may sign leaf
      certificates and nothing below them (path length 0). The key is
      derived (HKDF-SHA256) from the tenant's key and the workspace's id,
      so it is stored nowhere, every worker of the tenant computes the
      same one, and a process that loaded an earlier certificate of it
      still accepts today's leaves: a client matches an authority by its
      name and key, not by the certificate's bytes. It carries no name
      constraint: its key stays with the tenant's workers, and only that
      workspace trusts it.
    - ``mint_authority`` makes an authority with a new random key, for
      a test or a stand-in that has no tenant key.
    - ``mint_leaf`` signs a leaf certificate for one host (or one
      ``*.`` name), valid for a day, with its own key. A leaf's PEM is the
      certificate followed by the key, the form the proxy loads.
    - ``LeafCache`` keeps a worker's leaves per authority and host until
      shortly before they expire, so a command pays for minting once a
      day.

    The worker sends the authority's certificate (never its key) and the
    leaves with a command's credentials; the workspace's code is pointed
    at the certificate through the standard variables (``SSL_CERT_FILE``
    and the like), and the proxy holds the leaves beside the values and
    drops both at quiesce.

Dependencies:
    - cryptography: X.509 and EC keys (in the ``base`` dependency group)
    - motet.core.workers.concurrency_primitives: the cache's lock

Usage:
    from motet.core.execution.workspace_ca import LeafCache, derive_authority, mint_leaf

    authority = derive_authority(tenant_key, "acme", "conv-1")   # WorkspaceAuthority(certificate_pem, key_pem)
    leaf = mint_leaf(authority, "api.github.com")           # "-----BEGIN CERTIFICATE-----...PRIVATE KEY-----"
    leaves = LeafCache().leaves(authority, ["api.github.com", "github.com"])   # {host: pem}

Notes:
    - A leaf key lets its holder be the host to this workspace only, which
      already runs the code that would want to. The authority's key lets
      its holder be any host to this workspace, so it is never sent to a
      seat and never logged; ``repr(WorkspaceAuthority)`` hides it.
    - Validity starts five minutes back, for a guest whose clock trails.
    - A derived authority cannot be discarded with its workspace: nothing
      trusts it once the workspace is gone, and its id is never used
      again. The key it derives from is the tenant's derivation version
      (``EncryptionService.derivation_key``): a routine rotation of the
      tenant's key leaves it, an emergency rotation moves it and restarts
      the tenant's workspaces at the wake it makes; a process that kept the
      old certificate fails closed on a credentialed host until it restarts.
    - Two certificates of one derived key differ in their serial, their
      dates and their signature, and are the same authority to a client.
"""

from __future__ import annotations

import datetime
import time
from dataclasses import dataclass, field
from typing import Dict, Iterable, Optional, Tuple

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from motet.core.workers.concurrency_primitives import WorkerLock

#: How long a workspace's authority is valid. A workspace that outlives it gets another.
AUTHORITY_DAYS = 365
#: How long a leaf is valid: the proxy holds it only between a command and the next quiesce.
LEAF_DAYS = 1
#: A cached leaf is replaced this long before it expires.
LEAF_RENEW_MARGIN_S = 3600.0
_BACKDATE = datetime.timedelta(minutes=5)
_ORGANIZATION = "Motet workspace"
_DERIVE_INFO = b"motet/workspace-ca/v1\x1f"
# The order of the P-256 group: a private key is an integer from 1 to one below it.
_P256_ORDER = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551


@dataclass(frozen=True)
class WorkspaceAuthority:
    """One workspace's certificate authority. The key never shows in a repr and never leaves the worker."""

    certificate_pem: str
    key_pem: str = field(repr=False)
    #: When the certificate stops being valid (epoch seconds).
    not_after: float = 0.0

    @property
    def fingerprint(self) -> str:
        """The SHA-256 of the authority's public key, hex: what tells two authorities apart without a key.

        Two certificates of one derived key are one authority, and share it.
        """
        public = x509.load_pem_x509_certificate(self.certificate_pem.encode("ascii")).public_key()
        return hashes_hex(public.public_bytes(serialization.Encoding.DER,
                                              serialization.PublicFormat.SubjectPublicKeyInfo))

    def expires_within(self, seconds: float, *, now: Optional[float] = None) -> bool:
        return self.not_after - (time.time() if now is None else now) <= seconds


def hashes_hex(data: bytes) -> str:
    digest = hashes.Hash(hashes.SHA256())
    digest.update(data)
    return digest.finalize().hex()


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def _key_pem(key: ec.EllipticCurvePrivateKey) -> str:
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption()).decode("ascii")


def _cert_pem(certificate: x509.Certificate) -> str:
    return certificate.public_bytes(serialization.Encoding.PEM).decode("ascii")


def _authority_key(tenant_key: bytes, tenant_id: str, workspace: str) -> ec.EllipticCurvePrivateKey:
    """The EC key HKDF derives for one workspace of one tenant; the same bytes in give the same key out."""
    if not isinstance(tenant_key, (bytes, bytearray)) or len(tenant_key) < 16:
        raise ValueError("a workspace's authority is derived from the tenant's key, which was not given")
    if not (tenant_id or "").strip() or not (workspace or "").strip():
        raise ValueError("a workspace's authority is derived for one tenant's one workspace")
    info = _DERIVE_INFO + tenant_id.strip().encode("utf-8") + b"\x1f" + workspace.strip().encode("utf-8")
    # 48 bytes reduced into the curve's range: the bias of a plain 32-byte reduction is avoided.
    seed = HKDF(algorithm=hashes.SHA256(), length=48, salt=None, info=info).derive(bytes(tenant_key))
    return ec.derive_private_key(int.from_bytes(seed, "big") % (_P256_ORDER - 1) + 1, ec.SECP256R1())


def derive_authority(tenant_key: bytes, tenant_id: str, workspace: str, *,
                     days: int = AUTHORITY_DAYS) -> WorkspaceAuthority:
    """One workspace's certificate authority, its key derived from the tenant's key and the workspace's id.

    Nothing is stored: any worker of the tenant derives the same key, and
    the certificate made here is the same authority, to a client, as one
    made earlier or on another worker. ``ValueError`` without a tenant
    key, a tenant or a workspace.
    """
    return _authority(_authority_key(tenant_key, tenant_id, workspace), workspace, days)


def mint_authority(workspace: str, *, days: int = AUTHORITY_DAYS) -> WorkspaceAuthority:
    """A certificate authority with a new random key, named after ``workspace``: for a stand-in with no tenant key."""
    return _authority(ec.generate_private_key(ec.SECP256R1()), workspace, days)


def _authority(key: ec.EllipticCurvePrivateKey, workspace: str, days: int) -> WorkspaceAuthority:
    """The self-signed CA certificate of ``key``, named after the workspace so a person can tell whose it is."""
    label = (workspace or "").strip()[:48] or "workspace"
    now = _now()
    name = x509.Name([x509.NameAttribute(NameOID.ORGANIZATION_NAME, _ORGANIZATION),
                      x509.NameAttribute(NameOID.COMMON_NAME, f"Motet workspace {label}")])
    not_after = now + datetime.timedelta(days=days)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name).issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - _BACKDATE)
        .not_valid_after(not_after)
        # It signs leaves and nothing that could sign in turn.
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(x509.KeyUsage(
            digital_signature=True, key_cert_sign=True, crl_sign=True, content_commitment=False,
            key_encipherment=False, data_encipherment=False, key_agreement=False,
            encipher_only=False, decipher_only=False), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .sign(key, hashes.SHA256())
    )
    return WorkspaceAuthority(certificate_pem=_cert_pem(certificate), key_pem=_key_pem(key),
                              not_after=not_after.timestamp())


def _leaf_host(host: str) -> str:
    """The host a leaf is for, as a DNS name: a name, or ``*.`` and a name with at least two labels."""
    name = (host or "").strip().lower().rstrip(".")
    bare = name[2:] if name.startswith("*.") else name
    labels = bare.split(".")
    if not bare or "*" in bare or any(not label for label in labels) or (name.startswith("*.") and len(labels) < 2):
        raise ValueError(f"{host!r} is not a host a leaf certificate can be made for")
    return name


def mint_leaf(authority: WorkspaceAuthority, host: str, *, days: int = LEAF_DAYS) -> str:
    """A leaf certificate for ``host`` signed by ``authority``, with its own key: the certificate's PEM, then the key's."""
    name = _leaf_host(host)
    now = _now()
    ca_key = serialization.load_pem_private_key(authority.key_pem.encode("ascii"), password=None)
    ca_cert = x509.load_pem_x509_certificate(authority.certificate_pem.encode("ascii"))
    if not isinstance(ca_key, ec.EllipticCurvePrivateKey):
        raise ValueError("the workspace's authority has a key that is not an EC key")
    key = ec.generate_private_key(ec.SECP256R1())
    certificate = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name[:64])]))
        .issuer_name(ca_cert.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - _BACKDATE)
        .not_valid_after(now + datetime.timedelta(days=days))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(name)]), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.KeyUsage(
            digital_signature=True, key_cert_sign=False, crl_sign=False, content_commitment=False,
            key_encipherment=False, data_encipherment=False, key_agreement=False,
            encipher_only=False, decipher_only=False), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    return _cert_pem(certificate) + _key_pem(key)


class LeafCache:
    """A worker's leaves, per authority and host, kept until shortly before they expire."""

    def __init__(self, *, days: int = LEAF_DAYS, renew_margin_seconds: float = LEAF_RENEW_MARGIN_S) -> None:
        self._days = days
        self._margin = renew_margin_seconds
        self._lock = WorkerLock()
        self._leaves: Dict[Tuple[str, str], Tuple[str, float]] = {}

    def leaf(self, authority: WorkspaceAuthority, host: str, *, now: Optional[float] = None) -> str:
        """The leaf for ``host`` under ``authority``: the cached one while it has more than the margin left."""
        moment = time.time() if now is None else now
        key = (authority.fingerprint, _leaf_host(host))
        with self._lock:
            held = self._leaves.get(key)
            if held is not None and held[1] - moment > self._margin:
                return held[0]
        minted = mint_leaf(authority, host, days=self._days)
        with self._lock:
            self._leaves[key] = (minted, moment + self._days * 86400.0)
        return minted

    def leaves(self, authority: WorkspaceAuthority, hosts: Iterable[str], *, now: Optional[float] = None) -> Dict[str, str]:
        """``{host: leaf PEM}`` for each of ``hosts``, as the proxy's intercept rows carry them."""
        return {host: self.leaf(authority, host, now=now) for host in hosts}



__all__ = ["AUTHORITY_DAYS", "LEAF_DAYS", "LeafCache", "WorkspaceAuthority", "derive_authority", "mint_authority",
           "mint_leaf"]
