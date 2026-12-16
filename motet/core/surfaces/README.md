# Surfaces Catalog

Each organization's catalog of conversation **surface** ids, and its
agents' surface allow-list overrides, for Chat Explorer, the `/v1` facade
and Manage.

## Concepts

| Concept | Meaning |
|---------|---------|
| Surface | Stable channel id stamped on conversations (`demo_chat`, `openai_compat`, …) |
| Catalog | An organization's known surfaces: the built-ins, its own, its installed bundles' (never added by a chat) |
| Agent allow-list | Surfaces an agent *could be on* (`AgentConfig.allowed_surface_ids`); empty/missing = every surface in the catalog |
| Override | The organization's replacement for an agent's allow-list, set by its admin; applies in that organization only |

| Kind | Id | Written by |
|------|----|------------|
| Built-in | `demo_chat`, `openai_compat`, `ops_dashboard`, `cli` | code (`BUILTIN_SURFACES`); read-only |
| Organization | a bare slug, `^[a-z][a-z0-9_-]{1,62}$` (`partner_portal`, `memo-intake`) | the organization's admin |
| Bundle | `<bundle>.<id>` (`cursor.cursor_ide`) | the platform, with the bundle's install; read-only |

## Modules

| Module | What it holds |
|--------|---------------|
| `registry.py` | `SurfaceRegistry(tenant)` (list, get, create, update, delete, overrides), `set_bundle_surfaces`, `require_existing_surface`, `resolve_effective_allowlist`, `agent_may_use_surface` |
| `record.py` | `catalog.surfaces` / `catalog.surface_overrides` through the catalog login, and the projection to `{tenant}:surfaces:catalog`, `{tenant}:surfaces:allow`, `{tenant}:surfaces:rev` |

`agent_surface(surface_id, qualified_agent_id=, agent_config=, tenant_id=)` is the one check: the surface is in
the organization's catalog and the agent may use it there (its override, else
its `allowed_surface_ids`). The chat route makes it before it dispatches and
the agent turn makes it again on the worker; either refusal ends the turn. A
handoff target that fails `agent_may_use_surface` for the turn's surface is
not offered.

Writes (the API and the platform worker) put an Audit row first, then the
record, then the projection. Reads take the projection; with none, a
process holding the catalog login reads the record and a seat sees the
built-ins and no overrides. `imf.catalog.project` rebuilds a lost
projection.

## API

All take an optional `tenant_id` query (else the caller's own; another
organization needs the platform role).

- `GET /api/v1/surfaces`, `GET /api/v1/surfaces/{id}`: a member of the organization
- `POST /api/v1/surfaces`, `PATCH/DELETE /api/v1/surfaces/{id}`: its admin; its own surfaces only
- `PUT /api/v1/agents/{qualified_id}/surfaces`: its admin sets or clears an agent's override

## Bundle declaration

Bundles declare surfaces in `config/surfaces.yaml` (or
`surfaces/surfaces.yaml`) with bare ids:

```yaml
surfaces:
  - id: partner_portal
    display_name: Partner Portal
    description: Optional description
```

Each organization that installs the bundle holds them as
`<bundle>.<id>`; publish, hot deploy and propagate set that organization's
rows to exactly what the version declares, and undeploy removes them. An
agent's `allowed_surface_ids` names the bundle's own surfaces by their bare
id; they are qualified the same way when the config is read.
