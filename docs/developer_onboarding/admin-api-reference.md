# Admin API reference

The routes for running an organization rather than chatting in one: organizations and projects, user grants, cost and budgets, provider keys and the vault. The routes an app calls for its users are in the [API Reference](./api-reference.md).

## Tenants and projects catalog API

Catalog of **tenants** (organizations) and the **projects** inside each. Every tenant has the project `default`. A request that works in a project names it with `X-Project-Id` (else its token's project claim, else `default`); the project must be active in the caller's tenant, or the API answers 404 `project_not_found`. These tenant routes do not read `X-Project-Id`. The catalog also feeds Manage's organization and project selectors and Chat Explorer's project picker. See [Organizations, projects and admin roles](./organizations-and-projects.md#choosing-a-project).

All endpoints require authentication. Tenant create/update/delete, project delete and `ensure-defaults` need the platform role (`motet-admin` in `operator`). Project create and update need the tenant's admin (`tenant-admin`) or the platform role.

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/v1/tenants` | List visible tenants. Query: `include_projects`, `status`. Response includes `is_platform_admin`. |
| POST | `/api/v1/tenants` | Create tenant (body: `id`, optional `name`, `description`, `status`, `admin_email`). Where each tenant has its own Valkey, that Valkey and the default compute domain are provisioned first (a failure there is the answer, 500 or 408, and nothing else is done). Its organization is created in the identity provider, and `admin_email` is mailed an invitation and made the organization's admin on accepting. The tenant is created either way; `identity_organization` (`created`, `already there`, `not configured`, or the failure) and `admin_invitation` (`sent`, or why not) say what happened. |
| POST | `/api/v1/tenants/ensure-defaults` | Idempotently seed the `platform`, `operator` and sample `acme` catalog entries, each with its `default` project. |
| GET | `/api/v1/tenants/{tenant_id}` | Get one tenant. Query: `include_projects`. |
| PATCH | `/api/v1/tenants/{tenant_id}` | Update tenant name/description/status. `status: disabled` refuses the tenant's users, service accounts and devices, stops dispatching and waking for it, holds its schedules and releases its seats; its data is kept, and `active` restores it. |
| DELETE | `/api/v1/tenants/{tenant_id}` | Delete a **disabled** tenant everywhere (seats and snapshots, catalog and vault rows, Valkey keys); 409 while it is active or while another tenant runs a bundle it published. Returns what was removed. Audit and spend history stay until their retention. Its organization in the identity provider is deleted and its people's accounts are kept (`identity_organization`: `removed`, `none`, `not configured` or `kept`). |
| GET | `/api/v1/tenants/{tenant_id}/projects` | List projects for a tenant. Query: `status`. |
| POST | `/api/v1/tenants/{tenant_id}/projects` | Create a project (body: `id`, optional `name`, `description`, `status`). |
| GET | `/api/v1/tenants/{tenant_id}/projects/{project_id}` | Get one project. |
| PATCH | `/api/v1/tenants/{tenant_id}/projects/{project_id}` | Update a project's name/description/status/`file_sharing`/`workflow_sharing`/`agent_accounts`. `status: disabled` refuses requests that work in it; its data is kept. The `default` project cannot be disabled (400). `file_sharing` (`members`, `admins`, `off`) says who may share a file with the project, `workflow_sharing` (the same values) who may share a saved workflow with it; changing either unshares nothing. `agent_accounts` (`true` or `false`, off unless set) says whether members may give the agent's own code in a workspace their Lockbox entries; turning it off stops every such use and keeps what each person chose. |
| DELETE | `/api/v1/tenants/{tenant_id}/projects/{project_id}` | Delete a disabled project and everything it holds (memory, conversations and their workspaces, files, MCP sign-ins and Lockbox entries, checkpoints, bundle state, schedules, service accounts, settings); it cannot be undone. Its tenant admin or a platform admin; an Audit row (`api.project_delete`) first. 409 while it is active; the `default` project cannot be deleted (400). Answers `deleted` and `errors`: `deleted: false` names the steps left, and the project stays disabled until the delete is run again. |
| GET | `/api/v1/tenants/domains` | List tenant compute domains (platform admin). |
| GET | `/api/v1/tenants/{tenant_id}/domain` | One tenant's compute domain: desired workers, slots, idle TTL, audit retention, `user_grant_mode`. |
| POST | `/api/v1/tenants/{tenant_id}/domain` | Provision or refresh the domain (platform admin). Body fields include `desired_workers`, `idle_ttl_seconds`, `audit_retention_days`, `seat_log_retention_days` (3 to 90 days, 14 by default), `user_grant_mode` (`off`, `log`, `enforce`, or empty for the platform default; omitted keeps the current mode) `workspace_storage_gib` (the plan for the storage its kept workspaces may use; 0 for the platform default, 20; omitted keeps it) and `valkey_keep_awake` (keep the tenant's own Valkey awake however quiet it is; off by default; omitted keeps it). |
| PUT | `/api/v1/tenants/{tenant_id}/workspace-storage` | The organization's own limit on its workspaces' storage (`limit_gib`, at most the plan; 0 for the plan). Its tenant admin or a platform admin. Once its kept workspaces use it, a new workspace is refused with the cause; workspaces already made keep running. |
| PUT | `/api/v1/tenants/{tenant_id}/seat-budget` | The organization's own limit on the memory its running seats hold at once (`limit_gib`, at most the plan; 0 for the plan). Its tenant admin or a platform admin. Refused below what its seats that always run hold. At the budget an MCP server, a workspace or a package's extra seat is refused with the cause. |
| PUT | `/api/v1/tenants/{tenant_id}/schedule-limits` | The organization's own limits on how many schedules that can still run a person and the organization may have (`per_person`, `per_organization`; at most the plan's caps, 50 and 2,000 unless the operator's plan says other; 0 allows none, null takes a limit off). A bundle's declared schedules are not counted. Its tenant admin or a platform admin; the plan's caps are the operator's (`PATCH .../plan` with `schedules_per_person`, `schedules_per_organization`). |
| GET | `/api/v1/tenants/plans` | Every organization's plan that has a compute domain (platform admin): its `tier`, its own values (0 or empty for its tier's), the plan as it `applies` and its admin's `seat_budget_limit_gib`, with each tier's values (`tiers`). Read from the stored record, so an organization whose Valkey sleeps is listed and not woken. |
| GET | `/api/v1/tenants/{tenant_id}/plan` | The organization's plan (platform admin): its `tier`, its own `seat_budget_gib`, `max_size_class` and `max_package_seats` (0 or empty for its tier's), the plan as it `applies`, its admin's `seat_budget_limit_gib`, what its seats that always run hold (`fixed_mib`; absent while its Valkey sleeps), and each tier's values (`tiers`). |
| PATCH | `/api/v1/tenants/{tenant_id}/plan` | Change only the organization's plan (platform admin): any of `tier`, `seat_budget_gib`, `max_size_class`, `max_package_seats`, `schedules_per_person` and `schedules_per_organization` (0 for the platform's 50 and 2,000; an admin's schedule limit above a new cap is cleared) (0 or empty for its tier's). A field left out keeps its value and nothing else on the compute domain moves. A seat budget lowered below what its seats that always run hold is refused (400); an admin's limit above the new budget is cleared, and `notes` says so. Answers as `GET`. |
| GET | `/api/v1/tenants/{tenant_id}/seats/budget` | The organization's seat budget against what its starting and running seats hold now, by role and by package, what its seats that always run hold (none while its Valkey sleeps; reading does not wake it), and the seats refused at it in the last 7 days. Its tenant admin or a platform admin. |
| PUT | `/api/v1/tenants/{tenant_id}/workspace-retire-max` | The most days a person's own workspace is kept unused in the organization (`max_days`, at most the platform's 365; 0 for the platform's). Its tenant admin or a platform admin. |
| PUT | `/api/v1/tenants/{tenant_id}/audit-retention` | The days the organization's audit rows are kept (`days`, 30 to the platform's maximum, 730 by default; 0 for the platform's default, 365). Rows older than it go at the next retention pass and cannot be brought back. Its tenant admin or a platform admin; an Audit row (`api.audit_retention_set`) first. |
| PUT | `/api/v1/tenants/{tenant_id}/keep-awake` | Whether the organization's people may keep a chat's workspace running while the rest of it sleeps (`enabled`, on by default) and for at most how many hours (`cap_hours`, 0 for the default 8, at most 24). Its tenant admin or a platform admin; writes an Audit row (`api.keep_awake_set`) first. |
| DELETE | `/api/v1/tenants/{tenant_id}/domain` | Remove the domain record (platform admin). |

CLI: `motet tenants …` and `motet tenants domain …` (see [CLI reference for admins](./cli-for-admins.md#health-model-keys-and-the-organization)).

## An admin's read of a person's data

The rule behind every admin read of a person's files, memories and conversations ([Your people's data](./your-peoples-data.md)) is one access check; [Identity and authorization in your code](./identity-and-authorization.md) covers principals and tenants. An admin read that is refused answers 403 with `code` `reason_needed` (needs a case or a reason) or `admin_access_off` (the setting is off); someone with no standing gets 404.

## User grants API

A user grant is the platform's signed statement of which user a command is for; workers, seats and the vault check it ([User grants](./identity-and-authorization.md#user-grants)). Grants are minted and renewed by the platform, never by a client. The admin endpoints are the incident controls and need `tenant-admin` of the tenant; each takes an optional `tenant_id` query (a platform admin may name any tenant).

| Method | Path | Description |
|--------|------|-------------|
| POST | `/api/v1/grants/principals/{principal_id}/disable` | Stop issuing and renewing grants for the principal and stop resolving credentials on its behalf. Grants it holds stop at their next refresh or resolve, within 15 minutes. The API also refuses the principal on every route within 5 seconds (`403`), whatever token it holds and however it signs in. The caller's own id is refused (`400`). Any id is disabled, so someone already removed can still be cut off; the answer's `seen` is `false` when no one with that id has signed in to the organization (usually a mistyped id), and `changed` is `false` when the principal was already disabled. |
| POST | `/api/v1/grants/principals/{principal_id}/enable` | Let the principal get grants and use the API again. `changed` is `false` when it was not disabled. A token issued to the principal before this moment answers `401` `token revoked`. |
| POST | `/api/v1/grants/principals/{principal_id}/sign-out` | Sign a person out everywhere without disabling them: every token issued to them before now answers `401` `token revoked` within 5 seconds, and when the organization's directory has the person (`seen`), the sign-in sessions the stack holds for them are ended (`sessions_ended`), which signs them out of every organization they belong to. A person an identity provider of the organization signs in has none here: their application fetches a new token. All three routes answer `503` when the change could not be recorded; send it again. |
| GET | `/api/v1/grants/principals/disabled` | The tenant's disabled principals. |
| POST | `/api/v1/grants/revoke` | Body `{"jti": "…"}`: refuse one grant, by the id the command audit record carries (`grant_jti`), until it would have expired. The id is not checked: grants are not listed when they are issued, so a jti no grant has is denied like any other. |
| POST | `/api/v1/grants/exchange` | Seats only, authenticated by the seat's vault lease: refresh or re-bind a grant the seat holds. Not a client call. |

## Cost and usage API

Cost tracking and budget management. All endpoints require authentication; costs are scoped to tenant.

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/v1/cost/summary` | Daily cost summary (tokens, cost USD, cache savings). Query: `date` (a UTC day), `tenant_id` |
| GET | `/api/v1/cost/summary/by_principal` | Daily cost broken down by principal, with `principals` (each id's name and email, when known). Query: `date` (a UTC day), `tenant_id` |
| GET | `/api/v1/cost/people` | Spend per person over a range of UTC days: each person's `cost_usd`, `requests`, `unpriced_requests` and `total_tokens`, by `principal_id` (ids only, no names), ordered by id, and the totals of everyone matched (`total_people`, `total_cost_usd`, `total_requests`, `total_tokens`). Query: `from`, `to` (YYYY-MM-DD, both included, 31 days at most; today when omitted), `provider` (one identity provider's people), `principal_id`, `limit` (1-500, default 100), `cursor` (the last answer's `next_cursor`), `tenant_id`. A service account of the scope `cost` reaches this and the other cost reads, and nothing else |
| GET | `/api/v1/cost/usage` | A day's usage and its month to date (spend, requests, tokens; spend and requests split by whose key paid: `cost_tenant_usd`, `cost_platform_usd`, `requests_tenant`, `requests_platform`; `billed_usd`; `unpriced_requests`; seat-hours, committed GiB-hours, wakes, cold wakes), from the cost and seat usage records, with budget status, the worse of the daily and monthly limits (ok, warning, critical, exceeded; `no_limit` when neither is set). Days and months are UTC. Query: `date`, `tenant_id` |
| GET | `/api/v1/cost/seats` | Seat-hours, committed GiB-hours, wakes and cold wakes per UTC day, tenant and seat role, and `storage`: what parked workspaces held per day and tenant, in GiB-days (`totals.workspace_gib_days`). Query: `start` (YYYY-MM-DD), `days` (1-92, default 7), `tenant_id` |
| GET | `/api/v1/cost/budget` | Get budget configuration (the organization's daily/monthly limits, each person's daily/monthly limits, alert threshold) |
| PUT | `/api/v1/cost/budget` | Update budget configuration (`tenant-admin` of the tenant). Body: `daily_limit_usd`, `monthly_limit_usd`, `person_daily_limit_usd`, `person_monthly_limit_usd` (0 removes one; null or absent keeps it), `alert_threshold_pct`. A per-person limit applies to every person and service-account token on its own spend |
| GET | `/api/v1/cost/events` | Model calls from the cost record, newest first, each with `key_source`, `cost_usd` (null when unpriced) and `billed_usd`, a UTC `timestamp`, and `principals` (each principal id's name and email, when known). Query: `count`, `before` (ISO 8601 time; the last event's `timestamp` for the next page), `tenant_id` |
| GET | `/api/v1/cost/conversation/{conversation_id}` | Estimated USD for one conversation. Query: `include_children` (default true). `cost_usd` omitted when unknown |

### Querying across tenants

`tenant_id` accepts three forms on `summary`, `summary/by_principal`, `usage`, and `events`:

| Value | Result |
|-------|--------|
| omitted | Your own tenant |
| a tenant id (e.g. `acme`, `operator`, `platform`) | That tenant only. `platform` is the platform's own tenant, not a fleet total |
| `__all__` | Every tenant in the catalog, summed. Callers without global scope get their own tenant instead |

Aggregate responses set `tenant_id` to `__all__` and list the tenants included in `aggregated_tenant_ids`. Because budgets are configured per tenant, an aggregate `usage` response returns empty `limits` and `budget_status: "not_applicable"` rather than combining limits.

```bash
export MOTET_JWT_TOKEN=$(motet auth token)

# Fleet-wide spend today
curl -H "Authorization: Bearer $MOTET_JWT_TOKEN" \
  "$MOTET_API_URL/api/v1/cost/summary?tenant_id=__all__"

# Platform tenant only
curl -H "Authorization: Bearer $MOTET_JWT_TOKEN" \
  "$MOTET_API_URL/api/v1/cost/summary?tenant_id=platform"
```

## Provider keys API

Each call to a cloud model uses the organization's own key for that provider when it has one, otherwise the platform's key when the organization's provider policy allows it. If the provider rejects the organization's own key (401 or 403), the call fails with an error that says so; it is never retried on the platform's key. Bundle code never receives a provider key: call models through `motet.models` (or `core.model_inference`), which find the key.

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/v1/providers` | Per provider: whose key a call would use (`key_source`: `tenant`, `platform` or null), the organization's own key (`last_four`, `base_url`, `organization`, `project`, `set_at`, `set_by`, `tested_at`, declared `models` prices, `unpriced_models`), and whether the platform's key may be used. Never a key. Query: `tenant_id` (platform admin) |
| PUT | `/api/v1/providers/{provider}/key` | Set or replace the organization's key. Body: `api_key`, optional `base_url` (an https, public, OpenAI-compatible endpoint), `organization`, `project`, `models` (`{"my-llama": {"input_per_mtok": 0.2, "output_per_mtok": 0.6}}`). The key is checked with one call to the provider first and stored only when it passes; the answer is `ok` and the provider's `message`. A key with its own endpoint is checked from the organization's own seat |
| POST | `/api/v1/providers/{provider}/test` | Check the stored key again; a pass records `tested_at` |
| DELETE | `/api/v1/providers/{provider}/key` | Remove the organization's key |
| GET | `/api/v1/providers/summary` | One line per organization: providers on its own keys and on the platform's (platform admins) |
| GET | `/api/v1/providers/policy` | The platform default, the organization's override and the policy its calls run under (`effective`: platform key allowed per provider, allowance, markup), with `allowance_used_usd`. Query: `tenant_id` (`platform` for the default alone, platform admins) |
| PUT | `/api/v1/providers/policy` | Set the platform default (platform admins). Body: `default` and `providers` (`{"openai": {"platform_fallback": false}}`), `allowance` (`usd`, `period` `once` or `month`, `on_exhausted` `refuse`, `warn` or `bill_overage`), `markup_pct` |
| PUT | `/api/v1/tenants/{tenant_id}/provider-policy` | Set an organization's override; a field left out inherits the default. A platform admin sets any field; the organization's own admin sets only `own_keys_only` (providers it uses only its own key for) |
| DELETE | `/api/v1/tenants/{tenant_id}/provider-policy` | Drop the override so the organization inherits the default (platform admins; its `own_keys_only` is kept) |

Providers: `openai`, `anthropic`, `gemini`, `xai`, `moonshot`, `deepseek`, `meta` (every one but `gemini` may carry its own endpoint). The allowance covers spend the platform's keys pay: inside it a call bills nothing; past it `refuse` refuses the platform's key, `warn` lets calls through unbilled and raises `providers.allowance_exhausted`, `bill_overage` bills the rest at cost plus the markup. Admins manage their own organization; a platform admin names another with `tenant_id`. Each change is an audit row (who, provider, last four). The CLI is `motet providers list|set|test|remove`; `set` reads the key from `--from-file`, `--from-env` or a hidden prompt, never the command line.

```bash
motet providers set openai --from-env ACME_OPENAI_KEY
motet providers set openai --from-file key.txt --base-url https://gateway.example.com/v1 --price my-llama=0.2/0.6
motet providers list
motet providers policy set --tenant-id acme --fallback openai=off --allowance 25 --period once
motet providers policy show --tenant-id acme
```

## Model endpoints API

An organization's own model servers and gateways, for its admin or a platform admin (`tenant_id` names another organization). What an endpoint is: [Model endpoints](./model-endpoints.md).

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/v1/model-endpoints` | The organization's endpoints (`name`, `base_url`, `protocol`, `models`, `sign_in` summarised as `api_key_last_four`, `username` and `header_names`, and `not_used_reason`), the platform's as far as it may use them, and `own_endpoints_allowed`. Never a sign-in |
| PUT | `/api/v1/model-endpoints/{name}` | Add or replace one. Body: `base_url` (https, public), `protocol` (`chat_completions` or `responses`), `models`, and `sign_in` (`api_key`, or `username` and `password`, and `headers`; `{}` for none). Without `sign_in` the stored one is kept, for the same address only. The answer is every endpoint after |
| DELETE | `/api/v1/model-endpoints/{name}` | Remove one and its sign-in |

A provider policy's `own_endpoints` (`true`, `false` or left out to inherit) says whether an organization may use endpoints of its own. Each change is an audit row. The CLI is `motet model-endpoints list|set|remove`.

## Vault API

The vault stores credentials (API keys, tokens) with encryption and tenant isolation. **In commands** use `motet.vault`; **from UIs or scripts** use the REST API below.

### Programmatic (inside commands)

```python
# The bundle's own space by short name (decrypted on read); None when absent
cursor = motet.vault.get_credential("cursor")

# Store in the bundle's own space (encrypted at rest); scope="user" keeps one value per user
motet.vault.store_credential("cursor", {"value": "page-2"}, credential_type="custom")

# A shared tenant credential the manifest's permissions.credentials names (read-only)
github = motet.vault.get_shared_credential("github")
```

`credential_type` is one of `api_key`, `bearer_token`, `oauth_token`, `database_password`, `ssh_key`, `certificate`, `service_account_key` or `custom` (the default).

### MCP servers (ops)

The state of each MCP server an organization installed or disabled, and the platform admin's control of one. Every route needs sign-in. `GET` answers for the organization the request names (`?tenant_id=`, default the caller's own); a platform admin who names none gets every organization's. Anyone but a platform admin gets each server's state, tools and a short last error, without the ids of the seats behind it. The control actions need the platform role and `?tenant_id=`, the organization the server is installed for; they act at once and answer `{"status": "done", "op": ..., "service_id": ..., "tenant_id": ..., "changed": ...}`.

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/v1/mcp/servers` | List MCP servers: `status` (`running`, `not_started`, `failed` or `disabled`), why an instance's last start failed (`last_error`, `failed_instances`), how many people must sign in again (`needs_sign_in`), transport, sharing and lifecycle, the server's running seats (`instance_count`, `instance_ids`) and its tools. |
| POST | `/api/v1/mcp/servers/{service_id}/restart` | End the server's running seats; its next call starts a new one. |
| POST | `/api/v1/mcp/servers/{service_id}/disable` | Disable the server for the organization: its tools leave the workers and its seats are ended. |
| POST | `/api/v1/mcp/servers/{service_id}/enable` | Enable a disabled server: its tools return to the workers. |
| POST | `/api/v1/mcp/asks/{ask_id}` | Answer a question an MCP server asked the caller during one of their tool calls: `{"action": "accept", "content": {...}}` or `{"action": "decline"}`. The question arrives as a `tool_question` frame ([Streaming Responses](./streaming-responses.md)). |

An organization's admin installs and reviews servers under `/api/v1/mcp/gallery` and `/api/v1/mcp/tenant-servers` ([MCP servers: reference](./mcp-servers-reference.md#routes)). Both `PUT` routes take `trust_changes` (whether the organization trusts the server to change its tools while it runs; kept when omitted), and both listings answer it with what the running server changed (`changes`).

A server starts on its first call, so `not_started` is the usual state of an installed server nobody has called. An MCP server seat has no published port; this endpoint and Manage's MCP Servers page are its state. Vault credential mappings are under `/api/v1/vault/mcp/*`.

### Vault REST endpoints

All require authentication unless noted. Credentials are scoped by tenant and principal.

| Method | Path | Description |
|--------|------|-------------|
| POST | `/api/v1/vault/credentials` | Store a credential (body: credential_id, credential_data, credential_type, scope, optional tenant_id, project_id, expires_at, tags, description). Needs `tenant-admin` of the tenant, and writes an Audit row (`api.vault_credential_stored`, the credential's name and who stored it) before it stores; when the row cannot be written nothing is stored (503). Platform credentials (shared provider keys such as `openai_api_key`, and `platform:` ids) need a platform admin (`motet-admin` in `operator`); tenant encryption keys (`encryption:tenant:…`) are refused. Either refusal is 403. |
| POST | `/api/v1/vault/credentials/retrieve` | Retrieve a credential by key (body: credential_key, optional tenant_id, project_id). Needs `tenant-admin` of the tenant, and writes an Audit row (`api.vault_credential_read`) before it reads (503, nothing read, when it cannot). Platform credentials (shared provider keys such as `openai_api_key`, and `platform:` ids) are returned only to a platform admin; tenant encryption keys (`encryption:tenant:…`), a person's sign-in rows (`oauth:tokens:…`) and lockbox token entries (`lockbox:entry:…`) are refused: the [Lockbox API](./api-reference.md#lockbox-api) describes those and returns neither. Each refusal is 403. |
| GET | `/api/v1/vault/credentials` | List the tenant's credentials (metadata only). A `tenant-admin` of the tenant gets each row's type, scope and description; any other member gets only the names (`credential_id`) of the shared credentials their own scope reaches, and no `bundle_spaces`. Platform credentials are listed only to a platform admin. Tenant encryption keys, provider keys (see `/api/v1/providers`) and webhook signing secrets are never listed. A bundle's rows are in `bundle_spaces`, read-only. Query: tenant_id, project_id, credential_type. |
| GET | `/api/v1/vault/credentials/{credential_id}` | Get metadata for one credential (no secret value). |
| DELETE | `/api/v1/vault/credentials` | Delete a credential the caller owns, or one with no owner, in the caller's tenant (body: credential_id). Needs `tenant-admin`, writes an Audit row (`api.vault_credential_deleted`) first, and has the same 403 rules as POST. |
| POST | `/api/v1/vault/mcp/environment` | Describe an MCP server's environment for the caller, in the request's project (body: mcp_server_id, optional tenant_id). Returns `variables`: for each variable the server's credentials fill, its `name`, `status` (`set` or `missing`), the `reason` a missing one is missing (`not_connected`, `not_allowed`, `needs_reconnect`, `not_set_up`, `not_a_person`) and the `credential` that fills it: `whose` (`person`, `organization`, `platform`), `kind`, and for the caller's own lockbox entry its `entry`, `scope`, `account` and, for a token, `last4`. No value is returned to any caller, and asking records no use. A variable only a platform credential fills is listed for a platform admin alone. |
| GET | `/api/v1/vault/mcp/servers` | List MCP servers that have registered credential mappings. |
| GET | `/api/v1/vault/health` | Vault health check (no auth). |
| GET | `/api/v1/vault/stats` | Vault statistics for dashboards (total/active/expired credentials, vault status). Counts the rows `GET /api/v1/vault/credentials` lists for one tenant: a tenant admin's own, or the tenant a platform admin names (query: tenant_id). A platform admin naming no tenant gets every tenant's rows counted. |
| GET | `/api/v1/vault/metrics` | Vault client metrics (auth required). |

The **Chat Explorer** app does not call the vault API directly; when tools (e.g. MCP) need API keys, the backend resolves them via the vault in commands. The **manage/ops UI** can use list, stats, and health to show vault status. For UIs that let users store or manage credentials, use the credentials endpoints above. See [Isolation and encryption](./isolation-and-encryption.md) for encryption and tenant isolation.
