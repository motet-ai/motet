## Package: interfaces.api.shared

**Cross-router FastAPI utilities** — authentication, identity resolution, shared Pydantic models, and **`Depends()`** factories consumed by every **`motet.interfaces.api.v1`** module.

### Purpose

- **One auth story**: JWT / dev-header behavior, **`get_current_principal`** (authenticated, in the request's project) and **`get_authenticated_principal`** (authenticated, in no project) live here so endpoints stay thin.
- **DRY response contracts**: Cross-cutting **`models.py`** types avoid copy-paste between **`v1/*.py`** files.
- **Composable dependencies**: **`dependencies.py`** wires settings, clients, and principal-scoped services for injection.

### Core components

#### `auth.py`

Authentication dependency callables, header parsing compatibility, and integration with **`motet.core.security`** expectations.

**Tenant invariant:** identity comes from the principal, not the body or query. A request `tenant_id` / `project_id` / `conversation_id` is a name, not permission. Use `require_tenant_access` on every endpoint that accepts a tenant, and `require_project_access` where a body or query names the project a request acts in (any active project of the tenant). Cross-tenant access requires `is_platform_admin` (`motet-admin` in the `operator` tenant; the role is ignored in every other tenant, `platform` included); otherwise return 403 — do not silently substitute the caller's tenant. An admin action in a tenant uses `require_tenant_admin`: `tenant-admin` in its own tenant, or a platform admin in any.

#### `projects.py`

Which project a request works in. Credentials are checked first (`authenticate_connection`: 401 / 403); `principal_for_connection` (behind `get_current_principal`, the chat WebSocket, and the OAuth popup after `principal_from_credentials` authenticates its query credentials) then calls `with_request_project`: the `X-Project-Id` header, else the token's project claim, else `default`. A service account keeps its stored project (naming another is 403 `access_denied`). The project must be active in the caller's tenant (`catalog.projects`), else 404 `project_not_found`; statuses are cached for 5 s and dropped by the tenants API on a project write. `with_request_project` binds the chosen project to the request's log context (`project_id`); the HTTP middleware binds only the principal and tenant. `require_project_access(principal, project, tenant_id=...)` resolves a project named in a body or query the same way. Routes that act on the tenant or the platform (auth, identity, version, tenants, seats, workspaces, image stacks, devices, MCP services, bundles, skills, surfaces, handlers, webhooks, providers, models, cost, audit, logs, grants) use `get_authenticated_principal`: no project is read or checked and `principal.project_id` is None.

#### `errors.py`

The public error contract over HTTP. A failure answers with its status and `{"detail": <user-safe message>, "code", "retryable", "retry_after_seconds"}` (plus `Retry-After` when a wait is known). Raise `PublicHTTPException(error)`, or call `raise_for_dispatch_failure(exc, operation=...)` around `global_invoker.execute_command` and `raise_for_envelope_error(type, message, operation=...)` for a command's error envelope; both log the internal reason and raise. `register_error_handlers(app)` (called by `create_app`) renders these, `PublicErrorException`, and any uncaught `CommandDispatchError` in the same shape. Codes and statuses: `motet/core/commands/public_errors.py`.

#### `ownership.py`

**`own_conversation(principal, conversation_id)`**: the caller's (project, tenant, principal) when the conversation is theirs, else 404 (another person's and an unclaimed conversation look like none; admins get no standing). The workspaces and previews routes use it for the person's own endpoints.

#### `open_requests.py`

How many requests this process is in the middle of that a stop would lose: ordinary requests, streams nobody can resume (`/v1/`, bundle validation) and jobs whose end only this process writes (`work_to_finish`). The internal app answers it at `GET /open-requests`; a hosted deploy waits for 0 before it stops an API it has replaced.

#### `turn_delivery.py`

What a chat request does in its conversation: **`deliver`** starts a turn, joins the running one, or queues, interrupts or refuses as `if_running` asks; **`joined_turn_frames`** is the stream of a request whose message joined a turn; **`edit_queued`**, **`delete_queued`** and **`send_queued`** serve the queue routes.

#### `agent_guide.py`

What a stack tells a reader who is not signed in. **`llms_text(...)`** is the body of `GET /llms.txt`: a short Markdown page for programs and AI agents that says what answers at the address, where the documentation is and how a program signs in. **`docs_address(configured)`** is the documentation address `GET /help` redirects to and the page links: `MOTET_DOCS_URL` when it is an http(s) URL, else `https://docs.motet.dev`. `create_app` serves both routes without a sign-in.

#### `surfaces.py`

