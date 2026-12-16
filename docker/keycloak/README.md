# Keycloak 26.8 + Organizations Bootstrap

This directory contains a thin wrapper around the official Keycloak 26.8.2 image.
It pre-loads the **motet** realm (clients, roles, basic users) and starts
Keycloak with the **Organizations** feature enabled so that each tenant
can be modeled as a first-class organization instead of ad-hoc groups.

Highlights:

- Realm `motet` with default admin/user accounts
- Organizations feature enabled via `--features organization`
- Sign-in pages in the look of Chat Explorer and Manage: the login theme
  `motet` (`themes/motet/login/`, Keycloak's `keycloak.v2` theme plus
  `resources/css/motet.css` and the wordmark). The image copies `themes/` to
  `/opt/keycloak/themes`, the realm import sets `loginTheme`, and
  `bootstrap_orgs.py` sets it on a realm that already exists. The pages are
  dark, the apps' default
- Token times stated, not Keycloak's defaults: a 5-minute access token, a
  sign-in that ends after 30 minutes without a refresh or 10 hours in all
  (`accessTokenLifespan`, `ssoSessionIdleTimeout`, `ssoSessionMaxLifespan`),
  and Keycloak's refresh-token rotation off (Motet rotates its own refresh
  handle). The realm import sets them on a new realm and `bootstrap_orgs.py`
  (`REALM_TOKEN_TIMES`) on one that already exists
- Client `motet-ai-stack` (public PKCE) ready for demo chat / CLI, with
  device authorization on for `motet auth login --device` (set on an existing
  realm by `bootstrap_orgs.py`, `ensure_device_grant`)
- Also includes the `orgs` / `org_hierarchy` scopes for group-based claims
  (useful for environment-level segmentation under each org)
- Adds an `organization` scope whose claim maps each of the person's
  organization aliases to that organization's own group paths
  (`{"acme": {"groups": ["/roles/tenant-admin"]}, "demo-org": {"groups": []}}`,
  no ids or attributes, so tokens stay small). Sign-in asks for
  `organization:*`, every membership; Motet names organizations from its own
  tenant catalog

## Bootstrapping Organizations

