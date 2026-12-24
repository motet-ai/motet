"""
Motet - Bundle Git Fetch

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-16

Description:
    How the deploy pipeline reads a bundle's source from git: resolve a ref to
    its commit and the bundle path's tree SHA (``_resolve_ref_and_tree_sha``,
    the version a deploy compares against the installed one), fetch the
    bundle's files at that ref (``_fetch_bundle_files``, a shallow clone), read a private repo's token from the
    caller's vault (``_repo_credentials``), and the source fingerprint
    (``_compute_source_fingerprint``) that ties a bundle name to its repo and
    path.

    A deploy a tenant's admin or service account asks for is held to that
    tenant (``tenant_repo_rules``): its repository URL must be a public
    ``https`` address (``endpoint_url_refusal``, the rule every
    tenant-chosen URL passes), git reaches only that protocol and the
    addresses checked before the clone, follows no redirect and goes through
    no proxy, and the repo token comes from the tenant's own vault. A
    platform admin's deploy keeps any URL git accepts, ``file://`` included,
    and reads the platform's vault.

    ``core.validate_bundle`` and ``core.deploy_bundle`` in
    ``motet.core.bundles.deploy`` call these on the deployer worker.

Dependencies:
    - motet.core.workers.concurrency_primitives: worker_run_subprocess, so git
      runs without blocking the worker's pool
    - motet.core.bundles.deploy_models: BundleDeployError for refused URLs and credentials
    - motet.core.security.endpoint_urls / motet_sdk.process.egress_proxy: the URL shape and the public-address rule
    - motet.core.security.vault_service: a tenant's own vault row, for a tenant's repo token
    - git (2.37+, for ``http.curloptResolve``) on the deployer worker's PATH

Usage:
    from motet.core.bundles.bundle_git import (
        _fetch_bundle_files, _repo_credentials, _resolve_ref_and_tree_sha, tenant_repo_rules,
    )

    rules = tenant_repo_rules(repo_url, "acme") if caller_tenant else None
    token = _repo_credentials(motet, "vault://github_deploy", tenant=caller_tenant) if creds_path else None
    bundle_ref, bundle_version = _resolve_ref_and_tree_sha(repo_url, "main", "bundles/sales", token, rules=rules)
    files = _fetch_bundle_files(repo_url, "main", "bundles/sales", token, rules=rules)

Notes:
    - A repo token reaches git as an ``Authorization: Basic`` header scoped to
      the repo URL's https origin, through ``GIT_CONFIG_COUNT`` /
      ``GIT_CONFIG_KEY_n`` / ``GIT_CONFIG_VALUE_n``, never in argv or the URL.
      A token with an ``ssh://``, ``git@`` or ``http://`` URL is refused.
    - A tenant's repo token is read from that tenant's own vault row only
      (``read_tenant_row``), never a platform-shared one, and only when the
      row is the tenant's (``tenant``, ``project`` or ``global`` scope) or the
      asking person's own (``principal`` scope).
    - A tenant's fetch pins the addresses it checked with
      ``http.curloptResolve``, so a name that resolves elsewhere by the time
      git connects is never dialled; ``GIT_ALLOW_PROTOCOL`` limits git to
      ``https`` (and ``http`` under ``MOTET_DEPLOY_GIT_ALLOW_PRIVATE``, a
      local stack's setting that also allows private addresses).
    - The repository URL follows ``--`` on git's command line, so a URL that
      starts with ``-`` is never read as an option.
    - The bundle path's files are capped at ``REPO_FETCH_MAX_BYTES`` (the
      upload's 100 MB); git itself is capped by its timeouts. A symbolic
      link in the repository is left out, so a link to a path on the
      deployer is never read into the bundle, and a bundle path that
      resolves outside the clone is refused.
    - Git stderr in errors and logs has the token and its Basic credential
      redacted (``_git_stderr``).
    - Every git call runs with its temporary clone directory as the working
      directory, so the worker's own checkout (if any) never affects git.
    - A ``file://`` URL (a platform admin's only) is cloned like any remote,
      so a deploy reads the committed ref; git trusts that repo path
      (``safe.directory``) so a bind-mounted repo owned by the host user clones.
"""

from __future__ import annotations

import hashlib
import base64
import socket
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

import structlog

from motet.core.utils.tool_environment import tool_environment
from motet.core.workers.concurrency_primitives import worker_run_subprocess
from motet.core.bundles.deploy_models import BundleDeployError

