#!/usr/bin/env python3
"""
Motet - Vault Initialization Script

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-16

Description:
    Seeds the platform credentials the stack's environment provides into
    the vault, where their readers look. The one-shot ``vault-init``
    service runs it at install, and every ``deploy-app`` runs it again
    after the schema migrator, so the vault follows the stack ``.env``.
    It waits for the vault's record (Postgres) to answer before storing
    anything. Seeded tenants (``MOTET_SEED_TENANT_DOMAINS``) are created by
    the platform worker's boot, which can start their Valkeys.

Dependencies:
    - motet.core.security.vault_service: Vault storage and encryption
    - motet.core.security.vault_record: the record the connectivity check reads
    - motet.core.security.system_principals: the platform tenant and project
      every row is stored in (the OAuth manager's system context)
    - python-dotenv: Environment loading

Usage:
    python docker/vault/vault_init.py [--env-file .env] [--dry-run] [--verify-only]

Notes:
    - Seeds one kind of platform credential, global (empty principal) in
      the ``platform`` tenant and project ``default``: each catalog
      server's platform OAuth client (``oauth:client_credentials:{server}``,
      Google from GOOGLE_OAUTH_CLIENT_ID and GOOGLE_OAUTH_CLIENT_SECRET,
      the GitHub App from GITHUB_APP_CLIENT_ID and GITHUB_APP_CLIENT_SECRET,
      each when both are set), where the OAuth start and callback read it
      for every tenant's sign-in. A client's row also keeps the fields
      ``OAUTH_CLIENT_EXTRA_ENV_VARS`` names when set (the GitHub App's
      ``slug`` from GITHUB_APP_SLUG, for the Lockbox's install link).
    - It seeds no GitHub token: the GitHub MCP server acts as each person
      with the entry in that person's lockbox (a token or a sign-in), and
      reads no shared one.
    - Idempotent: a row already stored with the same values is left alone,
      so a rerun writes nothing; a different one is replaced (an OAuth
      client keeps its other stored fields); a row that cannot be read is
      never written over.
    - Platform provider keys are not seeded: model inference takes the
      platform's key from each platform process's ``MOTET_<PROVIDER>_API_KEY``
      and serves it to seats over ``/api/v1/vault/resolve``. OAuth servers'
      user tokens come from each user's browser OAuth flow.
    - Only the action and the credential id are printed, never a value.
    - Exits 1 when the record does not answer within
      ``MOTET_VAULT_INIT_WAIT_SECONDS`` (default 60) or any credential
      fails, so a deploy stops before it recreates services.
    - The vault service writes each credential to the vault's record
      (Postgres, ``MOTET_VAULT_DATABASE_URL``) first; the migrator has
      created the table before this runs.
"""

import os
import sys
import argparse
import time
from datetime import datetime
from typing import Dict, Any, Optional, Tuple
from pathlib import Path

# Add the project root to the Python path
# From docker/vault/vault_init.py, go up 3 levels to reach project root
project_root = Path(__file__).parent.parent.parent
sys.path.insert(0, str(project_root))

from motet.core.security.system_principals import SYSTEM_PROJECT_ID, SYSTEM_TENANT_ID
from motet.core.security.vault_service import (
    CredentialAccessRequest,
    DistributedVaultService,
    CredentialType,
    CredentialScope,
)

# Catalog OAuth servers whose platform client the environment provides:
# server id -> (client id variable, client secret variable).
OAUTH_CLIENT_ENV_VARS: Dict[str, Tuple[str, str]] = {
    "google_workspace": ("GOOGLE_OAUTH_CLIENT_ID", "GOOGLE_OAUTH_CLIENT_SECRET"),
    # The platform's GitHub App: its client id and secret (Settings, Developer settings, GitHub Apps).
    "github": ("GITHUB_APP_CLIENT_ID", "GITHUB_APP_CLIENT_SECRET"),
}

