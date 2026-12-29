# Authentication

How a request proves who is asking: a signed token from your identity provider, a service account's token for automation, or the sign-in flow the web apps and the CLI use. An application with its own sign-in is covered here too.

## JWT Authentication (Production)

JWT authentication provides cryptographically verified identity:

```http
Authorization: Bearer <jwt_token>
```

A token from the seeded Keycloak realm, decoded (the claims Motet reads, and a few others):

```json
{
  "iss": "http://localhost:8080/realms/motet",
  "sub": "8d1c6f3e-2b7a-4c1e-9a55-0f3e6d2a9b10",
  "aud": "motet-ai-stack",
  "exp": 1732147200,
  "organization": {"acme": {"groups": ["/roles/tenant-admin"]}},
  "orgs": ["/orgs/acme"],
  "groups": ["/orgs/acme", "/orgs/acme/prod"],
  "scope": "openid profile email organization",
  "email": "admin@acme.localhost",
  "preferred_username": "acme-admin"
}
```

How Motet maps the verified claims:

| Principal field | Read from |
|---|---|
| Principal id | The claim `MOTET_JWT_SUB_CLAIM` names (default `sub`) |
| Tenant | The first claim present among `MOTET_JWT_TENANT_CLAIMS` (default `tid,org,tenant,tenant_id,org_id,organization`), then the membership claim (`MOTET_JWT_ORGANIZATION_CLAIM`, default `organization`: every organization the person belongs to, the one `X-Motet-Organization` names), then the `orgs` group path. The membership claim is never read as one of `MOTET_JWT_TENANT_CLAIMS`. A Keycloak organization object (`{"acme": {...}}`) or a group path (`/orgs/acme`) becomes the slug `acme`. Any other claim that names more than one organization is refused (403) |
| Roles | The tenant's role groups in the membership claim: `{"<tenant>": {"groups": ["/roles/<role>"]}}` gives `<role>`. From the realm roles claim (`MOTET_JWT_ROLES_CLAIM`, default `roles`, else `role`) only `motet-admin`; any other realm role is listed under `ignored_roles` and grants nothing, and Keycloak's default realm roles (`offline_access`, `uma_authorization`, `default-roles-*`) are skipped. OAuth scopes are not roles |
| Project (`project_id`) | `X-Project-Id` when the request sends it, else the first claim present among `MOTET_JWT_PROJECT_CLAIMS` (default `project_id,project`), else the API's `MOTET_PROJECT_ID` (default `default`); it must be an active project of the tenant ([Choosing a project](./organizations-and-projects.md#choosing-a-project)) |

Keycloak puts realm roles under `realm_access.roles` unless a client mapper copies them into a top-level `roles` claim, and emits groups only through a group-membership mapper with full paths; the seeded realm has both on `motet-ai-stack` (`roles`, `groups`). `GET /api/v1/identity/me` shows what the API made of your token.

**Configuration**:
```bash
# JWKS URL (Keycloak, Auth0, etc.)
export MOTET_JWT_JWKS_URL=https://auth.example.com/.well-known/jwks.json

# JWT validation settings
export MOTET_JWT_JWKS_CACHE_TTL_SECONDS=300    # Cache JWKS for 5 minutes
export MOTET_JWT_ALG_ALLOWLIST=RS256,HS256     # Allowed algorithms
export MOTET_JWT_LEEWAY_SECONDS=0              # Clock skew tolerance
export MOTET_JWT_ISSUER=https://auth.example.com
export MOTET_JWT_AUDIENCE=motet-ai-stack

# Identity mapping (defaults shown)
export MOTET_JWT_SUB_CLAIM=sub
export MOTET_JWT_ROLES_CLAIM=roles
export MOTET_JWT_TENANT_CLAIMS=tid,org,tenant,tenant_id,org_id,organization
export MOTET_JWT_ORGANIZATION_CLAIM=organization
export MOTET_DEPLOYMENT_ENVIRONMENT=development
export MOTET_AUTH_FAILURE_LIMIT_PER_MINUTE=10
export MOTET_AUTH_FAILURE_WINDOW_SECONDS=60
export MOTET_SECURITY_HEADERS_ENABLED=true
```