1. Start the stack: `docker-compose -f docker-compose.distributed.yml up keycloak`
2. Sign in to the admin console at `http://localhost:8080/admin` (`admin/admin`)
3. Create organizations under the **Organizations** nav:
   - `acme` → add environments (e.g., `prod`, `dev`)
   - `operator` (the organization staff sign in to; assign platform admins here)
   - `platform` (the platform's own state and system work; no members)
4. Assign users to the appropriate organization/environment
5. Tokens now include the `organization` claim which Motet maps to `tenant_id`

The `/orgs/<tenant>/<env>` group hierarchy remains for fallback and for
scopes that still expect groups.

### Automation via bootstrap script

Instead of clicking through the admin console you can run the helper script,
which shells into the Keycloak container and issues the appropriate `kcadm.sh`
calls:

```bash
python docker/keycloak/bootstrap_orgs.py
# customize realm / compose file / org definitions
python docker/keycloak/bootstrap_orgs.py \
    --compose-file docker-compose.distributed.yml \
    --realm motet \
    --org acme:"Acme":"Sample product tenant" \
    --org operator:"Motet Operator":"The organization staff sign in to" \
    --org platform:"Motet Platform":"The platform's own state and system work; no people"
```

The helper prefers the Organizations REST API: it creates/updates real
organizations (setting the `displayName` / `description` attributes) and then
mirrors the same slug under the `/orgs/<tenant>` group hierarchy so the
existing `org_hierarchy` and `orgs` token mappers keep working. If the
feature is disabled in a build, it falls back to group creation only.
It also turns on the realm-level toggle `organizationsEnabled=true` (required in
addition to starting Keycloak with the `organization` feature).
It also ensures the dedicated `organization` client scope (with the
`oidc-organization-membership-mapper`) exists and is attached to both the realm
defaults and the `motet-ai-stack` client so OAuth flows always request the
canonical tenant claim.

By default, the script also assigns the seeded demo users to the corresponding
organizations:

- `demo@acme.localhost` → `acme`
- `admin@acme.localhost` → `acme`
- `root@motet.localhost` → `operator` only: `motet-admin` applies only in the
  `operator` tenant, and a platform admin acts for another tenant by naming it

`platform` has no members. Each run removes any member it finds in the
`platform` organization.

### Roles per organization

A person holds role `R` in organization `O` through `O`'s own group
`roles/R` (for example `roles/tenant-admin` inside the organization `acme`).
These are organization groups, which only the organization's members can
join. The organization-group mapper on the `organization` client scope names
them in the token under the organization
(`"organization": {"acme": {"groups": ["/roles/tenant-admin"]}}`), and Motet
keeps the roles of the organization the request acts in. An admin of one
organization is a plain member of another. To make someone an organization's
admin, open the organization in the admin console (Organizations), then its
Groups tab, and add them to `roles/tenant-admin`.

The helper moves any realm group `/orgs/O/roles/R` into `O`'s own group and
deletes it on each run.

The `roles` claim (realm roles) carries only the platform role,
`motet-admin`, which applies only in `operator`. Any other realm role grants
nothing. The script seeds `admin@acme.localhost` as acme's `tenant-admin` and
retires the realm role `tenant-admin`: a holder who belongs to one
organization is put in its `tenant-admin` group, a holder of several is
reported for an operator to place, and the realm role is deleted.

The script is idempotent and safe to run multiple times. It reads the admin
credentials from `KEYCLOAK_ADMIN` / `KEYCLOAK_ADMIN_PASSWORD` (falling back to
`admin/admin`).

Build locally:

```bash
docker build -t motet-keycloak:dev docker/keycloak
```

Runtime command (configured automatically by docker-compose):

```
kc.sh start-dev --import-realm --features organization,scripts --http-enabled=true --hostname-strict=false
```

On first boot the realm import seeds the base configuration. Additional
organization bootstrap (creating sample orgs, assigning members) is handled by
the companion `keycloak-bootstrap` service that runs `kcadm.sh` against this
server once it becomes healthy.

## Local dev: faster “healthy” in Compose

Keycloak still needs a full JVM + Quarkus boot (often **1–3 minutes** on Docker
Desktop, especially first run or after a fresh volume). To reduce how long
Compose waits before marking the service **healthy**:

- The distributed and test compose files use **`GET /health/ready` on port
  8080** (with **`KC_HTTP_MANAGEMENT_HEALTH_ENABLED=false`**) instead of
  **`kcadm.sh`**, so the probe tracks process readiness rather than admin-CLI
  readiness.
- **`JAVA_OPTS_APPEND=-XX:TieredStopAtLevel=1`** speeds JIT warmup a bit in dev.
- **`interval: 10s`** notices success sooner than a 30s poll.

Other levers (not in compose): reuse the **`keycloak_data`** volume so later
starts skip heavy first-import work; give the VM more CPU/RAM; try **OrbStack**
/ **Colima** if Docker Desktop is slow.

## The people service account

Given a secret (`--people-client-secret`, or `MOTET_KEYCLOAK_PEOPLE_CLIENT_SECRET`
in the bootstrap's environment), the helper ensures the client `motet-people`:
a confidential client with only a service account, which Motet's API uses to
read an organization's members and give or take roles. It gets the
`kc-admin-api` scope, the realm-management role `manage-organizations`, and one
fine-grained admin permission on Users (`view` and `manage-group-membership`;
the helper turns on the realm's admin permissions for it). It cannot create,
edit or delete a user or reset a password.

The API needs the same secret in `MOTET_KEYCLOAK_PEOPLE_CLIENT_SECRET`. The
local compose file sets a development value for both. Without a secret the
helper skips the account and Motet's People API reads only.

## Invitations: mail and the landing page

Motet invites people through Keycloak, which mails each a single-use link.
The helper sets the two things that needs when given them:

- **Mail.** `--smtp-host` with `--smtp-port`, `--smtp-from`, and optionally
  `--smtp-user`, `--smtp-password`, `--smtp-starttls`, `--smtp-ssl` (defaults:
  `MOTET_SMTP_HOST`, `_PORT`, `_FROM`, `_USER`, `_PASSWORD`,
  `_STARTTLS`, `_SSL`) become the realm's mail server. Without a host the
  realm's mail is left as it is.
- **The landing page.** `--app-url` (default `MOTET_KEYCLOAK_APP_URL`) creates
  the client `motet-welcome`: public, one redirect URI, home URL
  `<app-url>/chat/`. Keycloak sends a person who accepts an
  invitation to the home URL of the client the invitation names, and refuses
  a client with several redirect URIs, which `motet-ai-stack` has. Nothing
  signs in through `motet-welcome`.

The local compose stack sets both: mail goes to its `mail` service (a mail
catcher; read it at `http://localhost:8025`) and accepted invitations land on
`http://localhost:8000/chat/`.

## The platform workers' service account

Given a second secret (`--platform-client-secret`, or
`MOTET_KEYCLOAK_PLATFORM_CLIENT_SECRET` in the bootstrap's environment), the
helper ensures the client `motet-platform`, which the platform workers'
people sweep signs in with. It holds the realm-management roles
`manage-organizations` and `manage-users`: the sweep changes a member's type
and can end memberships, and both need the right to manage users. Only the
platform workers are given this secret; the API never is.

It holds those rights as roles, not as fine-grained permissions. Keycloak
enforces a fine-grained permission on a scope against every account, so a
`manage` permission for this account would refuse the API account's narrower
`manage-group-membership`.

### What the sweep does

Every five minutes the platform workers go through each organization:

- **Managed members become unmanaged.** Someone who registered through an
  invitation is a managed member, and Keycloak deletes a managed member's
  account when their membership ends.
- **Removed people stay members** by default. When an admin removes a person,
  Motet's API takes their roles and puts them in the organization's `removed`
  group; Motet treats that membership as none, the group is the list of who
  was removed, and restoring someone is one call. With
  `MOTET_PEOPLE_SWEEP_DROP_REMOVED=true` on the platform workers, the sweep
  also takes them out of the organization and its `/orgs/<org>` group. Their
  account and their other organizations stay; restoring them then means
  adding them to the organization again.

This helper does none of that: it runs only when a stack starts or is
deployed.

## Version and features

Every stack runs the same Keycloak release with the same features:
`organization` and `scripts`. The release is named in `Dockerfile`,
`bootstrap.Dockerfile` (`KEYCLOAK_VERSION`, the `kcadm.sh` the bootstrap
uses), both compose files and the image build tooling; a unit test holds
them together.

Do not start Keycloak with the `preview` feature set. It turns on
parameterized scopes, under which the `organization:*` login scope yields a
token with no `organization` claim, and Motet refuses a token that names no
organization.

A client that calls the Admin REST API needs the `kc-admin-api` client
scope; without it Keycloak answers 401 whatever roles the caller holds.
`admin-cli`, which `kcadm.sh` signs in through, has it.

Keycloak upgrades its own database at start: a newer release started on an
existing `keycloak` database or `keycloak_data` volume migrates it in place.