# Fields a client's row carries beside its id and secret: server id -> {field: variable}. Stored with the
# client when set; not secret.
OAUTH_CLIENT_EXTRA_ENV_VARS: Dict[str, Dict[str, str]] = {
    # The GitHub App's slug, the last part of https://github.com/apps/<slug>: the Lockbox's install link.
    "github": {"slug": "GITHUB_APP_SLUG"},
}


def oauth_client_extras(server_id: str) -> Dict[str, str]:
    """The extra fields the environment sets for one platform client (``OAUTH_CLIENT_EXTRA_ENV_VARS``)."""
    found: Dict[str, str] = {}
    for name, variable in OAUTH_CLIENT_EXTRA_ENV_VARS.get(server_id, {}).items():
        value = (os.getenv(variable) or "").strip()
        if value:
            found[name] = value
    return found


def oauth_client_credentials_key(server_id: str) -> str:
    """The vault id of a catalog server's platform OAuth client (the key the OAuth manager reads)."""
    return f"oauth:client_credentials:{server_id}"


# Any id answers the connectivity check: an absent row is False, an unreachable record raises.
_CONNECTIVITY_PROBE_ID = "vault_init:probe"


def stored_as_seeded(found: Tuple[Dict[str, Any], Optional[Dict[str, Any]]], credential_data: Dict[str, Any]) -> bool:
    """True when a platform row (metadata, data) holds ``credential_data``, global, unowned, in the platform tenant."""
    metadata, data = found
    return (
        (data or {}) == credential_data
        and str(metadata.get("scope") or "") == CredentialScope.GLOBAL.value
        and str(metadata.get("principal_id") or "") == ""
        and str(metadata.get("tenant_id") or "") == SYSTEM_TENANT_ID
    )