logger = structlog.get_logger(__name__)

# The most a fetched bundle path may hold, the upload's cap.
REPO_FETCH_MAX_BYTES = 100 * 1024 * 1024

# Proxy settings a tenant's fetch drops, so git connects to the pinned addresses itself.
_PROXY_ENV = ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "no_proxy", "NO_PROXY")


# ---------------------------------------------------------------------------
# A tenant's repository
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class TenantRepoRules:
    """How git reaches a repository a tenant's admin named: the tenant, the checked addresses, the protocols."""

    tenant: str
    pins: Tuple[str, ...] = ()
    allow_http: bool = False


def _allow_private() -> bool:
    from motet.core.config import get_config

    return bool(get_config().deploy_git_allow_private)


def _pin_entry(host: str, port: int, addresses: List[str]) -> str:
    """One ``http.curloptResolve`` entry: ``host:port:addr[,addr]``, an IPv6 address in brackets."""
    return f"{host}:{port}:" + ",".join(f"[{a}]" if ":" in a else a for a in addresses)


def tenant_repo_rules(
    repo_url: str,
    tenant: str,
    *,
    allow_private: Optional[bool] = None,
    resolver: Optional[Callable[..., Any]] = None,
) -> TenantRepoRules:
    """The rules a tenant's fetch of ``repo_url`` runs under; raises ``BundleDeployError`` with the reason.

    The URL passes ``endpoint_url_refusal`` (``https``, no credentials,
    query or fragment, a host), and every address its host resolves to is
    public; those addresses are pinned for git. ``allow_private`` (default
    ``MOTET_DEPLOY_GIT_ALLOW_PRIVATE``, a local stack's) also accepts
    ``http`` and private addresses, and pins nothing.
    """
    from motet.core.security.endpoint_urls import endpoint_url_refusal
    from motet_sdk.process.egress_proxy import destination_refusal

    private = _allow_private() if allow_private is None else bool(allow_private)
    details = {"repo_url": repo_url, "tenant": tenant}
    refusal = endpoint_url_refusal(repo_url, allow_private=private, resolve=False)
    if refusal:
        raise BundleDeployError(f"A tenant's repository URL is refused: {refusal}", details=details)
    if private:
        return TenantRepoRules(tenant=tenant, allow_http=True)
    parts = urlsplit(repo_url.strip())
    host, port = parts.hostname or "", parts.port or 443
    refusal, addresses = destination_refusal(host, port, resolve=resolver or socket.getaddrinfo)
    if refusal:
        raise BundleDeployError(f"A tenant's repository URL is refused: {refusal}", details=details)
    return TenantRepoRules(tenant=tenant, pins=(_pin_entry(host, port, addresses),))


# ---------------------------------------------------------------------------
# Git fetch helpers
# ---------------------------------------------------------------------------

def _resolve_ref_and_tree_sha(
    repo_url: str,
    ref: str,
    path: str,
    credentials: Optional[str] = None,
    *,
    rules: Optional[TenantRepoRules] = None,
) -> Tuple[str, str]:
    """
    Resolve a git ref to (bundle_ref, bundle_version) without checking out files.

    bundle_ref     = resolved commit SHA
    bundle_version = git tree SHA of the bundle path at that commit

    A shallow ``--no-checkout`` clone, then ``git rev-parse``. Returns ("", "")
    when git cannot resolve the ref or the path; the caller then versions the
    fetched files by content instead.
    """
    env = _git_env(credentials, repo_url, rules)
    bundle_path = (path or "").strip("/")
    tree_spec = "HEAD^{tree}" if bundle_path in ("", ".") else f"HEAD:{bundle_path}"
    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            worker_run_subprocess(
                ["git", "clone", "--depth=1", "--branch", ref, "--no-checkout", "--", repo_url, tmpdir],
                capture_output=True, check=True, cwd=tmpdir, env=env, timeout=60,
            )
            resolved = worker_run_subprocess(
                ["git", "rev-parse", "HEAD", tree_spec],
                capture_output=True, text=True, check=True, cwd=tmpdir, env=env, timeout=10,
            )
            bundle_ref, bundle_version = resolved.stdout.split()
            return bundle_ref, bundle_version
    except subprocess.TimeoutExpired:
        logger.warning("git_resolve_timeout", repo_url=repo_url, ref=ref)
        return "", ""
    except subprocess.CalledProcessError as e:
        logger.warning("git_resolve_failed", repo_url=repo_url, ref=ref, path=path, stderr=_git_stderr(e.stderr, credentials)[:500])
        return "", ""
    except Exception as e:
        logger.warning("git_resolve_error", repo_url=repo_url, ref=ref, error=str(e))
        return "", ""


