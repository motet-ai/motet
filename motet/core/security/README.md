## Package: security

**Distributed security infrastructure** with authentication, authorization, and multi-tenancy for distributed AI operations.

### Purpose
- **Principal-Based Authentication**: JWT/JWKS validation with principal and tenant extraction
- **Distributed Authorization**: Role-based access control across distributed commands and workers
- **Multi-Tenancy**: Tenant isolation and data segregation in distributed operations
- **Rate Limiting**: Distributed rate limiting with Redis backend support
- **Egress Control**: Domain policies and PII redaction for distributed tool execution

### Components
The package module exports nothing; import each submodule directly
(`from motet.core.security.auth import extract_principal`). Worker code imports
`system_principals` or `vault_client` without loading `auth`, which needs FastAPI.

- `auth.py`: JWT/JWKS utilities, API key checks. `_verify_jwt_token(...,
  allow_expired=True)` relaxes only the expiry check, to tell an expired
  token from an invalid one; nothing accepts an expired token as a
  credential.
- `sign_in_sessions.py`: a person's sign-in (a browser, or `motet auth
  login`) as a refresh session. The identity provider's refresh token stays
  sealed on the server; the client holds a refresh handle (`mr_…`) that
  each renewal replaces. A replaced handle presented again ends every
  session of that identity-provider sign-in.
  `end_person` ends every session of one person, for an admin signing
  them out everywhere.
- `boot_signing.py`: signs a bundle disk's manifest after the host pushes it
  to the runtime bucket, with the stack's boot-signing key in AWS KMS
  (`MOTET_BOOT_SIGNING_KEY_ID`, and the sign-only identity
  `MOTET_BOOT_SIGNING_AWS_*` the platform workers alone get). Hosts boot
  nothing from the bucket whose manifest the platform has not signed; a
  publish it cannot sign fails.
- `user_grants.py`: the user grant format. A 15-minute Ed25519 JWT naming the
  tenant, principal and root command of a piece of work (internal-only
  audience, `kid`, 120 s clock skew); `UserGrantToken` prints as `<redacted>`;
  `GrantKeyRing` holds the signing key and the public JWKS; a `cnf` grant
  verifies only for the seat whose lease hash it carries.
- `user_grant_keys.py`: custody of the grant signing key. It is the platform
  vault row `platform:user_grant_signing_key`, loaded in-process only by a
  whole-fleet process (the API and the platform worker); the vault's
  `/resolve` refuses every `platform:` credential to seats and devices.
  `rotate_grant_signing_key` keeps the replaced public key verifying.
- `user_grant_dispatch.py`: when a command gets a grant. With
  `MOTET_USER_GRANT_MODE` `log` or `enforce`, a root command dispatched by the
  API or the platform worker for a product tenant's user gets one naming it as
  `root`; a scheduled fire gets one for the schedule's owner; a grant with
  under two minutes left is verified and re-minted before it is stored for
  dispatch. The grant rides in the encrypted command-data blob, and children
  inherit it (`DistributedCommand._create_context`). A seat cannot mint; it
  refreshes through `POST /api/v1/grants/exchange` with its vault lease.
  `seat_grant_settings(tenant_id)` is what a seat backend starts a seat with:
  the tenant's mode and, with grants on, the public keys.
  Before a command goes to one worker its grant is re-bound for it
  (`bind_for_target`). A resumed slice whose grant is bound to another seat
  (it suspended there) has it moved to its own lease before its check
  (`remint_for_resume`); the exchange allows that only for the seat the
  resume was enqueued to. An MCP request carries no grant: the worker that
  sends it reads the caller's credential under its own command's grant.
- `user_grant_check.py`: the grant checks. A worker or seat checks a product
  tenant user's command before running it (tenant, principal, `root` among its
  cancel scopes, `cnf` against its own lease); the vault's `/resolve` checks
  the grant a seat presents (`X-Motet-User-Grant`) when it resolves on a user's
  behalf. `log` logs failures, `enforce` refuses them.
- `user_grant_revocations.py`: disabled principals and revoked grants, change-logged so a rebuilt Valkey keeps them; a check on a tenant whose Valkey lost them and is not restored yet (no `{T}:kv:built`) answers `revocation_unknown`
  (Valkey, per tenant; seats have no access). Every mint, refresh, resume
  re-mint, exchange and on-behalf-of resolve consults it; a store that cannot
  be read refuses. Admins manage it through `/api/v1/grants/principals/...`
  and `/api/v1/grants/revoke`. `disable_principal` and `enable_principal`
  answer whether they changed anything; no id is checked first, so a
  person already removed can still be disabled.
- `principal_directory.py`: who a principal id is, per tenant
  (`catalog.principals`): the display name and email the identity provider
  last sent, the roles the principal last carried and its kind (`person`,
  `service_account`, `api_key`, `header`). `get_current_principal` calls
  `note_seen` (off the request, at most every 5 minutes per principal per
  process, at once on a change); the audit and cost APIs read it with
  `lookup` and `search`, and the people API lists a tenant's people with
  `people`. A tenant delete removes its rows. A row also holds the identity
  provider that signed the principal in (`provider`, empty for the stack's
  own sign-in); `people` lists the stack's own sign-ins only.
- `identity_providers.py`: the identity providers an organization trusts
  (`catalog.identity_providers`, one row per organization and provider id):
  the issuer, the audiences, where the keys come from (`jwks_url` or up to
  five `public_keys`), the browser origins, the one project and the surfaces
  its people work on, and its daily and monthly spend limits. The module
  holds the record's shape rules (`provider_refusals`), the Postgres record
  and its per-process cache (`RECORD_CACHE_SECONDS`), and the origins every
  enabled provider on the stack lists (`allowed_origins`, for CORS).
- `identity_provider_tokens.py`: verifies a provider's token and names the
  person. The token's issuer picks the provider among the organization's
  enabled ones; its keys are fetched from the provider's key endpoint
  (https, public addresses only, cached) or taken from the record; the
  algorithm must fit the key's type (RS256, ES256 or EdDSA); `exp`, `iat`,
  `sub` and one of the provider's audiences are required. The person is
  `idp:{provider_id}:{sub}` in the provider's project with the role
  `limited` and the claim `provider`. `TokenRefused` carries the status and
  whether the failure counts toward the failed-authentication limit.
- `principal_cutoffs.py`: who the API refuses whatever token they hold
  (`catalog.principal_cutoffs`, one row per organization and principal:
  `disabled` and `revoked_before`). A token cannot be taken back once
  issued, so `auth.py` checks every principal a token authenticates (the
  stack's own sign-in, an organization's identity provider, a service
  account) against its row, read by key and kept per person for
  `CUTOFF_CACHE_SECONDS`: a disabled principal answers 403, and a token
  issued before the principal was signed out or last enabled answers 401.
  `disable_person`, `enable_person` and `sign_out_person` are what the
  API's routes call; the first two change the user-grant store and this
  record together.
- `identity_provider_admin.py`: the admin's three changes (`create_provider`,
  `update_provider`, `delete_provider`) with the checks the record's shape
  cannot make: the issuer is not the stack's own sign-in, the project is an
  active project of the organization, each surface is in its catalog, and a
  key endpoint answers with usable keys now. Each change writes its Audit
  row first and projects the organization's budget (a provider's spend
  limits ride it). A provider is deleted only once disabled.
- `provider_principals.py`: how a provider's person is named
  (`idp:{provider_id}:{sub}`): `principal_provider(principal)` and
  `provider_id_of(principal_id)`. Standard library only, so a worker that
  holds only a principal id can tell which provider vouched for it.
- `role_permissions.py`: the roles whose reach is an allowlist of API
  routes. A permission is a name and the routes it opens (`PERMISSIONS`); a
  role defined here (`ROLE_PERMISSIONS`: `limited`) calls only those routes.
  `extract_principal` asks `route_refusal` with the matched route on every
  request, so a route added to the API is closed to the role until a
  permission names it. `tests/unit/core/security/test_role_permissions.py`
  holds the table to the API's router.
- `keycloak_organizations.py`: the one place Motet calls Keycloak's Admin
  REST API about an organization's people: its members, the roles each holds
  (the organization's own `roles/<role>` groups), and giving or taking a
  role. It signs in as the people service account
  (`MOTET_KEYCLOAK_PEOPLE_CLIENT_ID`, `MOTET_KEYCLOAK_PEOPLE_CLIENT_SECRET`),
  which can see users and change their group membership and cannot create,
  edit or delete a user. `people_client()` is None without a secret; the
  People API then reads only. `platform_client()` is the platform workers'
  own account (`MOTET_KEYCLOAK_PLATFORM_CLIENT_SECRET`), which may manage
  users.
- `people_invitations.py`: the roles an invited person is to be given
  (`catalog.people_invitations`), kept from the invitation until the sweep
  gives them.
- `people_sweep.py`: the platform workers' pass over every organization's
  members (`imf.people.sweep`, every five minutes): invited people get the
  roles kept for them, managed members become
  unmanaged, so ending a membership cannot delete an account, and with
  `MOTET_PEOPLE_SWEEP_DROP_REMOVED` the memberships of removed people end.
  It lists at most 10,000 organizations; a realm with more raises the
  `people_sweep_truncated` alarm and the rest are not swept.
- `service_accounts.py`: Long-lived `sa_*` tokens, including OpenAI facade policy. Each has one scope that narrows what its roles allow (`scope_allows(scope, path, method)`): `deploy`, `api`, `cost` (the cost reads only) or `erase` (only deleting all of a person's data).
  The token is returned once; everything stored, listed and logged uses its
  reference `sah_…` (`token_ref`), which revokes but never authenticates.
  The record is `catalog.service_accounts` (`service_account_record.py`);
  Valkey holds a read-through copy, platform keys only
  (`motet:auth:service_account_row:{ref}` and the locator
  `motet:auth:service_account:{ref}` → tenant) that verify reads, filled
  from the record on a miss. Revocation is the record's
  `revoked_at`; `last_used_at` is a separate Valkey key.
- `vault_rekey.py`: every vault row sealed again under another master key, in
  one transaction (`status`, `check`, `apply`), and every sign-in ended
  (`sign-out`). The keys arrive on stdin. Run it with every process that holds
  the key stopped.
- `platform_seal.py`: `seal` / `open_sealed` — AES-256-GCM under an HKDF key
  from `MOTET_VAULT_MASTER_KEY`, one key per purpose, bound to a caller value
  (the principal). Keycloak refresh tokens are stored sealed. A value that
  does not open raises `SealedValueUnreadable` (a `SealError`); a missing
  master key raises a plain `SealError`. `/refresh` reports the first as
  `RecordUnreadable`. `purpose_key` is the same derived key for other uses
  (the vault record signature).
- `facade_policy.py`: Per-credential mode, model allowlist, and force_thinking for the OpenAI-compatible facade.
- `ratelimit.py`: Token bucket/Leaky bucket primitives and FastAPI dependencies.
  Per-principal windows plus a tenant-aggregate window (`check_tenant`) whose
  budget comes from the tenant compute-domain record (`requests_per_minute`;
  `0` disables). Redis-backed with in-memory fallback on Redis errors.
- `egress.py`: What the HTTP tools may fetch. `egress_destination` is the one check: the domain allow and deny lists, then the address rule (every address a host resolves to must be public, unless `MOTET_HTTP_TOOL_ALLOW_PRIVATE` is on). It answers the addresses it checked, which the tools connect to.
- `endpoint_urls.py`: The check every tenant-chosen endpoint passes (a
  provider key's `base_url`, a remote MCP server's URL): `https`, no
  credentials or fragment, no query unless the caller allows one (a
  remote MCP server's URL, whose parameter names must not read as a
  credential: ``query_credential_names``), every resolved address public
  (`endpoint_url_refusal`). `pinned_session` builds an `aiohttp` session
  whose resolver checks each answer at connect time and dials only the
  addresses it checked.
- `record_errors.py`: `RecordUnreadable`, what every store raises (and logs
  as `stored_record_unreadable`) for a record that is there but does not
  decrypt; the API answers it as 500 `record_unreadable`, never "not found".
  `VaultUnavailable`, what a vault read raises when it cannot reach the
  vault's store (Valkey, Postgres, or the API a seat resolves through):
  `retrieve_credential`, `VaultClient.get_credential` (after its retries)
  and the seat's `HttpVaultClient` raise it, and the API answers it as 503
  `unavailable`. None from a vault read means only a row that is absent,
  denied or expired, so no caller signs a user in again or writes over a
  row during an outage.
- `envelope_helper.py`: envelope encrypt/decrypt of bytes, and
  `envelope_decrypt_json`, the read path for a sealed JSON record: it
  decodes UTF-8 strictly and parses JSON, raises `RecordUnreadable` for a
  record that does not open (wrong key or AAD, a malformed envelope,
  plaintext that is not UTF-8 JSON) and lets a KEK outage raise as itself.
- `envelope_decode_helpers.py`: decodes command stream frames, `cmd:meta`
  envelopes and MCP stream messages; one that does not open raises
  `RecordUnreadable` (a KEK outage raises as itself), so no stream reader
  skips it.
- `encryption_service.py`: Tenant AES-256-GCM. A wrap records the fingerprint of
  the KEK that made it, and unwrap opens it with that version: the current key
  (`encryption:tenant:{tid}`) or a kept one (`encryption:tenant:{tid}:v{n}`,
  checked against the fingerprint the current row records). A process keeps a
  tenant's key row at most `MOTET_TENANT_KEY_CACHE_SECONDS` (3600).
  `derivation_key` gives the version search keys and workspace authorities
  derive from.
- `tenant_key_versions.py`: the key row (`KeyRow`: version, kept fingerprints,
  derivation version, a pending re-key) and its vault ids.
- `tenant_key_rotation.py`: `rotate_tenant_key`, run on a platform worker by
  `core.rotate_tenant_key` (`POST /api/v1/tenants/{tid}/key/rotate`,
  `motet tenants rotate-key`). Routine: a new current key, the old one kept.
  Emergency: also a new derivation version, the tenant's seats released and
  its search moved to the new key (`motet.core.retrieval.rekey`) before a seat
  starts; run after one whose re-key did not finish, it finishes that re-key
  and makes no key. The module's header gives the order of its steps.
  A KEK is minted only when the vault record has none, and stored only if
  still absent, so two processes never mint two. `wrap_key` / `unwrap_key`
  take an optional `aad`: a seat's shelf key is wrapped under
  `compute_shelf_key_aad` (tenant, seat identity, key id) and opens only
  under the same bytes.
- `encrypted_payload_store.py`: Memory/artifact Redis hashes. The AAD binds
  the key without its tenant prefix (`mem:{project}:{id}`, `art:{id}`). A
  stored record that does not open raises `RecordUnreadable`; a missing one
  is `KeyError`, another scope `PermissionError`. A store
  built without a client asks the Redis manager for one on every use, and the
  per-service store caches are dropped at a snapshot, so a seat claimed under
  a new identity never writes with the one its snapshot was cut with.
- `vault_service.py`: Credential store. Its record is Postgres
  (`vault_record.py`); Valkey holds a read-through copy at `{tid}:vault:…`
  or `motet:vault:…`. A store or delete writes the record, then bumps the
  row's generation and deletes the Valkey copy in one step, then publishes
  `vault.credential_changed`; a read fills Valkey from the record on a miss
  unless a writer moved the generation meanwhile, with a one-hour backstop
  TTL. A tenant KEK row whose tenant's Valkey answers that it sleeps is
  read from the record alone (no fill, no access count, no wake), so a
  tenant Valkey's own start can read its tenant's KEK; every other row of a
  sleeping tenant is read through its Valkey. A write whose invalidation fails after retries is reported failed. A caller with a tenant
  reads that tenant's rows (and the platform-shared ids in `motet`); a
  caller without one follows `motet:vault:locate:{id}` (filled from the
  record) to a tenant. List asks the record which rows exist.
- `vault_record.py`: the vault's rows in `vault.credentials`.
  `PostgresVaultRecord` for processes with `MOTET_VAULT_DATABASE_URL` (the
  API, the platform worker, vault-init); `ApiVaultRecord` for a process that
  holds the master key but no database URL, through
  `POST /api/v1/vault/record` signed with a master-key-derived key
  (`MOTET_VAULT_RECORD_URL`); only the API's internal listener
  (`motet/interfaces/internal_http.py`, port 8010, not published) serves
  it. A process with neither has no vault.
- `seat_vault_client.py`: `HttpVaultClient`, the vault client of a leased
  seat (lease mode), which holds no vault master key. It reads and writes
  the vault over the API's `/api/v1/vault/resolve`, `/store` and `/delete`
  with the seat's lease (`MOTET_VAULT_AUTH_TOKEN`,
  `MOTET_VAULT_RESOLVE_URL`). `get_vault_client`, the encryption service
  and the MCP vault integration pick it when the process runs in lease
  mode. `check_entry` asks the API to check a person's lockbox token entry
  (`POST /api/v1/vault/entry-check`); the answer carries no token.
  `describe_entry` asks what the person's Lockbox view shows for an entry
  (`POST /api/v1/vault/entry-describe`) and `remove_entry` has the entry
  their project uses removed (`POST /api/v1/vault/entry-remove`): a worker
  seat's, for the agent's own lockbox tools, and neither carries a value.
  `entry_reach` asks where an app's sign-in reaches
  (`POST /api/v1/vault/entry-reach`): account names and the install link,
  kept for 20 seconds, for the note an agent reads with the service's results.
  `entry_use` asks for the value of the running command's user's entry for
  a bundle seat's bundle (`POST /api/v1/vault/entry-use`): never cached,
  the state and the value only when it is connected, 403 as a
  `PermissionError` with the API's words.
- `vault_cache_observer.py`: on `vault.credential_changed` every process
  drops its in-process copy of the row (and a tenant's KEK cache, or the
  grant key ring). OAuth tokens are vault rows: a callback, refresh or
  revoke publishes the same event. `hears_vault_changes` tells the vault client whether
  it may keep a read in memory, asked before the read; in the API the first ask about
  a tenant with its own Valkey subscribes that tenant's channel, and its rows are kept
  once the subscription is confirmed. `on_events_missed` drops the copies of a tenant
  (or all) whose events the process may not have heard.
- `oauth_manager.py`: per-user OAuth for MCP servers. `oauth_config_for`
  reads where a sign-in goes from the `sign_in` block of the service's
  definition (`lockbox_services`), the rule the Lockbox's card and
  service list ask too. A remote MCP server's sign-in is the
  organization's definition `org_<server>`, which names its server; it
  signs in with that server's own sign-in record
  (`mcp_server:{server}:client`, which holds its client; PKCE,
  `resource`, the one callback, its token endpoint through the pinned
  connect), never the platform's client. A sign-in an organization's
  admin defined signs in with the organization's own client: PKCE, its
  own callback (`/api/v1/oauth/{entry}/callback`), the client secret read
  from the organization's lockbox only when a token, refresh or
  revocation request is sent. Every sign-in's state keeps the
  definition's stamp, the token address and the client id it started
  with, and its callback is refused (`SignInChanged`) when any of them
  changed meanwhile. Every sign-in is tied to the browser that started it
  (`binder_cookie_name`, `new_binder`: the state keeps the binder's
  hash) or confirmed by the person who started it (`confirmed_by`,
  `SignInNotConfirmed`, `SignInWrongPerson`); an organization's own
  sign-in returns to its organization's address
  (`organization_callback_url`) and is refused at any other. A refresh token is never sent to a token address
  other than the one its sign-in was made with. A status check
  refreshes a due token before it asks the provider. Tokens live only at
  `oauth:tokens:{server}:{tenant}:{project}:{principal}`. A seat's vault
  client (`HttpVaultClient.refresh_oauth`) asks the API to refresh a due
  token, since a seat reaches no token endpoint. A completed sign-in
  keeps the account its provider's token check names (`account`, its
  `email`) and a refresh carries it over.
- `connection_health.py`: the organization's index of connections and
  lockbox entries that need reconnecting
  (`{tenant}:connections:needs_reconnect`, one field per entry or server,
  project and person, with since when and why: `refresh_refused`,
  `validation_failed`, `check_failed`, `expired`; never a token).
- `lockbox.py`: the Lockbox, a person's entries. An entry is a credential
  agents and tools use for a person: a sign-in (the OAuth token row) or a
  token the person pasted (`lockbox:entry:{entry}:{tenant}:{project}:{principal}`).
  It is the person's across the organization (`_all` in place of the
  project, a name no project can have) or one project's own, and the
  project's own wins in that project. `Lockbox.use(entry, tenant, project,
  principal, consumer)` is the one reader for use: it answers the value, or
  `needs_connection`, `needs_reconnect`, `needs_consent`, `needs_scopes`
  (a bundle needs a scope the person's sign-in does not record: a skills
  bundle's credential's `scopes_needed`, or a tools bundle's
  `permissions.entries` mapping's), or
  `not_a_person` for a seat, a service principal and the platform; it reads only as the
  principal the work runs as, refreshes a due sign-in, and writes an audit
  row before it hands a value over. `describe` never returns the value,
  and `state` answers only whether a consumer could use the entry now (a
  seat asks the API, so a worker seat decides to prompt without a token).
  A worker is its caller before it starts an MCP server's seat
  (`motet.core.mcp.credentials`): a server that acts as each person
  (`vault_mcp_integration.person_entry`) gets that person's entry in its
  `spawn` and nothing in its place. Its reads run on worker
  threads, off the caller's event loop.
  `organization_entry` describes a person's entry for every project (for
  a view of a project that uses its own in its place). `held_services`
  answers, for the organization's admin, which services each person has an
  entry for and whether it needs reconnecting, from the vault's row ids
  (`tenant_credential_ids`) and the reconnect index alone: it reads no
  entry row, so it holds no value, last four, account or expiry. And
  `vault_mcp_integration.person_entry_servers(tenant)` names the servers an
  organization installed that ask for each entry: the only things a
  person is offered to allow.
  `VaultMCPIntegration.describe_environment` answers what a server's
  environment holds for a caller without a value: each variable `set` or
  missing (`not_connected`, `not_allowed`, `needs_reconnect`,
  `not_set_up`, `not_a_person`) and whose credential fills it. It asks a
  person's entry through `state` and `describe` and reads every other row
  by its metadata (`DistributedVaultService.readable_row`), so it is not a
  use. `POST /api/v1/vault/mcp/environment` and `motet vault mcp-env`
  answer with it.
  `save_token` checks a pasted token with its template's request (200
  stores it with the account it acts as and its expiry, 401 refuses it)
  and `remove` deletes an entry; both clear the reconnect mark and publish
  `mcp.auth_updated` / `mcp.auth_revoked`. A sign-in that is a project's
  own entry is consent for the server of the same id in that project
  unless a use record switches it off; everything else needs a record.
  `/api/v1/lockbox` is its API (a signed-in person only). `entry_services`
  names every service a person of an organization can have an entry for,
  and `remove_in_use` removes the entry a project uses. On a worker seat
  `describe` and `remove_in_use` ask the API under the running command's
  user grant; `save_token` and `remove` are refused there. `check` runs the template's
  request on a stored token: 200 records the account and expiry, 401 marks
  the entry `check_failed`, anything else changes nothing; with
  `min_interval_seconds` it runs once in that time whatever the outcome
  (the seat route's floor, `CHECK_FLOOR_SECONDS`). A use after the
  expiry answers `needs_reconnect`. The value is returned to no one: the
  vault API refuses `lockbox:entry:` ids on its JWT routes, and `/resolve`
  serves one only to a worker seat of the tenant, for its owner, under
  the call's user grant. A person's sign-in (`oauth:tokens:…`) is refused to a
  bundle seat's lease at `/resolve`, and to command and bundle code by
  `motet.vault` and the permission policy (`motet_sdk.vault_ids`), which
  hold the two id prefixes this module uses.
- `lockbox_templates.py`: the known services of the lockbox, from
  `config/lockbox_templates.yaml` (id, title, the kinds of entry accepted,
  help text, the check request, the expiry header, `sign_in`: how a person
  signs in, read by the OAuth manager, and `proxy`: where the service's
  entries may be used from a workspace). A check's address and
  a proxy part's hosts come only from a template. No template's id starts with
  `org_`, the organization's own id space.
- `lockbox_services.py`: the one reader of a service,
  `service_definition(entry, tenant_id)`: the platform's template, else
  the organization's own definition (an `org_` id, from the tenant's
  projected `catalog_services`), with its `source`, revision and, for a
  remote MCP server's sign-in, the server it belongs to (`mcp_server`).
  `remote_entry_id` names a remote server's sign-in (`org_<server>`),
  `remote_definition` writes it from the server's sign-in record (no
  client, no proxy part) and `next_revision` raises a definition's
  revision when its sign-in addresses, scopes, parameters, client id,
  proxy part or check change. `SignInService` is the form of a sign-in an
  organization's admin defines with the organization's own OAuth client
  (exact https addresses, scopes, parameters from `SIGN_IN_PARAMS`, the
  client id, and a token service's hosts and header);
  `sign_in_service_refusals` checks it, resolving every host and address,
  and `sign_in_definition_refusal` holds a stored one to what the form
  makes. `TokenService` is the form of a token service an
  organization's admin adds (exact hosts, at most five, `Authorization:
  Bearer` or a named header, `read` as GET and HEAD, an optional check on
  one of its hosts); `token_service_refusals` checks it, resolving each
  host, and `token_definition_refusal` holds a stored definition to what
  the form makes. A use, a schedule's approval or a sign-in given at an
  older revision of an organization's service needs the person again
  (`changed_since`, `REASON_SERVICE_CHANGED`).
  `proxy_parts` and `proxy_part` are where the platform reads a service's
  part, `scopes_on_offer` splits scopes into the ones a service's sign-in
  can ask for and the ones it cannot (where a sign-in is defined is its
  definition's `source`), and `own_server` is the MCP server a sign-in is
  consent for in its own project. `Narrowing` is the organization's four switches for
  a platform service or a token service of its own (not offered, read
  only, not for the agent's own code, not for skills), which `Lockbox.state` and `use` read for each use
  by the agent's own code, a schedule or a skills bundle.
  `parse_expiry` reads a provider's expiry into ISO UTC.
- `lockbox_org.py`: the organization's own entries. A tenant admin saves
  a token for the organization (`lockbox:org:{entry}:{tenant}:{project|_all}`,
  a tenant row owned by `_org`, which every raw vault route refuses), for
  every project or for one, from a service's definition, checked first.
  `OrganizationLockbox.use` hands its value to a server that acts as the
  organization (its use record, principal `_org`, must be on) or to work
  that runs as a service principal the entry is shared with, never to a
  person, and writes the audit row first (`owner=organization`).
  Replacing or removing an entry, or switching off such a server's use,
  records that server's seats-end moment. `server_keys` lists each
  server whose key is its own row (`mcp_server:{id}:key`) as an entry used
  by that one server, from the vault's row ids alone. A sign-in the
  organization's admin defined keeps its client secret beside the entries
  (`lockbox:org:{entry}:{tenant}:_client`, `save_sign_in_client`), which no
  listing, use, seat read or raw vault route reaches; only the API's OAuth
  manager reads it (`sign_in_client_secret`), and only for the client
  and token address it was kept for (`rebind_sign_in_client` keeps it
  for the ones a change names).
- `lockbox_shares.py`: shares, which service principals an organization's
  entry is used as (`{tenant}:lockbox:shares`, one field per entry, project
  and principal), made only for a name an installed bundle declares under
  `run_as` and held only for that bundle (forgotten at its uninstall); the
  calls no share allowed (`{tenant}:lockbox:org_refused`), the organization
  lockbox's "Needs you"; and when each entry's service-principal seats were
  last ended (`{tenant}:lockbox:org_seats_end`).
- `lockbox_uses.py`: use records, what a person allowed to use an entry
  (`{tenant}:lockbox:uses`, one field per entry, project, person and
  consumer such as `mcp:github`, with `allowed`, `on` and `since`). A use
  is allowed project by project; a record that is absent, switched off or
  unreadable is not consent. A consumer is an MCP server (`mcp_consumer`),
  a bundle (`bundle_consumer`, `bundle:{bundle}`: a tools bundle's code,
  or a skills bundle's scripts, whose record carries two levels, `access`
  and `asked`; `level_in_force` and `asks_again` judge them), or the
  agent's own code in a workspace: one chat (`conversation:{id}`), one of
  the person's own workspaces (`workspace:{id}`) or all their chats in
  the project (`conversations`). A use by the agent's own code carries an
  access level (`read` or `write`); `workspace_use` finds the one for a
  workspace (a chat's own record, else the default), and
  `forget_consumers` drops the records of chats and workspaces that are
  deleted. The Lockbox honours such a use only while the project's
  `agent_accounts` setting is on. A schedule is a consumer too
  (`schedule_consumer`, `schedule:{id}`): its record is its person's
  approval of that schedule, with a level and `target`, the digest of
  what the schedule ran when it was approved; `schedule_use` answers the
  level only for a fire of that target, and `lower_level` is the level a
  fire reads at. `approval_changed` says a record was given for
  something else than the schedule runs now: the fire is given nothing,
  the API lists the use as `stale`, and `Lockbox.set_use` switches it on
  or gives it a level only when the call says `approve_changed`
  (`ScheduleChanged` otherwise), read only unless it names a level.
- `lockbox_bundles.py`: which installed bundle may ask a person for an
  entry. The version the organization runs is a tools bundle whose manifest
  names the entry (`permissions.entries`) and whose `config/exec.yaml`
  declares the hosts its code reaches (`open` or no declaration reads
  nothing), or a skills bundle with a credential that names the entry,
  whose scripts never hold the value. `asking_bundle` answers one bundle
  and entry (its version, publisher, kind and hosts, a skills bundle's
  declared level, the scopes either kind needs, or the refusal) for the Lockbox's own judgement of a
  skills bundle, for `POST /api/v1/vault/entry-use` (a tools bundle only)
  and the Lockbox API's Allow; `bundles_asking` lists them per entry, and
  `lockbox.entry_askers` puts them after the installed servers that ask,
  for the person's Lockbox screens and the agent's list alike.
- `lockbox_revisions.py`: an entry's revision, a random id minted each
  time its secret is written and never derived from it. Whatever was
  started with the value (an MCP server that acts as a person) compares
  revisions to learn its copy is no longer the entry. It is kept in the
  entry's row and read there (`Lockbox.use`, `Lockbox.state`). The platform's
  idle pass reads it there too (`Lockbox.state`), to discard an MCP
  server seat whose record names a token since replaced.

### Implemented
- API key and JWT/JWKS validation with alg allowlist and leeway; cache TTL.
- In-memory and Redis-backed rate limiting.
- Dedicated auth-failure throttling for repeated invalid JWT/service-account
  attempts (429 past `MOTET_AUTH_FAILURE_LIMIT_PER_MINUTE`). A JWT whose
  signature, issuer and audience verify, that names a subject and has only
  expired, is 401 `token expired` and is not counted, so a client retrying
  it is never locked out. A seat lease (`sl_`) is not verified as a JWT
  and is not counted: its own routes authenticate it, and a JWT route
  refuses it with an uncounted 401. Device tokens go only to the device
  relay, never to the API.
- HTTP egress policies applied to tools: domain allow and deny lists, and public addresses only unless the stack allows private ones.
- Principal and tenant extraction from JWT (with configurable claim names) and optional dev headers.
- Fail-closed protection for insecure principal headers outside local/test environments.
- Service account tokens carry OpenAI facade policy (`facade_mode`, `allowed_models`,
 `force_thinking`, `agent_id`), surfaced on `Principal.claims` so the facade authorizes
 without re-verifying the token.

### OpenAI Facade Policy
Clients such as Cursor can only supply a base URL, an API key, and a model string, so facade
authorization is bound to the credential rather than to request headers.

- **Execution mode**: `passthrough`, `hosted_tools`, or `agent`. The bound mode is also the
 ceiling — a request may select a weaker mode but never escalate.
- **Model allowlist**: `provider/model`, `provider/*`, or `*` entries. Deny-by-default, so a
 credential without policy can call nothing.
- **Force thinking**: optional SA/config flag to enable Motet thinking for `CAP_REASONING`
 models when the client omits reasoning opt-in (common for Cursor BYOK).
- **Agent id**: optional SA/config default Motet agent for `agent` mode when the client
 omits `motet_agent_id` (e.g. `cursor.backend`).
- **Resolution**: `resolve_facade_policy(principal, cfg)` prefers service account claims and
 falls back to `MOTET_OPENAI_COMPAT_DEFAULT_*` / `MOTET_OPENAI_COMPAT_FORCE_THINKING*`
 configuration.

### Principal-Based Identity (Updated for Distributed Architecture)
- **Principal ID**: All distributed commands include `principal_id` for consistent identity tracking
- **Environment Configuration**:
 - `MOTET_JWT_SUB_CLAIM` (default: `sub`) - Maps to `principal_id` in distributed commands
 - `MOTET_JWT_ROLES_CLAIM` (default: `roles`) - Realm roles; only `motet-admin` is read from it (other roles come from the membership claim: the group `roles/<role>` of the organization the request acts in)
 - `MOTET_JWT_TENANT_CLAIMS` (default: `tenant_id,tid,org_id`) - Single-tenant claim names to accept
 - `MOTET_JWT_ORGANIZATION_CLAIM` (default: `organization`) - Keycloak's membership claim: every organization the person belongs to. A request names the one it acts in with `X-Motet-Organization` (403 `organization_not_member` when not listed, 400 `organization_required` when several and none named)
 - `MOTET_ALLOW_INSECURE_PRINCIPAL_HEADERS=false` - Dev mode header acceptance
- **Development Headers**: `X-Principal-Id`, `X-Tenant-Id`, `X-Roles`
- **Distributed Integration**: `extract_principal(cfg, request)` → `Principal` used in command context

### Planned
- RBAC expansion and OAuth/JWT integration paths; CORS policy validation.
- PII redaction pipeline expansion and configurable masking policies.