class VaultInitializer:
    """Seeds the platform credentials the environment provides into the vault."""
    
    def __init__(self, dry_run: bool = False, vault: Optional[DistributedVaultService] = None):
        self.dry_run = dry_run
        self.vault = vault if vault is not None else DistributedVaultService()
        self.initialized_credentials = []
    
    def initialize_vault(self) -> bool:
        """Seed every platform credential the environment provides; True when none failed."""
        print("🔐 Initializing Distributed Vault Service...")

        try:
            self._check_vault_connectivity()
        except Exception as e:
            print(f"❌ Vault initialization failed: {e}")
            return False

        outcomes = self._initialize_oauth_clients()
        failed = sorted(name for name, outcome in outcomes.items() if outcome == "failed")
        if failed:
            print(f"❌ Vault initialization failed for: {', '.join(failed)}")
            return False
        print("✅ Vault initialization completed successfully!")
        print(f"   Stored or updated {len(self.initialized_credentials)} credentials")
        return True

    def _check_vault_connectivity(self):
        """Wait until the vault's record (Postgres, ``vault.credentials``) answers a read.

        Retries for ``MOTET_VAULT_INIT_WAIT_SECONDS`` (default 60): the
        database may still be starting when the migrator has just finished.
        """
        print("   Checking vault record connectivity...")

        if self.dry_run:
            print("   [DRY RUN] Skipping connectivity check")
            return

        from motet.core.security.vault_record import PLATFORM_HOME

        max_wait_seconds = int(os.getenv("MOTET_VAULT_INIT_WAIT_SECONDS", "60"))
        deadline = time.time() + max_wait_seconds
        interval_seconds = 2.0

        while True:
            try:
                # Any id answers: an absent row is False, an unreachable record raises.
                self.vault.record.exists(PLATFORM_HOME, _CONNECTIVITY_PROBE_ID)
                print("   ✅ Vault record connectivity confirmed")
                return
            except Exception as e:
                if time.time() >= deadline:
                    raise RuntimeError(f"Vault record connectivity failed: {e}")
                print(f"   ⏳ Vault record not ready yet, retrying in {interval_seconds:.1f}s...")
                time.sleep(interval_seconds)
                interval_seconds = min(interval_seconds * 1.5, 10.0)

    def _initialize_oauth_clients(self) -> Dict[str, str]:
        """Store each catalog server's platform OAuth client whose id and secret are both set.

        Returns what happened per server: ``stored``, ``updated``,
        ``unchanged``, ``skipped`` (not configured, or only half of it) or
        ``failed``.
        """
        print("   Initializing OAuth clients...")
        outcomes: Dict[str, str] = {}
        for server_id, (id_var, secret_var) in OAUTH_CLIENT_ENV_VARS.items():
            client_id = (os.getenv(id_var) or "").strip()
            client_secret = (os.getenv(secret_var) or "").strip()
            if not client_id and not client_secret:
                print(f"   ⏭️ OAuth client {server_id}: {id_var} and {secret_var} not set, skipped")
                outcomes[server_id] = "skipped"
                continue
            if not client_id or not client_secret:
                missing = id_var if not client_id else secret_var
                print(f"   ⚠️ OAuth client {server_id}: {missing} is not set, skipped (both are needed)")
                outcomes[server_id] = "skipped"
                continue
            outcomes[server_id] = self._seed_oauth_client(server_id, client_id, client_secret,
                                                          oauth_client_extras(server_id))
        return outcomes

    def _seed_oauth_client(self, server_id: str, client_id: str, client_secret: str,
                           extras: Optional[Dict[str, str]] = None) -> str:
        """Store one platform OAuth client where the OAuth manager reads it, unless it is already there.

        The row is global (empty principal) in the platform tenant and
        project: the OAuth manager's system context. Fields a stored client
        has beyond the id and secret are kept.
        """
        credential_id = oauth_client_credentials_key(server_id)
        if self.dry_run:
            print(f"   [DRY RUN] Would store OAuth client: {credential_id}")
            self.initialized_credentials.append(credential_id)
            return "stored"

        try:
            response = self.vault.retrieve_credential(CredentialAccessRequest(
                principal_id="",
                tenant_id=SYSTEM_TENANT_ID,
                project_id=SYSTEM_PROJECT_ID,
                credential_key=credential_id,
            ))
        except Exception as e:
            # A row that does not open (RecordUnreadable), or a vault that could not say
            # whether a row is there (VaultUnavailable): nothing is written over it.
            print(f"   ❌ OAuth client {credential_id}: the stored row could not be read "
                  f"({type(e).__name__}); left as it is")
            return "failed"

        error = response.error_message or ""
        # Not found, or a row the OAuth manager cannot use (not global, expired): store ours.
        existing = dict(response.credential_data or {}) if response.success else {}
        replacing = response.success or not error.startswith("Credential not found")
        wanted = {"client_id": client_id, "client_secret": client_secret, **(extras or {})}
        if existing and all(existing.get(name) == value for name, value in wanted.items()):
            print(f"   ✅ OAuth client {credential_id}: already stored with these values, unchanged")
            return "unchanged"

        action = "updated" if replacing else "stored"
        stored = self._store_credential(
            credential_id=credential_id,
            credential_data={**existing, **wanted},
            credential_type=CredentialType.OAUTH_TOKEN,
            scope=CredentialScope.GLOBAL,
            principal_id="",
            tenant_id=SYSTEM_TENANT_ID,
            project_id=SYSTEM_PROJECT_ID,
            tags=["oauth", "client", server_id],
            description=f"Platform OAuth client for {server_id}",
        )
        if not stored:
            return "failed"
        print(f"   ✅ OAuth client {credential_id}: {action} (platform tenant, global)")
        return action

    def _store_credential(
        self,
        credential_id: str,
        credential_data: Dict[str, Any],
        credential_type: CredentialType,
        scope: CredentialScope,
        principal_id: str,
        tenant_id: str,
        project_id: str,
        expires_at: Optional[datetime] = None,
        tags: Optional[list] = None,
        description: str = ""
    ) -> bool:
        """Store a credential in the vault; True when it was stored."""
        
        if self.dry_run:
            print(f"   [DRY RUN] Would store credential: {credential_id}")
            self.initialized_credentials.append(credential_id)
            return True
        
        try:
            success = self.vault.store_credential(
                credential_id=credential_id,
                credential_data=credential_data,
                credential_type=credential_type,
                scope=scope,
                principal_id=principal_id,
                tenant_id=tenant_id,
                project_id=project_id,
                expires_at=expires_at,
                tags=tags or [],
                description=description
            )
            
            if success:
                print(f"   ✅ Stored credential: {credential_id}")
                self.initialized_credentials.append(credential_id)
                return True
            print(f"   ⚠️ Failed to store credential: {credential_id}")
            return False
                
        except Exception as e:
            print(f"   ❌ Error storing credential {credential_id}: {e}")
            return False
    
    def verify_initialization(self) -> bool:
        """True when every credential the environment provides reads back with its values."""
        print("   Verifying vault initialization...")

        if self.dry_run:
            print("   [DRY RUN] Skipping verification")
            return True

        expected: Dict[str, Dict[str, Any]] = {}
        for server_id, (id_var, secret_var) in OAUTH_CLIENT_ENV_VARS.items():
            client_id = (os.getenv(id_var) or "").strip()
            client_secret = (os.getenv(secret_var) or "").strip()
            if client_id and client_secret:
                expected[oauth_client_credentials_key(server_id)] = {
                    "client_id": client_id, "client_secret": client_secret, **oauth_client_extras(server_id)}

        differing = []
        for credential_id, values in expected.items():
            try:
                stored = self._read_seeded(credential_id)
            except Exception as e:
                print(f"   ❌ {credential_id}: could not be read ({type(e).__name__})")
                differing.append(credential_id)
                continue
            if stored is None or any(stored.get(k) != v for k, v in values.items()):
                print(f"   ❌ {credential_id}: not stored with the environment's values")
                differing.append(credential_id)
        if differing:
            return False
        print(f"   ✅ Vault initialization verified ({len(expected)} credentials)")
        return True

    def _read_seeded(self, credential_id: str) -> Optional[Dict[str, Any]]:
        """The stored values of one seeded credential, read where its reader reads it; None when absent."""
        if credential_id.startswith("oauth:client_credentials:"):
            response = self.vault.retrieve_credential(CredentialAccessRequest(
                principal_id="",
                tenant_id=SYSTEM_TENANT_ID,
                project_id=SYSTEM_PROJECT_ID,
                credential_key=credential_id,
            ))
            return dict(response.credential_data or {}) if response.success else None
        found = self.vault.read_platform_row(credential_id)
        return dict(found[1] or {}) if found is not None else None