def _fetch_bundle_files(
    repo_url: str,
    ref: str,
    path: str,
    credentials: Optional[str] = None,
    *,
    rules: Optional[TenantRepoRules] = None,
) -> Dict[str, bytes]:
    """
    Fetch the bundle's files at ``ref`` with a shallow clone.

    Returns {relative_path: bytes} for every file under ``path`` (``.git``
    excluded). Raises ``RuntimeError`` when git fails, the path is missing or
    leaves the clone, or its files pass ``REPO_FETCH_MAX_BYTES``. A
    ``file://`` URL is cloned like any other remote, so a deploy reads the
    committed ref, never uncommitted working-tree files.
    """
    env = _git_env(credentials, repo_url, rules)
    with tempfile.TemporaryDirectory() as tmpdir:
        try:
            worker_run_subprocess(
                ["git", "clone", "--depth=1", "--branch", ref, "--", repo_url, tmpdir],
                capture_output=True, check=True, cwd=tmpdir, env=env, timeout=120,
            )
        except FileNotFoundError as e:
            raise RuntimeError(f"git is not installed: {e}") from e
        except subprocess.CalledProcessError as e:
            raise RuntimeError(f"git clone failed: {_git_stderr(e.stderr, credentials)[:500]}") from e
        except subprocess.TimeoutExpired as e:
            raise RuntimeError("git clone timed out (120s)") from e

        clone_root = Path(tmpdir).resolve()
        bundle_root = (clone_root / path).resolve()
        if bundle_root != clone_root and clone_root not in bundle_root.parents:
            raise RuntimeError(f"Bundle path '{path}' leaves the repository")
        if not bundle_root.is_dir():
            raise RuntimeError(f"Bundle path '{path}' does not exist in repo")

        files: Dict[str, bytes] = {}
        total = 0
        for file_path in bundle_root.rglob("*"):
            if file_path.is_symlink() or not file_path.is_file():
                continue
            if ".git" in file_path.relative_to(bundle_root).parts:
                continue
            total += file_path.stat().st_size
            if total > REPO_FETCH_MAX_BYTES:
                raise RuntimeError(f"Bundle path '{path}' holds more than {REPO_FETCH_MAX_BYTES // (1024 * 1024)} MB")
            files[str(file_path.relative_to(bundle_root))] = file_path.read_bytes()
        return files


_REPO_CREDENTIAL_TOKEN_FIELDS = ("token", "access_token", "api_key", "key")

# Scopes of a tenant's vault row its admin may use as a repo token; a ``principal`` row only when it is the asker's own.
_TENANT_SHARED_SCOPES = frozenset({"tenant", "project", "global"})


def _repo_credentials(motet: Any, repo_creds_path: str, *, tenant: str = "") -> str:
    """
    The token stored at ``repo_creds_path`` (``vault://`` optional), read from the caller's own vault.

    ``tenant`` empty: a platform admin's deploy, read through ``motet.vault``
    as the platform (deploy commands run under the platform tenant).
    ``tenant`` named: a tenant's admin or service account asked, so only
    that tenant's own row is read (``read_tenant_row``: never a
    platform-shared row), and only a row the tenant shares or the asker
    (``motet.principal_id``) owns. Raises when the credential is absent,
    not the asker's to use, or holds no token.
    """
    credential_key = repo_creds_path.removeprefix("vault://")
    details = {"repo_creds_path": repo_creds_path, **({"tenant": tenant} if tenant else {})}
    if tenant:
        from motet.core.security.vault_service import DistributedVaultService

        found = DistributedVaultService().read_tenant_row(tenant, credential_key)
        if found is None:
            raise BundleDeployError(f"Repo credential {credential_key!r} is not in {tenant!r}'s vault", details=details)
        metadata, credential = found
        scope = str((metadata or {}).get("scope") or "principal").lower()
        owner = str((metadata or {}).get("principal_id") or "")
        asker = str(getattr(motet, "principal_id", "") or "")
        if scope not in _TENANT_SHARED_SCOPES and not (owner and owner == asker):
            raise BundleDeployError(
                f"Repo credential {credential_key!r} belongs to another person in {tenant!r}; "
                "store the token with tenant scope or as your own",
                details=details,
            )
        credential = credential or {}
    else:
        credential = motet.vault.get_credential(credential_key)
        if not credential:
            raise BundleDeployError(
                f"Repo credential {credential_key!r} is not in the vault",
                details=details,
            )
    for field in _REPO_CREDENTIAL_TOKEN_FIELDS:
        if credential.get(field):
            return str(credential[field])
    raise BundleDeployError(
        f"Repo credential {credential_key!r} has no token field ({', '.join(_REPO_CREDENTIAL_TOKEN_FIELDS)})",
        details=details,
    )


