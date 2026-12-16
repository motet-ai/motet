# Organizations, projects and admin roles

An organization (a tenant, in the API) holds projects, and two roles carry authority over them. This page covers how a request names its organization and project, the catalog of both, and what each admin role may do.

## HTTP API tenant fields

The HTTP API is the tenant security boundary. Workers trust the `tenant_id` stamped on the command, so a request body or query `tenant_id` is a **name**, not permission.

1. Identity comes from the authenticated principal, not the body or query.
2. A request `tenant_id`, `project_id`, or `conversation_id` does not grant access.
3. Naming another tenant returns **403** unless the caller has global tenant scope. The API does not silently substitute the caller's tenant.

Omitted `tenant_id` means the caller's tenant only (including list endpoints). This applies to schedules, service accounts, deploy and skills catalogs, cost, vault, and workspaces. For a platform admin, an omitted `tenant_id` on the service-account list means every tenant. Inside a tenant, a schedule is its creator's: a member sees and changes its own, a tenant admin every schedule in the tenant; another member's answers 404. The OAuth popup never carries a credential in its URL: the page mints a one-time ticket (`POST /api/v1/oauth/{provider}/popup-ticket`, with the SHA-256 of a random verifier it keeps) and opens the popup with it; the popup's page asks the page that opened it for the verifier and starts the sign-in with both (`POST /api/v1/oauth/{provider}/popup-start`), so a ticket link opened anywhere else starts nothing; the popup's `tenant_id` query parameter is insecure-header simulation only and cannot override a real JWT.

## Tenant and project catalog

A **project** is a unit inside an organization (tenant) that keeps its own data apart: memory, conversations, MCP sign-ins, bundle state and workflow checkpoints are all keyed by `project_id`. A person's lockbox entry (a sign-in to an MCP server, or a token they paste) serves every project of the organization unless they make it for one project, and a tool is allowed to use it one project at a time. Every tenant has the project `default`; a tenant admin can create more. Code, configuration and compute are the tenant's: every project in a tenant runs the same bundle versions, budgets and provider keys. Use separate tenants for separate environments (`acme-dev`, `acme`).

Motet keeps a **catalog** of which tenants and projects exist. It decides which projects a request may work in, and feeds Manage's organization and project selectors, Chat Explorer's project picker and admin tooling.

| Concern | Source |
|---------|--------|
| Who is calling (identity) | JWT / service account / headers |
| Which organization a request acts in | `X-Motet-Organization`, among the organizations the token lists; not needed with one |
| Which project a request works in | `X-Project-Id`, else the token's project claim, else `default` — checked against the catalog |
| Which tenants and projects appear in ops UI | Catalog API (`/api/v1/tenants`) |

### Choosing an organization

One sign-in serves every organization a person belongs to: the token lists them all. Send `X-Motet-Organization` to say which one a request acts in:

```bash
export MOTET_JWT_TOKEN=$(motet auth token)
curl -H "Authorization: Bearer $MOTET_JWT_TOKEN" $MOTET_API_URL/api/v1/identity/organizations
curl -H "Authorization: Bearer $MOTET_JWT_TOKEN" -H "X-Motet-Organization: acme" $MOTET_API_URL/api/v1/identity/me
```