**How it works**:

1. **Token Verification**: JWT signature verified using JWKS
2. **Claim Extraction**: Principal, tenant, roles extracted from verified claims
3. **Context Propagation**: Claims propagated to `MotetContext`
4. **Access Control**: Authorization based on verified claims

## Keycloak Integration

Keycloak is the recommended identity provider:

```bash
# Keycloak configuration
export MOTET_KEYCLOAK_CLIENT_ID=motet-client
export MOTET_KEYCLOAK_PUBLIC_URL=http://localhost:8080
export MOTET_JWT_JWKS_URL=http://localhost:8080/realms/motet/.well-known/jwks.json
export MOTET_JWT_ISSUER=http://localhost:8080/realms/motet
```

**Keycloak Setup**:

1. **Install Keycloak**: Use Docker Compose or standalone
2. **Create Realm**: Create "motet" realm
3. **Configure Client**: Create OAuth client
4. **Set Up Mappers**: Configure organization/tenant mappers
5. **Test Authentication**: Verify JWT issuance

These steps are for a stack you run yourself. What Keycloak itself can add there (user federation with LDAP or Active Directory, social login, multi-factor sign-in) is Keycloak's to configure; none of it is something an organization on the hosted service sets up.

## OAuth login flow (browser and web apps)

For web UIs (e.g. Chat Explorer), users sign in via OAuth and receive a JWT. The Auth API provides the endpoints:

1. **Start login**: Redirect the user to `GET /api/v1/auth/login`. Optionally pass `redirect_uri`, a path on the Motet server (e.g. `/chat`), so after login the user lands there. An absolute URL on the server's own origin is accepted and reduced to its path; any other origin is refused with `400` and code `invalid_redirect_uri`, so an app on its own origin cannot be the redirect target. Chat Explorer and Manage share one sign-in: their redirect picks the storage prefix `motet`. The server redirects to the identity provider (Keycloak) with PKCE and state.
2. **Callback**: After the user signs in, the IdP redirects to `GET /api/v1/auth/callback?code=...&state=...`. The server exchanges the code for tokens and returns an HTML page that passes the JWT to your frontend: it stores the tokens in `localStorage` as `<prefix>_jwt_token`, `<prefix>_access_token` and `<prefix>_id_token`, and a popup also posts them to its opener (`postMessage`, type `oauth_success`, with `storage_prefix`). The prefix is `storage_prefix`, else the prefix of the bundled UI `redirect_uri` lands on (none means Chat Explorer); a sign-in for another page stores no tokens in the browser. Your app reads the token and uses it for API calls. A sign-in for Chat Explorer or Manage also sets the refresh cookie (`motet_refresh`: HttpOnly, Secure, `SameSite=Strict`, sent only to `/api/v1/auth/refresh`); a sign-in for another page gets none. A callback whose `state` is unknown or has expired (a sign-in page left open past ten minutes) never uses its code: it redirects to `/api/v1/auth/login` with the original `redirect_uri`, so sign-in starts over and lands where it began.
3. **API calls**: Send `Authorization: Bearer <jwt_token>` on every request to protected endpoints (chat, conversations, artifacts, etc.).
4. **Refresh**: An expired access token answers `401` with `detail` `token expired` (and `WWW-Authenticate: Bearer error="invalid_token"`). Call `POST /api/v1/auth/refresh` once; it reads only the refresh cookie (a browser sends it by itself, same origin), never an access token. The answer carries new tokens and replaces the cookie; send the request again with the new token. Each refresh cookie works once: sending one that was already replaced (after a few seconds' grace) ends the sign-in, here and at the identity provider, so refresh from one place at a time. If the refresh fails, send the person to `/api/v1/auth/login` with `redirect_uri` set to where they were; do not send the old token again. An expired token is not counted as a failed sign-in attempt, but a token that does not verify is: after `MOTET_AUTH_FAILURE_LIMIT_PER_MINUTE` of them (default 10) from one address the same token answers `429`. Chat Explorer and Manage do all of this for every request through `installAuthSession` in `@motet/ui-common`.
5. **Logout**: Call `GET /api/v1/auth/logout` with a live access token (refresh first if it has expired) to end the server-side session and clear the refresh cookie. For IdP logout (single sign-out), use `GET /api/v1/auth/identity-provider-logout` with the same query params your IdP expects.

**Requirements**: JWT must be configured (`MOTET_JWT_JWKS_URL`, Keycloak client, etc.). Chat Explorer implements this flow; see its auth handling for a reference.

## CLI sign-in (`motet auth login`)

The CLI uses the same flow with a listener on `127.0.0.1` in place of a page:

1. The CLI picks a random secret (the verifier), listens on `127.0.0.1` on a random port, and calls `GET /api/v1/auth/login` with `cli_port` (1024–65535) and `cli_code_challenge` (the verifier's SHA-256, base64url without padding, 43 characters). Both go together; half of them, or a malformed challenge, is `400`.
2. After sign-in, the callback writes no token into a page, the browser's storage or a URL. It keeps the token and the CLI's refresh handle under a one-time code (single use, two minutes, bound to the challenge) and answers `303` to `http://127.0.0.1:<cli_port>/callback?code=<code>`. The target is always `127.0.0.1` on that port; `redirect_uri` stays same-origin.
3. The CLI's listener receives the code and calls `POST /api/v1/auth/cli-token` with `code` and `code_verifier`. The first attempt spends the code; only the matching verifier returns the token and the refresh handle. The listener's page removes the code from the address bar.
4. To renew, the CLI sends `POST /api/v1/auth/refresh` with `{"refresh_handle": "<handle>"}` and keeps the `refresh_handle` the answer returns; the one it sent stops working.

A code that leaks (browser history, another program on the port) is useless without the verifier, which never leaves the CLI process except in that request body.

### Without a browser (`motet auth login --device`)

On a machine without a browser (SSH, a coding agent), the person signs in on another device:

1. The CLI picks a random secret (the verifier) and calls `POST /api/v1/auth/device` with `code_challenge` (the verifier's SHA-256, base64url without padding, 43 characters). The answer has the `user_code`, the page to enter it at (`verification_uri`), a `device_code`, the polling `interval` and `expires_in` (both in seconds).
2. The person opens the page on any device, enters the code and signs in.
3. The CLI calls `POST /api/v1/auth/device/token` with `device_code` and `code_verifier` every `interval` seconds. Until the person has finished, the answer is `400` with `{"error": "authorization_pending"}`, or `slow_down` (wait 5 seconds longer between polls). Any other `error` ends the sign-in: start again. Once they have, the answer is the `access_token` and the `refresh_handle`.

Neither call needs authentication. A `device_code` that leaks is useless without the verifier.

## Auth and OAuth API endpoints

| Endpoint | Purpose |
|----------|---------|
| `GET /api/v1/auth/login` | Start OAuth login (redirects to IdP). Query: `redirect_uri` (a same-origin path; other origins are `400 invalid_redirect_uri`), `storage_prefix`, and `prompt` (all optional). `motet` also sends `cli_port` and `cli_code_challenge` (below). |
| `POST /api/v1/auth/cli-token` | Redeem a `motet` sign-in code. Body: `code`, `code_verifier`. Returns `access_token` and `refresh_handle`. |
| `POST /api/v1/auth/device` | Start a sign-in for a machine without a browser. Body: `code_challenge`. Returns `device_code`, `user_code`, `verification_uri`, `interval` and `expires_in`. |
| `POST /api/v1/auth/device/token` | Poll that sign-in. Body: `device_code`, `code_verifier`. Returns `access_token` and `refresh_handle` once the person has signed in. |
| `GET /api/v1/auth/callback` | OAuth callback (IdP redirects here with `code` and `state`). Returns HTML that delivers JWT to the client; an unknown or expired `state` redirects to `/api/v1/auth/login` with the original `redirect_uri`. |
| `POST /api/v1/auth/refresh` | Renew a sign-in. A browser sends its `motet_refresh` cookie; the CLI sends `{"refresh_handle": ...}`. No access token is read. Returns new tokens and replaces the handle (the CLI's as `refresh_handle`). A handle already replaced ends the sign-in. |
| `GET /api/v1/auth/logout` | Log out with a live access token: ends the sign-in's server-side sessions and clears the refresh cookie. |
| `GET /api/v1/auth/identity-provider-logout` | Initiate IdP logout (single sign-out). |
| `/api/v1/oauth/*` | The sign-in flow for **MCP tools** (a tool needs to call a third-party API as the user). Not used for user login. |
| `/api/v1/lockbox/*` | The signed-in person's lockbox: list, show and remove their entries, save a token, allow a tool to use an entry. A person only; no value is returned. The lockbox is a person's own entries (the accounts they signed in to and the tokens they pasted, each with where it is used and what may use it, its value never returned); the vault is the raw store beneath it, an organization's and the platform's rows by id. |

For programmatic or script access, use **JWT** (from your IdP) or a **service account** token instead of the login flow. Both go in the same header: `Authorization: Bearer <token>`.

## Your application's own sign-in

An application that puts a Motet agent in its own product keeps its own sign-in (Auth0, Clerk, Firebase, Cognito, or tokens it signs itself). The organization's admin adds that sign-in as an **identity provider**, and each of the application's users then calls Motet with the token they already hold. Motet verifies it with the provider's keys; it mints nothing and stores no session.

```bash
motet identity-providers add portal \
  --issuer https://login.acme.example \
  --audience acme-portal \
  --project support \
  --surface partner_portal \
  --origin https://portal.acme.example \
  --daily-limit-usd 50
```

With no `--jwks-url`, the key endpoint is read from `{issuer}/.well-known/openid-configuration`. An application with no identity provider of its own signs a short token per user and adds its public key instead (`--public-key-file`, a JWK or JWKS; never a private key).

A request then carries the user's token and names the organization:

```bash
USER_TOKEN='<the token your application signed for this user>'
curl -H "Authorization: Bearer $USER_TOKEN" -H "X-Motet-Organization: acme" $MOTET_API_URL/api/v1/identity/me
```

| Field | Rule |
|-------|------|
| `provider_id` | 1 to 40 characters of `a-z`, `0-9` and `-`; at most 10 providers per organization |
| `issuer` | The token's `iss`, compared exactly; one provider per issuer |
| `audiences`, `audience_claim` | 1 to 5 audiences, one of which the token must carry in `aud` (or `azp` / `client_id`) |
| `jwks_url` or `public_keys` | An `https` key endpoint at a public address, or 1 to 5 public JWKs (RSA of 2,048 bits or more, P-256, Ed25519) |
| `project_id` | The one project its people work in |
| `surfaces` | 1 to 5 surfaces from the organization's catalog; a turn that names none gets the first |
| `origins` | Up to 10 browser origins the application runs on (`https`, or `http://localhost`; no wildcard) |
| `max_token_seconds` | The longest token lifetime accepted: 60 to 86,400, 3,600 when not given |
| `name_claim` | The claim shown as the person's name (`name` when not given; `none` keeps no name) |
| `daily_limit_usd`, `monthly_limit_usd` | What all its people may spend together; 0 or absent is no limit |

**The token.** RS256 or PS256, ES256 or EdDSA, with `exp`, `iat` and `sub`; the subject is 1 to 128 characters of letters, digits and `._@+|=:~-`. Shared-secret (HS256) tokens, opaque tokens and tokens with no audience are refused. A token that has only expired answers 401 `token expired`; the application gets a new one from its own sign-in and tries again. Prefer the ID token to an access token that is also valid at your own API.

**The person.** Each user is a person of the organization, `idp:{provider_id}:{sub}`, with their own conversations, memory, files, connected accounts, spend counter and audit trail. They hold the role `limited`:

- They chat on the provider's surfaces, in its one project, with the agents allowed there, and reach their own conversations, tasks, files, approvals, connected accounts, workspaces, previews, memory and the schedules an agent made for them.
- Every other route answers 403 `access_denied`: they run no tool, command or workflow directly, choose no model (`overrides` on a turn is 400), and read none of the organization's lists.
- Everyone from one provider has the same access. No role is read from the token, and none of them is an admin.

**The browser.** A page on one of the provider's `origins` calls the API directly with the user's token in `Authorization`; requests from any other origin with that provider's token are refused (403), and a call with no `Origin` (your backend) passes. Cross-origin answers never allow credentials.

**Stopping access.** `motet identity-providers disable portal` stops every token of the provider within 5 seconds; a provider is deleted only once disabled. One person is stopped by disabling their principal ([User grants](./identity-and-authorization.md#user-grants), `motet grants disable idp:portal:<sub>`): new commands are refused at once, and within 5 seconds every request with a token of theirs answers `403`, whatever the token's expiry. Enabling them again lets in only tokens issued after that moment. To revoke the tokens a person holds without stopping the person (a lost device, a token that leaked), sign them out: `motet grants sign-out idp:portal:<sub>`. A token issued before the sign-out answers `401` with `detail` `token revoked`, and your app fetches a new one from your sign-in. A stream that is already open stays open until its connection ends. When a provider's key endpoint cannot be reached, the keys last read serve for up to 1 hour.

## Service Accounts

Service accounts provide long-lived tokens for automation:

```http
GET /api/v1/conversations HTTP/1.1
Authorization: Bearer sa_<service_account_key>
```

The `sa_` prefix is what tells the API it is a service account token. `X-API-Key` does not take a service account token: that header is only for the single static key described under [Hybrid Authentication Mode](#hybrid-authentication-mode).

A service account carries a principal ID (prefixed `sa_`), a tenant ID, roles,
scopes, and a TTL, so requests made with its key are subject to the same
tenant isolation and role checks as a human principal.

**Who may create, list and revoke them.** The service-account API and CLI need
an admin:

| Caller | Tenants | Roles it may grant |
|---|---|---|
| Platform admin (`motet-admin` in `operator`) | Any tenant | Any role; `motet-admin` only on an account of the `operator` tenant |
| Tenant admin (`tenant-admin`) | Its own tenant only | Only roles it holds |
| Anyone else | None: 403 | None |

**What a token reaches.** Every account has one scope, chosen when it is created (`--scope`), which narrows what its roles allow:

| Scope | Reaches | For |
|---|---|---|
| `deploy` (the default) | The deploy routes and `/api/v1/identity/me` | `motet deploy` in CI |
| `api` | Every route its roles allow, chat and the OpenAI-compatible API included | An automation that acts as a member |
| `cost` | The cost reads (`GET` under `/api/v1/cost`) and `/api/v1/identity/me` | An app's backend reading what each of its users cost ([Each user's data](./each-users-data.md)) |
| `erase` | `POST /api/v1/privacy/people/{id}/delete-all` and `/api/v1/identity/me` | An app's backend erasing a user who closed their account. Needs `--roles tenant-admin` |

A call outside the scope answers `403` and names the scope. A scope grants nothing by itself: an `erase` account without `tenant-admin` is refused at creation (`400`).

Nobody grants a reserved name (`admin`, `operator`, `motet_admin`). A tenant
admin sees and can revoke every service account in its tenant, whoever
created it. Omit roles for an account that acts as an ordinary member of its
tenant.

**Creating Service Accounts** (runtime code, for an operator script with direct access to the store; `ServiceAccountManager` does not check who is calling, so only the API applies the rules above; bundle code does not create service accounts):
```python
from motet.core.security.service_accounts import ServiceAccountManager
from motet.core.distributed.redis_manager import get_sync_redis_client

# Create service account
redis_client = get_sync_redis_client("service_accounts")
sa_manager = ServiceAccountManager(redis_client)

token = sa_manager.create_service_account(
    name="automation-bot",
    tenant_id="tenant-001",
    project_id="default",  # the project the account works in
    roles=["ci"],
    created_by="user@example.com",
    scope="api",        # every route its roles allow; "deploy" (the default), "cost" and "erase" reach less
    expires_days=365,   # 90 by default, 365 at most
)

# Returns token string (format: sa_*)
# Example: "sa_20251126_abc123xyz_automation-bot"
```

**Service Account Management**:
```bash
# Create via CLI (signed in as a tenant admin of tenant-001 that holds `ci`)
motet service-account create \
    --name automation-bot \
    --tenant tenant-001 \
    --project default \
    --roles ci \
    --scope api \
    --expires-days 365 \
    --store

# Create a token scoped for the OpenAI-compatible API (deny-by-default models)
motet service-account create \
    --name cursor-desktop \
    --scope api \
    --tenant tenant-001 \
    --project default \
    --facade-mode passthrough \
    --allowed-models openai/gpt-6-luna

# List service accounts (your tenant's; a platform admin sees every tenant's)
motet service-account list

# List filtered by tenant/project
motet service-account list --tenant tenant-001 --project default

# Revoke by the reference shown in `list` (sah_...), or by the token itself
motet service-account revoke sah_51e4ed78638dd0bc080603dc47f3607a
```

The token (`sa_...`) is shown once, when it is created. Listings, logs and
the API's `id` field show its reference (`sah_...`), which identifies the
token and cannot be used to sign in.

## Hybrid Authentication Mode

Motet supports both JWT and header-based authentication:

```bash
# Production: JWT only
export MOTET_JWT_JWKS_URL=https://auth.example.com/.well-known/jwks.json
export MOTET_ALLOW_INSECURE_PRINCIPAL_HEADERS=false  # Default

# Development: Headers allowed
export MOTET_ALLOW_INSECURE_PRINCIPAL_HEADERS=true
```

**Authentication priority**, in the order `extract_principal` actually tries them:

1. **`Authorization: Bearer sa_...`** — a service account token, verified against
   the service account store. The `sa_` prefix is what distinguishes it.
2. **`Authorization: Bearer <jwt>`** — any other bearer token is treated as a JWT
   and its signature is verified.
3. **`X-API-Key`** — when a static key is configured (`MOTET_API_KEY`) and the header
   matches it, the request authenticates as the synthetic principal `api_key` in the
   `operator` tenant, with no roles. A service account token here is not
   recognized.
4. **`X-Principal-Id` / `X-Tenant-Id`** — only when
   `MOTET_ALLOW_INSECURE_PRINCIPAL_HEADERS` is on.
5. **Reject** — no principal, so the endpoint returns 401.

Two behaviors matter more than the order:

**A failed JWT does not fall through.** If JWT verification is configured and the
presented token does not verify, extraction stops and returns no principal — it
does not continue on to the API key or the header path. Without that, presenting
a deliberately invalid token would be a way to downgrade to whatever weaker
method is still enabled.

**A principal without a tenant is rejected**, unless insecure headers are on.
That closes the gap where an identity with no tenant would other­wise land on
default context and read a different key namespace than it wrote.

## The insecure-header flag fails closed

`MOTET_ALLOW_INSECURE_PRINCIPAL_HEADERS=true` is not merely discouraged outside
development — it **refuses to boot**. `validate_insecure_principal_header_policy`
runs once at startup and raises when the flag is on outside a local or test
environment:

```
RuntimeError: MOTET_ALLOW_INSECURE_PRINCIPAL_HEADERS is only allowed in
local/test environments unless MOTET_ALLOW_INSECURE_PRINCIPAL_HEADERS_IN_NON_DEV=true
```

So the item in the [production checklist](./secure-your-stack.md#production-checklist) is a belt-and-braces check rather than the only thing
standing between you and header-spoofable auth in production. Environment is read
from `MOTET_DEPLOYMENT_ENVIRONMENT`. The escape hatch,
`MOTET_ALLOW_INSECURE_PRINCIPAL_HEADERS_IN_NON_DEV=true`, exists for staging
environments that are not marked local; it logs a warning every time it is used,
and it should not be set in production.

Two more protections apply at the HTTP boundary, both on by default:

**Failed authentication is rate limited.** After 10 failures in 60 seconds the
response becomes `429` with a `Retry-After` header instead of `401`. The counter
is keyed on auth type, client IP, and a hash of the presented token, so one
client hammering a bad token cannot lock out a different client or a different
token from the same address. Tune with `MOTET_AUTH_FAILURE_LIMIT_PER_MINUTE` and
`MOTET_AUTH_FAILURE_WINDOW_SECONDS`.

**Security headers are sent by default.** `MOTET_SECURITY_HEADERS_ENABLED`
defaults to true and adds CSP plus the baseline set to browser and API responses.