def _git_basic_auth(token: str) -> str:
    """The Basic credential git sends for a repo token (GitHub, GitLab and Gitea accept any user)."""
    return base64.b64encode(f"x-access-token:{token}".encode("utf-8")).decode("ascii")


def _git_auth_origin(repo_url: str) -> str:
    """
    The ``https://host[:port]/`` a repo token is sent to.

    Only https carries a token: an ``ssh://`` or ``git@host:`` URL authenticates
    with a key, not a token, and ``http://`` would send the token in clear.
    """
    parts = urlsplit(repo_url)
    if parts.scheme != "https" or not parts.hostname:
        raise BundleDeployError(
            "A repo credential is a token sent over https; repo_url must be an https:// URL",
            details={"repo_url": repo_url},
        )
    host = parts.netloc.rpartition("@")[2].lower()
    return f"https://{host}/"


def _git_env(credentials: Optional[str], repo_url: str, rules: Optional[TenantRepoRules] = None) -> Dict[str, str]:
    """
    Environment for git subprocess calls: never prompt, carry the repo token if one is given, and hold a tenant's fetch.

    The token goes in as ``http.<origin>.extraHeader`` through git's
    ``GIT_CONFIG_*`` environment, appended after any entries the worker's
    environment already has, so it is in neither argv nor the URL and is sent
    only to the repo's own host. With ``rules`` (a tenant's fetch), git is
    limited to ``https`` (``GIT_ALLOW_PROTOCOL``), dials only the pinned
    addresses (``http.curloptResolve``), follows no redirect and uses no proxy.
    """
    env = tool_environment()
    env["GIT_TERMINAL_PROMPT"] = "0"
    if credentials:
        _add_git_config(env, f"http.{_git_auth_origin(repo_url)}.extraHeader", f"Authorization: Basic {_git_basic_auth(credentials)}")
    if rules is not None:
        env["GIT_ALLOW_PROTOCOL"] = "https:http" if rules.allow_http else "https"
        for name in _PROXY_ENV:
            env.pop(name, None)
        _add_git_config(env, "http.proxy", "")
        _add_git_config(env, "http.followRedirects", "false")
        for pin in rules.pins:
            _add_git_config(env, "http.curloptResolve", pin)
    elif repo_url.startswith("file://"):
        # A local repo is often a bind mount owned by the host user; trust that one path.
        _add_git_config(env, "safe.directory", "/" + urlsplit(repo_url).path.lstrip("/"))
    return env


def _add_git_config(env: Dict[str, str], key: str, value: str) -> None:
    """Append one ``GIT_CONFIG_KEY_n`` / ``GIT_CONFIG_VALUE_n`` pair after any already set."""
    index = int(env.get("GIT_CONFIG_COUNT") or 0)
    env[f"GIT_CONFIG_KEY_{index}"] = key
    env[f"GIT_CONFIG_VALUE_{index}"] = value
    env["GIT_CONFIG_COUNT"] = str(index + 1)


def _git_stderr(stderr: Any, credentials: Optional[str]) -> str:
    """Git's stderr as text with the token and its Basic credential replaced; truncate after this."""
    if isinstance(stderr, bytes):
        text = stderr.decode("utf-8", errors="replace")
    else:
        text = str(stderr or "")
    if credentials:
        for secret in (credentials, _git_basic_auth(credentials)):
            text = text.replace(secret, "[redacted]")
    return text


# ---------------------------------------------------------------------------
# Source fingerprint
# ---------------------------------------------------------------------------

def _compute_source_fingerprint(repo_url: str, path: str) -> str:
    """sha256(repo_url + '#' + path) — used for namespace ownership validation."""
    raw = f"{repo_url}#{path}".encode()
    return hashlib.sha256(raw).hexdigest()
