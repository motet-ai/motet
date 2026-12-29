# Identity and authorization in your code

What a command knows about who it runs for, where a role check belongs, how a command reads a credential, and the four rules that keep a bundle's code from trusting the wrong thing.

## Principal-Based Architecture

### Principal Concept

Every command includes principal context:

- **Principal ID**: Who is executing the command
- **Principal Type**: User, service, application, system
- **Roles**: What permissions the principal has

### Principal Context

```python
@motet.command()
def my_command(data: MyData, motet: MotetContext) -> Dict[str, Any]:
    """Act as the verified caller."""
    # Principal context automatically available
    principal_id = motet.principal_id
    tenant_id = motet.tenant_id
    
    # Both come from the verified JWT and are safe to log and attribute against
    logger.info("command_started", principal_id=principal_id, tenant_id=tenant_id)
    
    return {"result": "success"}
```

Note what this context is *for*. `principal_id` and `tenant_id` are trustworthy identity, so they are the right thing to scope, attribute, and audit against. They are not a permission check — Motet has no `has_permission()` helper. Roles live on the `Principal` at the API boundary; see [Authorization](#authorization) for where to enforce them.

## Authorization

### Role-Based Access Control

Roles live on the **`Principal`**, which is resolved at the API boundary from the request's token. That is where role checks belong. An API route is runtime code:

```python
from motet.interfaces.api.shared.auth import get_current_principal, require_tenant_admin
from motet.core.types import Principal

@router.post("/admin/rebuild")
async def rebuild(principal: Principal = Depends(get_current_principal)):
    tenant_id = require_tenant_admin(principal, None)  # 403 unless the tenant's admin
    ...
```

### Command-Level Authorization

`MotetContext` carries **identity** (`motet.principal_id`, `motet.tenant_id`) but **not roles** — a command runs on a worker, detached from the request that authorized it. So a command that needs to make a role decision must be handed the roles it should decide on, as ordinary command data. This sample, like the other command samples on this page, is bundle code:

```python
from typing import Any, Dict, List

from motet_sdk import BaseCommandData, MotetContext, motet
from pydantic import Field

class AdminData(BaseCommandData):
    principal_roles: List[str] = Field(
        default_factory=list,
        description="Roles of the calling principal, resolved at the API boundary",
    )

@motet.command()
def admin_command(data: AdminData, motet: MotetContext) -> Dict[str, Any]:
    """Run an operation only a tenant admin may."""
    if "tenant-admin" not in data.principal_roles:
        raise PermissionError("tenant-admin role required")
    return {"result": "success"}
```

This is the pattern the built-in commands use — `agent_list` takes `principal_roles` and filters visible agents against it rather than reading roles from context.

Because the caller supplies the roles, a command-level check is **defense in depth, not the gate**. Anything that must not be bypassed belongs at the API boundary, where the token is verified. Tenant isolation is the exception: `motet.tenant_id` comes from the verified context and is applied by the runtime, so scoping does not depend on the caller being honest. With user grants on, so are the roles: a command's `principal_roles` are then the ones its grant carries, signed by the platform, whatever it arrived with (next section).

### User grants

A **user grant** is the platform's signed statement of which user a piece of work is for. It names the tenant, the principal, the principal's roles as the API recorded them, and the root command the work descends from, and it lives for 15 minutes. Tenant and principal context say *who asked*; the grant is what lets a worker or seat that did not see the request prove it.

**Who mints one.** The API, when it dispatches a root command for a product tenant's user, and the platform worker, when a schedule fires, for the schedule's owner. Children inherit their parent's. No grant is minted for the platform tenant, for `system`, or for a seat or service principal, so work under those identities is never checked for one. A grant about to expire is refreshed before a child is dispatched, and a resumed command whose grant expired while it was suspended gets a fresh one with the same claims. Authors do not manage any of this.

**What checks it.** Two things, both locally, with the platform's public keys:

- Every worker and seat, before it runs a command for a product tenant's user: the grant must be the platform's, unexpired, for this tenant and principal, and for this command's root. A hosted bundle's seat also requires a grant narrowed to its own bundle.
- The vault, before it resolves a credential a seat asks for on a user's behalf.

**Modes.** `off` mints nothing. `log` mints and, when a check fails, logs it and goes on. `enforce` mints and refuses: the command fails, or the resolve answers 403. The platform default is `MOTET_USER_GRANT_MODE` (`off` in the code; a deployed stack sets `enforce`), and a tenant's compute domain may set its own, which wins: `motet tenants domain provision <tenant> --user-grant-mode enforce`, or `user_grant_mode` on `POST /api/v1/tenants/{tenant_id}/domain`. That is the rollout tool: enforce on a new tenant first, read the `user_grant_check_failed` lines ([Troubleshooting](./troubleshooting-guide.md#user-grant-check-failed)), then move the platform default. Seats learn their tenant's mode on every wake, so a change reaches a seat restored from an older snapshot.

**Stopping a user.** An admin can stop work from running as a principal without touching the identity provider:

| Action | Effect |
|---|---|
| `POST /api/v1/grants/principals/{principal_id}/disable` | The principal gets no new grant: no root command, no scheduled fire, no refresh, no resume, and no credential resolve on its behalf. Grants it already holds stop at their next refresh or resolve, within their 15-minute life. The API also refuses the principal on every route within 5 seconds (`403`), whatever token it holds and however it signs in. You cannot disable yourself |
| `POST /api/v1/grants/principals/{principal_id}/enable` | Grants resume and the API lets the principal in again. A token issued to it before this moment stays refused (`401` `token revoked`): the person signs in again |
| `POST /api/v1/grants/principals/{principal_id}/sign-out` | For a lost device or a leaked token: every token issued to the person before now is refused within 5 seconds, and their sign-in sessions (each browser and CLI) are ended, in every organization they belong to. The person stays enabled and signs in again. Work already running as them is not stopped |
| `GET /api/v1/grants/principals/disabled` | The tenant's disabled principals |
| `POST /api/v1/grants/revoke` (`{"jti": …}`) | One grant, by the id the audit record carries, is refused at its next refresh or resolve |

Each takes an optional `tenant_id`; an admin may name any tenant. Disabling a principal is the incident control; disabling the tenant ([Tenant and project catalog](./organizations-and-projects.md#tenant-and-project-catalog)) stops everyone in it.

**For bundle authors**, three rules follow, listed in the [Permissions, credentials and identity in a bundle](./sdk-permissions-and-credentials.md#permissions): a call to another hosted bundle for a user needs that bundle in `depends_on`; a stored schedule holds no grant, so a run is minted its own for the schedule's owner, or runs as a declared service principal with none; and suspend length never matters, since an expired grant is re-minted on resume.

## Distributed Vault

Motet's distributed vault stores credentials securely. For **REST API** usage (UIs, scripts, MCP environment), see [API Reference — Vault](./admin-api-reference.md#vault-api).

Inside a command, reach the vault through `motet.vault`. You never pass a
tenant id: the vault derives tenant and principal from the command context,
which is what makes isolation automatic rather than a caller responsibility.

```python
@motet.command()
def sync_crm(data: MyData, motet: MotetContext) -> Dict[str, Any]:
    """Sync records from the CRM with the bundle's API key."""
    # A secret the tenant's admin set on the bundle (the manifest's secrets:);
    # a required one that is not set raises BundleSecretMissing, naming it
    api_key = motet.vault.get_credential("crm_api_key")["value"]

    # The bundle's own space: encrypted at rest, private to this bundle in this tenant
    motet.vault.store_credential("cursor", {"value": "page-2"})
    token = motet.vault.get_credential("crm_token", scope="user")  # one value per user

    # A shared tenant credential, read-only, named in permissions.credentials
    github = motet.vault.get_shared_credential("github")

    return {"has_key": bool(api_key), "has_token": token is not None, "has_github": github is not None}
```

`get_credential` returns the stored **dict** (a secret is `{"value": "..."}`),
not a bare string, so read the field you stored. `store_credential` returns a
bool indicating success. A bundle's own names map to `bundle:{bundle}:{name}`
(per user, `bundle:{bundle}:user:{principal}:{name}`) in its tenant's vault; no
other bundle reaches them, the generic vault API refuses them, and uninstalling
the bundle deletes them. Platform credentials (such as `openai_api_key`) and
tenant encryption keys are refused to every method; model calls go through
`motet.models`, which resolves the provider key.

**Security Features**:

- ✅ AES-256-GCM encryption
- ✅ Tenant isolation
- ✅ Access logging
- ✅ Credential rotation
- ✅ TTL expiration

## Getting It Right

Four rules, each paired with the mistake it prevents. Tenant isolation is absent
from this list on purpose — it is structural ([Isolation and encryption](./isolation-and-encryption.md)), and not something
you can get wrong by forgetting.

### Use verified identity, never client-supplied identity

```python
# ✅ From the verified token, via context
principal_id = motet.principal_id

# ❌ From the request body — trivially spoofed
principal_id = request.json["principal_id"]
```

### Validate input with a typed model

Unvalidated paths and identifiers are where injection and traversal get in.
Declaring the shape is also the cheapest validation you will ever write:

```python
from motet_sdk import BaseCommandData
from pydantic import Field

class FileData(BaseCommandData):
    file_path: str = Field(..., pattern="^/allowed/")

# ❌ Path traversal: read_file(request.json["file_path"])
# ✅ Validated before it reaches the filesystem
data = FileData(**request.json)
```

### Gate on roles at the API boundary

The boundary is where the token is verified, so it is the only place a role check
is a *gate*. A command re-check is worth having, but it catches an internal
caller that composed the command wrongly — it is not the thing stopping an
attacker, because `principal_roles` arrives as data:

```python
# ✅ The gate — at the boundary, against the verified principal
tenant_id = require_tenant_admin(principal, None)  # 403 unless the tenant's admin

# ✅ Defense in depth — inside the command
@motet.command()
def sensitive_operation(data: SensitiveData, motet: MotetContext):
    """Run a sensitive operation for a tenant admin."""
    if "tenant-admin" not in data.principal_roles:
        raise PermissionError("tenant-admin role required")
    return perform_sensitive_operation(data)
```

### Read credentials from the vault, never from source

```python
# ❌ Committed to the repository, and now in every clone and every backup
api_key = "sk-abc123"

# ✅ Tenant and principal come from the command context
api_key = motet.vault.get_api_key("weather")
```

Model provider keys are the exception: no code reads them. Call models through
`motet.models` (or `core.model_inference`), which use the organization's own
key from **Model keys** in Manage, or the platform's when its policy allows.
