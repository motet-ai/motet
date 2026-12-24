# Vault Initialization

This directory contains scripts for initializing the distributed vault service in the Motet.

## Files

- **`vault_init.py`** - Seeds the platform credentials the stack's environment provides into the vault, where their readers look

## Usage

### Automatic Initialization (Docker)

The vault is automatically initialized when Docker Compose starts via the `vault-init` service:

```bash
docker-compose -f docker-compose.distributed.yml up -d
```

Check initialization logs:
```bash
docker-compose -f docker-compose.distributed.yml logs vault-init
```

### Manual Initialization

```bash
# From within a Docker container
docker-compose -f docker-compose.distributed.yml exec motet-api python docker/vault/vault_init.py

# With environment file
docker-compose -f docker-compose.distributed.yml exec motet-api python docker/vault/vault_init.py --env-file .env

# Dry run (preview changes without applying)
docker-compose -f docker-compose.distributed.yml exec motet-api python docker/vault/vault_init.py --dry-run

# Verify only (check each configured credential is stored with the environment's values)
docker-compose -f docker-compose.distributed.yml exec motet-api python docker/vault/vault_init.py --verify-only
```

## What It Initializes

Every row it writes is global (empty principal) in the `platform` tenant and project `default`, and it names no other tenant.

1. **OAuth Clients** (the platform's app for a catalog OAuth server):
   - Google Workspace (`GOOGLE_OAUTH_CLIENT_ID` and `GOOGLE_OAUTH_CLIENT_SECRET`, both needed), stored as `oauth:client_credentials:google_workspace` in the `platform` tenant's home, where the OAuth start and callback read it for every organization's sign-in
   - GitHub (`GITHUB_APP_CLIENT_ID` and `GITHUB_APP_CLIENT_SECRET`, both needed, and `GITHUB_APP_SLUG`), the platform's GitHub App, stored as `oauth:client_credentials:github` with its `slug`, which the Lockbox's link to install the app is built from. Without it, people connect GitHub by pasting a token only
   - Different values replace a stored client (other stored fields are kept).

   Each user's own OAuth tokens come from the browser OAuth flow; the script never seeds an `oauth:tokens:` key.

It seeds no GitHub token. The GitHub MCP server acts as each person, with the entry that person has in their lockbox (a token they saved with `motet lockbox add github`, or a GitHub sign-in), and reads no shared one.

It does not seed model provider keys. Model inference takes the platform's key for a provider from each platform service's configuration (`MOTET_<PROVIDER>_API_KEY`) and serves it to seats over `/api/v1/vault/resolve`; an organization's own keys are set on the Providers tab.

**Reruns.** A credential already stored with the same values is left as it is, so a rerun writes nothing. A stored row the vault cannot read is never written over: the run reports it and exits 1, as it does when the vault's record does not answer within `MOTET_VAULT_INIT_WAIT_SECONDS` (default 60). The log names the key and what happened (`stored`, `updated`, `unchanged`, `skipped`, `failed`), never a value. After seeding it reads each configured credential back and exits 1 if one does not hold the environment's values.

## Environment Variables

The script needs `MOTET_VAULT_MASTER_KEY` and exits 1 without it. It reads credentials from environment variables. See `docker-compose.distributed.yml` for the full list of supported variables.

## Integration

The vault initialization is integrated into Docker Compose:

- **Service**: `vault-init` runs once during startup
- **Dependency**: it runs after the migrator; the local `data-migrations` service waits for it to complete (the API starts without waiting)
- **Restart Policy**: `no` (runs once and exits)
- **Hosted stacks**: the stack's first `docker-compose up -d` runs it after the migrator, and every app deploy rebuilds the `vault-init` image and runs it again after the migrator, before it recreates services, so the vault follows the stack `.env`. The deployer's env-key sync with `--restart` reruns it when the GitHub token or the Google OAuth client changed.

## Related Documentation

- [MCP OAuth and vault credentials](../../docs/developer_onboarding/mcp-oauth-credentials.md)
- [Distributed Vault Service](../../motet/core/security/vault_service.py)