HTTP mapping for conversation surface catalog membership (``require_catalog_surface``), used by the conversations API. The chat route and the agent turn check a surface with ``motet.core.surfaces.agent_surface`` (catalog membership and the agent's allow-list).

#### `identity.py`

Principal/tenant/project context helpers shared by resource routers.

#### `scope.py`

Manage-app selector query params (`tenant_id` / `project_id`), `matches_scope()` for row filters, `authorize_manage_app_scope()` for permission, and `targeting_allows_scope()` for bundle targeting. Use `Depends(get_manage_app_scope)` on Tasks, Memory, Schedules, Agents, Commands, Tools, Workflows, and MCP. Omitted fields mean All Tenants / All projects.

#### `lifecycle_dispatch.py`

**`run_lifecycle_command`** sends a seat or tenant lifecycle command (seats API, `POST /api/v1/workers/ensure-seat` and claim, tenant provision, release and delete) to the platform worker and awaits it. A platform admin's command runs as the platform (tenant `platform`, its `default` project), naming the admin as its principal; a tenant admin's runs under its own tenant, unless the route asks for `as_platform=True`: a platform-only command whose route has itself checked the admin against the tenant it names (a project delete). Errors map to 403, 422, 408 or 500, and every call logs an `admin_audit` line.

#### `memory_facts.py`

The memories API's fact models (**`FactView`** with text, **`FactMetaView`** without text, subject or entities), **`memory_identity`** (the identity a fact route acts as, with a dispatcher that runs **`core.memory_vector_index`** on a worker and waits), and the names of an admin's View, export and forget of a person's facts.

#### `content_access.py`

**`authorize_content_read(principal, item, action=..., reason=...)`** is how a route reads a person's content (a file, a person's facts): the owner and a project share pass without touching the catalog; anyone else goes through the access check (`motet.core.privacy.access`) with the organization's `admin_data_access` and the caller's open grants. Every allowed read but the owner's writes its access row before the route returns anything (a project share's is file activity). Someone with no standing gets 404, an admin who needs a case or a reason (or whose organization is set to `off`) 403, and a row that cannot be written 503.

#### `public_url.py`

**`public_base_url(request)`** is the base URL a browser, Keycloak or an OAuth authorization server sees: the forwarded scheme and host behind nginx (`X-Forwarded-Proto`, `X-Forwarded-Host`, a default port dropped), else the request's own. Sign-in redirects, OAuth callbacks and the client ID metadata document are built from it.

#### `models.py`

Pydantic bodies and query models reused by multiple **`v1`** routers — extend here when two or more endpoints need the same shape. **`PrincipalLabel`** (a principal id's display name and email) is the shape the audit and cost APIs return in their `principals` maps.

#### `principals.py`

**`resolve_principals(tenant_ids, ids)`** names the principal ids on a page from the principal directory (`motet.core.security.principal_directory`), scoped to the tenants read (every tenant when `None`); a directory that cannot be read leaves the ids unresolved and is logged. **`search_principals`** finds people by name, email or id for the Audit filter.

#### `provider_origins.py`

**`ProviderOriginCors`** answers a browser's cross-origin checks for the origins the organizations' enabled identity providers list: the preflight, and `Access-Control-Allow-Origin` on the response, never with credentials (the application sends its token in `Authorization`). It exposes `Retry-After`, `WWW-Authenticate` and `X-Trace-Id` to the page's script. The list is read at most every 30 seconds off the event loop, and a failed read keeps the last one. Origins the stack allows (`MOTET_CORS_ALLOWED_ORIGINS`) and every other origin pass through to the stack's own CORS. Allowing an origin lets a browser read an answer; authentication still holds a provider's token to that provider's own origins.

#### `provider_people.py`

The rules that depend on a request's content for a person an organization's identity provider signed in (which routes they reach is `motet.core.security.role_permissions`): one project, the provider's (`pinned_project`; another named is 403); a turn on one of the provider's surfaces (`provider_surface`; a request that names none gets the provider's first); no `overrides` on a turn (`refuse_turn_overrides`, 400); an agent list of the agents allowed on those surfaces, by id, name and description with `selectable` (`agents_on_surfaces`, `picker_fields`); a Lockbox entry for their project only (`entry_every_project`; `every_project` true is 400). Every function does nothing for anyone else. A refusal is a `PublicErrorException`: a status on an HTTP route, an `error` frame on the chat WebSocket.

#### `dependencies.py`

Reusable **`Depends()`** providers (database clients, feature flags, principal-bound services).

### Notes

When touching auth or shared models, update **all** consumers in **`v1/`** and add regression tests (API tests run in Docker per **`AGENTS.md`**).

### Related

- Resource routers: **`motet/interfaces/api/v1/README.md`**