- `GET /api/v1/identity/organizations` lists your organizations (id and display name) and needs no header.
- With one organization the header is optional. With several, a request that names none answers **400** `organization_required`; nothing picks one for you.
- An organization the token does not list answers **403** `organization_not_member`. The header chooses among your memberships; it never adds one.
- Your roles are your roles in the organization named (see [Admin roles](#admin-roles)).
- A service account or API key belongs to one organization: naming another is **403** `organization_not_member`.
- Sign-in, `/api/v1/auth/refresh` and `/api/v1/auth/logout` act on the sign-in itself and need no header.

### Choosing a project

Send `X-Project-Id` to work in a project:

```bash
curl -H "Authorization: Bearer $MOTET_JWT_TOKEN" -H "X-Project-Id: research" $MOTET_API_URL/api/v1/conversations
```

- Without the header, the request works in the token's project claim (the first of `MOTET_JWT_PROJECT_CLAIMS`, default `project_id,project`), else in `MOTET_PROJECT_ID` (`default`).
- The project must exist and be active in the caller's tenant. An unknown project, a disabled one and another tenant's all answer **404** with code `project_not_found`.
- Credentials are checked first: a request with no or bad credentials is **401** whatever project it names.
- Routes that act on the organization or the platform rather than inside a project do not read `X-Project-Id`: sign-in and identity, the tenant catalog, seats and other compute, bundle secrets, skills, surfaces, event handlers, webhooks, provider keys and models, cost, audit and seat logs.
- Anyone in the organization may use any of its active projects.
- A service account works only in the project stored on it (`motet service-account create --project ...`). A request that names another project is refused (**403** `access_denied`).
- `motet` sends `X-Project-Id` when `MOTET_PROJECT_ID` is set.
- Manage's list filters with no project named show every project in the organization.

```bash
# Add the local sample tenant acme (platform and operator are already seeded), each with its default project
motet tenants ensure-defaults

# Create and inspect
motet tenants create acme --name "Acme Corp" --admin-email ada@acme.example
motet tenants projects create acme research --name Research
motet tenants list --include-projects
```

- A tenant admin (`tenant-admin`) creates, renames, disables, enables and deletes the projects of its own tenant, from `motet` or Manage's **Organization › Projects**, where a project opens a read-only view of everything set for it. Deleting needs the project disabled and purges everything it holds: its memory, conversations and their workspaces, files, MCP sign-ins and Lockbox entries, checkpoints, bundle state, schedules, service accounts and settings. It cannot be undone; a delete that stops part way leaves the project disabled and is finished by deleting it again. The Audit record and spend history keep its rows until their retention.
- Manage's **Privacy** page holds the tenant's admin access to people's data (`admin_data_access`, `PUT /api/v1/tenants/{id}/admin-data-access` with a reason): `with_reason`, the default, lets the tenant's admins and platform staff open a member's private files and conversations and read their memories inside a case (Manage's **Privacy › Cases** page, where a case's holder also searches the covered people's files or conversations) or with a reason, each read recorded in Audit first; `off` lets nobody but the person read them. The change is an Audit row, and members see the mode in Chat Explorer's Files and Memory panels. The same page shows each project's file sharing, the open cases, how long each kind of record is kept (`GET /api/v1/privacy/retention`; the organization's admin sets the audit record's, `PUT /api/v1/tenants/{id}/audit-retention`, 30 days to the platform's maximum), and deletes all of one person's files, conversations, memory facts and the project's own connected accounts with a reason (`POST /api/v1/privacy/people/{id}/delete-all`, allowed under either setting). The same deletion replaces the person's id on the project's Audit rows written so far with a one-way stand-in (`redacted-` and 32 hex characters, the same for them across the organization's projects); the rows stay for their retention. Manage's **Data › Conversations** page lists the project's conversations without titles and opens, exports or deletes one under the same case-or-reason rule.
- Creating, changing or deleting tenants, and deleting projects, need the platform role (`motet-admin` in the `operator` tenant).
- Anyone else may list/get only their own tenant and its projects.
- Creating a tenant (`motet tenants create`, `POST /api/v1/tenants`, **Create organization** in Manage) leaves it ready to use: where each tenant has its own Valkey, the create starts that Valkey and provisions the default compute domain first (the same step as `motet tenants domain provision`, so it takes a few seconds), then writes the name, description and status asked for. A failed provisioning is the create's answer, and the create can be run again.
- Creating a tenant also creates its organization in Keycloak (on a stack with the people service account). `--admin-email` (`admin_email` in the API, **First admin's email** in Manage) mails that person an invitation and makes them the organization's admin when they accept. The tenant is created either way: the answer's `identity_organization` and `admin_invitation` say what happened.
- A project's `status=disabled` refuses every request that works in it; its data is kept until the project is deleted, and `active` restores it. The `default` project cannot be deleted or disabled.
- `status=disabled` takes a tenant out of service without deleting anything: its users, service accounts and devices are refused, nothing is dispatched or woken for it, its schedules wait and its seats are released. `active` restores it.
- Deleting a tenant (`motet tenants delete`, `DELETE /api/v1/tenants/{id}`) works only on a disabled tenant and cannot be undone: its seats and snapshots, catalog rows, vault credentials (its encryption key among them) and Valkey keys go. Its audit record and spend history stay until their retention. It is refused while another tenant runs a bundle it published. Its organization in Keycloak is deleted too and its people's accounts are kept (the report's `identity_organization` reads `removed`); on a stack without the platform workers' Keycloak account the organization stays and the report says so.
- The catalog does **not** replace JWT tenant remapping (`MOTET_TENANT_ID_MAP_JSON`).

### `platform` and `operator`

Every stack has two seeded tenants besides the product tenants it serves. Each is one tenant among many — neither is a synonym for “all tenants”.

`platform` is the platform's **own** tenant: its system work and state, and no people. It is seeded with the display name **Motet Platform**. The same slug is the worker assignment for the platform worker (`MOTET_WORKER_ASSIGNED_TENANT_ID=platform`).

| Layer | Behavior |
|-------|----------|
| Keycloak | Organization `platform` has no members; the org bootstrap removes anyone it finds there |
| Roles | `motet-admin` is ignored here, as in every tenant but `operator` |
| Work | No seat is reserved or leased for it. Chat and agent turns are refused (**403** `access_denied` from `/api/v1/chat`), and so are schedules. A platform admin's seat and tenant lifecycle calls (seats, worker ensure-seat and claim, tenant provision, release and delete) run as `platform`, naming the admin as principal |
| Catalog | Seeded with its `default` project on every stack when the migrator runs (install and every deploy) |
| Cost | Platform/model cost bucket, selectable like any other tenant |

`operator` is the **staff** organization: the one people who run the platform sign in to. It is a product tenant like any other, with its own seats, keys and conversations.

| Layer | Behavior |
|-------|----------|
| Keycloak | Organization `operator` (group `/orgs/operator`); `motet-admin` is a member |
| Roles | The only tenant where `motet-admin` applies (see [Admin roles](#admin-roles)) |
| API key | `X-API-Key` acts here, as principal `api_key` with no role |
| Compute | The platform worker gives it a ready compute domain at boot when it has none, with user grants enforced (`user_grant_mode` `enforce`). Locally its work runs on a Docker seat the platform starts on its first turn, like any new organization |
| Catalog | Seeded with its `default` project on every stack when the migrator runs, so the API key and `motet-admin` have a project to work in |

Keep three things separate:

| Concept | How it is expressed |
|---------|---------------------|
| A specific tenant | `tenant_id=acme`, `tenant_id=operator` for staff activity, or `tenant_id=platform` for the platform's own |
| All tenants | The **All organizations** option in Manage's organization selector; `tenant_id=__all__` on APIs that aggregate |
| Platform admin | A capability of the caller (`motet-admin` in `operator`) — it is never a selection |

A platform admin may **list the whole catalog** and aggregate across it; that does not invent catalog rows — seed or create tenants explicitly. Passing `tenant_id=__all__` as anyone else simply returns your own tenant.

There is no catch-all catalog tenant. Missing JWT tenant is rejected. System principals use `platform`, and the API key uses `operator`, each in its `default` project. `ensure-defaults` seeds `platform`, `operator` and the local sample `acme`; a hosted stack gets `platform` and `operator` alone, from the migrator. Additional orgs are created when they are provisioned.

See [Admin API reference](./admin-api-reference.md#tenants-and-projects-catalog-api) and [CLI reference for admins](./cli-for-admins.md#health-model-keys-and-the-organization).

## Admin roles

Two roles carry authority. Every other role name is a plain name that grants nothing by itself (agents and tools may still be limited to it), except `limited`, which narrows: it is held by the people your own application signs in ([Your application's own sign-in](./authentication.md#your-applications-own-sign-in)) and cannot be given by hand.

| Role | Applies | May |
|------|---------|-----|
| `tenant-admin` | In the holder's own tenant | Administer that tenant: audit, logs, spend and budgets, event handlers, webhooks, packages, bundle secrets, provider keys and credentials, user grants, service accounts |
| `motet-admin` | Only when the holder's tenant is `operator` | Everything a tenant admin may, in any tenant it names; plus the tenant catalog, workers, seats and platform credentials |

- A person's roles are per organization. In the identity provider, someone holds role `R` in organization `O` by being in `O`'s own group `roles/R` (for example acme's `roles/tenant-admin`); the token's `organization` claim lists each organization's groups and Motet keeps the ones for the organization the request acts in. An admin of one organization is a plain member of another. The realm roles claim carries only `motet-admin`.
- `admin`, `operator` and `motet_admin` are reserved names: they grant nothing, and a service account cannot carry one.
- A role that has no effect where it is held (a reserved name, `motet-admin` outside `operator`, `platform` included, or a realm role other than `motet-admin`) is dropped at sign-in. `GET /api/v1/identity/me` lists it under `ignored_roles` with the reason, Manage shows it above the page, and a refusal that it would have passed says so.
- `GET /api/v1/identity/me` also reports `is_platform_admin` and `is_tenant_admin`. Clients gate on these flags, not on role strings.
- A token that lists several organizations acts in the one the request names ([Choosing an organization](#choosing-an-organization)).
- A platform admin acts for another tenant only by naming it (`tenant_id`, or Manage's organization selector, which shows the choice as **Viewing:** in the header). Each change it makes there is an `api.platform_action` row on that tenant's audit record, which the tenant admin sees in Manage's **Activity › Audit** page tagged "platform".
