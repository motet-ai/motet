# Tenancy

Catalog of **tenants** (organizations) and the **projects** inside each (the units that separate data and credentials: memory, conversations, MCP OAuth tokens, bundle state). Every tenant has the project `default`: `create_tenant` creates it, `delete_project` refuses it and `update_project` refuses to disable it. The API checks the project a request works in against this catalog (`motet/interfaces/api/shared/projects.py`).

## Components

| Module | Role |
|--------|------|
| `tenant_registry.py` | CRUD for tenants and nested projects on the catalog record `create_tenant` reaches the tenant's own Valkey before it writes the catalog row, so a tenant with none yet (not provisioned) is refused with nothing written; `check_new_tenant` validates an id and refuses a taken one before anything is started. |
| `catalog_seed.py` | The tenants a stack starts with (`STACK_SEEDS`): `platform`, the platform's own tenant (system work, no people), and `operator`, the organization staff sign in to and where the API key acts. `seed_tenant` writes a seed and its `default` project when missing; the migrator runs it for both on every stack, and `ensure_defaults` adds the local sample `acme` the same way |
| `operator.py` | `ensure_operator_domain()`: creates `operator`'s catalog record and a ready compute domain with user grants enforced (`user_grant_mode` `enforce`) and its Valkey kept awake (`valkey_keep_awake`) when missing, at the platform worker's boot, waking its Valkey first if it sleeps; an existing domain keeps its settings, except a grant mode other than `enforce` or a Valkey allowed to sleep, which are set back |
| `tenant_catalog_record.py` | The record in Postgres: `catalog.tenants`, `catalog.projects`, `catalog.tenant_domains`, `catalog.tenant_services` (the organization's record of each Lockbox service it narrows or defines), and the per-tenant revision (`catalog.revisions`) every write bumps in the same transaction |
| `platform_copies.py` | The copies of platform data in every tenant that a tenant's seat reads instead of the platform key: the platform's workflows and the preview relay's announcement (`{tenant}:platform_catalog:`) the discovery catalog blob (`{tenant}:fd_blob`) and the documentation's meaning index (`{tenant}:docs_index`). One transaction per tenant, each family's version key last; written after each platform write, seeded at provision, refreshed by the catalog projection pass where a version differs, a seed dropping copies of keys the platform no longer has. Writing them is platform upkeep: it runs in a sweep from any process (the preview relay's start included) and skips a tenant whose Valkey sleeps, which the reconcile brings up to date after its wake. A family a tenant's gateway refuses (`NOPERM`: a seat host's gateway on a build without it, while a deploy runs) waits for a later pass with one `platform_copies_refused` warning; the tenant's other families and the other tenants do not wait with it |
| `tenant_projection.py` | The write-through projection into Valkey (the domain hash, `motet:tenant:index` membership, `motet:tenant:disabled` membership for a disabled tenant, each project's `file_sharing`, `workflow_sharing` and `agent_accounts` settings, and the organization's Lockbox service records) at the record's revision, and the reconcile that rebuilds it |
| `agent_accounts.py` | A project's `agent_accounts` setting: whether its members may give the agent's own code in a workspace their Lockbox entries. Off unless a tenant admin turns it on (`catalog.projects.agent_accounts`); projected to `{tenant}:tenant:catalog_agent_accounts`, which `projected_agent_accounts` reads (nothing projected reads as off) |
| `project_sharing.py` | Who may share with a project: one setting per kind (`SharedKind`: `file_sharing` for files, `workflow_sharing` for authored workflows, each a `catalog.projects` column), with the same values (`ProjectSharing`: `members` by default, `admins`, `off`). Projected to `{tenant}:tenant:catalog_<kind>`, which `projected_sharing` reads (None when nothing is projected: a share is refused). `may_share` / `may_unshare` say who may share (the owner, under the setting) and stop (the owner or a tenant admin, whatever the setting). |
| `tenant_purge.py` | `delete_tenant(tenant_id)`: deletes a disabled tenant everywhere (final audit and cost ingest, seats and snapshots, catalog rows in one transaction, vault rows with its KEK, Valkey keys and search indexes, and the platform's record of the revision its projections reached, `platform_revision_keys`, so a tenant recreated under the same id projects again), refused while another tenant runs a bundle it published; the audit record and spend history stay. Last it deletes the tenant's organization in the identity provider as the platform workers' account (`remove_identity_organization`: managed members are made unmanaged first, so no person's account is deleted; a stack without the account leaves the organization and the report's `note` says so). A delete that reported errors is run again to finish, after its catalog rows are gone too (`deleting_key`, the platform marker it keeps until a run ends with no errors). Run by `core.delete_tenant` on the platform worker |
| `project_purge.py` | `delete_project(tenant_id, project_id)`: deletes a disabled project (never `default`) and everything it holds, on the platform worker (`core.delete_project`, given a memory vector store that only deletes): its catalog rows (service accounts, schedules, tool rules, approvals, oversight settings, grants, memory policy entry), conversations and their workspaces, memory vectors and keys, files, vault rows and Lockbox records, checkpoints, bundle state, activity entries and change-log rows; the catalog row last, only when every step succeeded, so a delete that stopped part way is run again |
| `tenant_status.py` | `tenant_disabled(tenant_id)` / `require_tenant_enabled(tenant_id, action)`: whether a tenant is disabled, read from `motet:tenant:disabled` on fleet processes (5 s cache). While Valkey cannot be read or the projection's sentinel is missing, the tenant's row in the stored record answers; when that cannot be read either the check refuses (`TenantStatusUnreadable`, 503). Sign-in, device tokens, dispatch, seat wakes and schedule fires ask it; `TenantDisabledError` is the refusal |
| `tenant_domains.py` | Tenant compute-domain catalog (written to the record, read from the Valkey projection): status, desired workers, `slots_per_worker`, `requests_per_minute`, idle TTL, audit retention (the operator's at provisioning or the organization admin's, `set_audit_retention`, 30 days to `MOTET_AUDIT_RETENTION_MAX_DAYS`), user grant mode, whether its own Valkey is kept awake (`valkey_keep_awake`, the platform's plan; the idle sweep never puts it to sleep), and the plan: its `tier`, the seat budget (`seat_budget_gib`) and the caps on a package's seats (`max_size_class`, `max_package_seats`; `motet.core.bundles.seat_settings.plan_caps`), changed alone by `set_plan` (the operator's plan editor, `PATCH /api/v1/tenants/{id}/plan`: nothing else moves, a budget below the seats that always run is refused, an admin's limit above the new plan is cleared). Read by the router (fail-closed tenant worker filter), worker sizing, and the tenant-aggregate rate limiter. `normalize_domain_tenant_id` validates domain ids (slug; `platform` / `unassigned` reserved). `get_tenant_domain` answers a tenant whose Valkey sleeps (or is going to sleep) from its stored record and None for a failed lookup; `get_tenant_domain_or_raise` raises `TenantDomainLookupFailed` for callers that must not read it as "no domain" (MCP manager resolution) |
| `caller.py` | `require_platform_caller(motet, command)`: the check every platform operation makes (tenancy, seat lifecycle, bundle deploy). The command's envelope must run as the platform tenant and the entry must not carry the Valkey gateway's stamp; the API stamps the caller's own tenant, so a product tenant's command is refused. `require_platform_or_seat_of(motet, command, tenant_id, role=, seat_id=)`: the platform, or a tenant's own seat asking for its seats under its own tenant (wake, MCP server seats, workspace seats), with the stamp's role and seat checked when present. `require_platform_process(motet, command, tenant_id)`: an unstamped entry under the platform tenant or `tenant_id` (a claim). `require_operator_admin(motet, command)`: a platform admin's own request from a turn in `operator` (`core.admin_read`): the envelope and the gateway's stamp name `operator`, and the command's user grant, verified again, signs `motet-admin` |

## Storage

Tenants, projects and compute domains live in Postgres (schema `catalog`,
login `motet_catalog_service`, URL `MOTET_CATALOG_DATABASE_URL`). Only the
API, the platform worker and vault-init hold that URL, so only they create,
change or list tenants and projects. The migrator is the one other writer:
after every migration run it seeds `platform` and `operator`, each with its
`default` project, with its own login (rows only, `INSERT ... ON CONFLICT DO NOTHING`), so the API key
and `motet-admin` have a project on a fresh or wiped stack. A write goes to the
record first, then projects into Valkey for every other reader (the migrator's
seed is projected by the reconcile below):

| Valkey key | Type | Purpose |
|-----|------|---------|
| `{tenant_id}:tenant:domain` | hash | The compute-domain record (projection) |
| `motet:tenant:index` | set | Every tenant with a catalog row or a compute domain (projection) |
| `{tenant_id}:tenant:catalog_rev` | string | The record revision the tenant's keys were projected at; an older one is refused |
| `{tenant_id}:tenant:catalog_services` | hash | Service id to the organization's record of it (JSON: its narrowing, and later its own definition); read by `security.lockbox_services` on the API and the tenant's seats |
| `motet:catalog:rev:tenant:{tenant_id}` | string | The record revision the tenant's index and disabled-set membership were projected at; an older one is refused |
| `{tenant_id}:tenant:catalog_version` | string | The discovery-catalog version materialized for the tenant (Valkey only) |
| `motet:catalog:projected:tenant` | string | Sentinel; missing after a flush or restore |

`imf.catalog.project` (platform worker, every 15 s) rebuilds every tenant
whose projected revision is missing or behind and drops index ids the
record does not know, when the sentinel is missing or every two minutes.
A projection that fails after a write is logged and repaired by that task.

Compute domains are managed by the control-plane commands `provision_tenant`,
`claim_tenant_worker`, `ensure_tenant_seat`, and `tenant_domain_list`
(`motet/core/commands/builtin/tenancy.py`). `provision_tenant` also creates the
tenant's catalog record and its `default` project when absent (`ensure_tenant_catalog`,
which mints the tenant's encryption key) and leaves an existing one as it is.
It creates the tenant's artifact and memory search indexes too (`create_tenant_indexes`
in `search_indexes.py`, which the platform worker's boot also runs for every tenant),
and fails when it cannot: without its memory index a tenant saves no facts.
A tenant listing is the catalog rows; the index also keeps a tenant that has
only a compute domain. Local compose seeds `acme` via
`seed_product_domain` (`MOTET_SEED_TENANT_DOMAINS`, at the platform worker's boot, which starts the tenant's Valkey first and leaves a tenant whose Valkey sleeps as it is) and assigns
product workers to that tenant.

Client ids for `get_sync_redis_client`: `tenant_registry`, `tenant_domains`.

## API / CLI

- REST: `/api/v1/tenants` (see `motet/interfaces/api/v1/tenants.py`); compute
  domains at `GET /api/v1/tenants/domains` and
  `GET`/`POST`/`DELETE /api/v1/tenants/{tenant_id}/domain`; blank-worker
  checkout at `POST /api/v1/workers/{worker_id}/claim`; scale-from-zero
  at `POST /api/v1/workers/ensure-seat`
- CLI: `motet tenants …`, `motet tenants domain …`,
  `motet workers claim <worker_id> <tenant_id>`,
  `motet workers ensure-seat <tenant_id>`

## Boundaries

- **Not** JWT remapping (`MOTET_TENANT_ID_MAP_JSON`)
- **Not** `ScopedRegistry` (in-process visibility grants)
- **Not** bundle content catalogs (`bundle:{id}:catalog`)

Tenant ids `motet`, `imf`, and other shared first segments (`worker`,
`lock`, …) are reserved. Those prefixes are the shared control plane
(`motet:events:…`) and an ElastiCache glob `~motet:*` would match them.
`platform` is allowed (different first segment from reserved `motet`).
It is the platform's own catalog tenant (no people) and the worker assignment slug, not a
product compute domain: you cannot provision or claim it. Catalog tenant `default` is
not a product org: create and provision reject it. Every stack has
`platform` and `operator` (the migrator's seed); `acme` is a local seed only
(`ensure-defaults`, or the platform worker's `MOTET_SEED_TENANT_DOMAINS`).