def main():
    """Main entry point for vault initialization."""
    parser = argparse.ArgumentParser(description="Initialize the distributed vault service")
    parser.add_argument("--env-file", help="Path to environment file to load")
    parser.add_argument("--dry-run", action="store_true", help="Perform a dry run without making changes")
    parser.add_argument("--verify-only", action="store_true", help="Only verify existing initialization")
    
    args = parser.parse_args()
    
    # Load environment file if specified
    if args.env_file:
        from dotenv import load_dotenv
        load_dotenv(args.env_file)
        print(f"Loaded environment from: {args.env_file}")
    
    if not (os.environ.get("MOTET_VAULT_MASTER_KEY") or "").strip():
        # No built-in key: everything seeded under one would be sealed with a key anyone can read here.
        print("❌ MOTET_VAULT_MASTER_KEY is not set: nothing can be stored in the vault")
        sys.exit(1)
    os.environ.setdefault("MOTET_REDIS_URL", "redis://redis:6379/0")
    
    # Create initializer
    initializer = VaultInitializer(dry_run=args.dry_run)
    
    if args.verify_only:
        # Only verify existing initialization
        success = initializer.verify_initialization()
        sys.exit(0 if success else 1)
    else:
        # Initialize the vault
        success = initializer.initialize_vault()
        
        if success:
            # Verify initialization
            verification_success = initializer.verify_initialization()
            sys.exit(0 if verification_success else 1)
        else:
            sys.exit(1)


if __name__ == "__main__":
    main()
