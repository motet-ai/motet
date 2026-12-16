# Permissions, credentials and identity in a bundle

What a bundle may reach, and as whom: the permissions its manifest declares, its own credential space, a person's Lockbox entry, a schedule that runs as the bundle's own identity, and how a tool learns who is calling.

## Permissions

Your bundle reaches nothing through `motet` that its manifest does not name, except its own parts: its own commands, tools, agents and workflows, `motet.state`, its own credential space, and `list` / `get` / `describe` of tools, commands, agents, models and workflows. Declare the rest under `permissions`:

```yaml
# manifest.yaml
permissions:
  tools: ["core.web_search", "mcp.github.*"]   # tools you execute (globs)
  commands: ["core.create_artifact"]           # core commands you run
  agents: ["core.default"]                     # agents you turn
  workflows: []                                # workflows you run
  credentials: ["jira_token"]                  # shared tenant credentials you read
  entries: ["github"]                          # Lockbox entries of the calling person your code uses (exact ids, or {entry, scopes_needed})
  models: infer                                # none | infer
  memory: read_write                            # none | read | read_write | project_write
  artifacts: own                                # none | own | read | read_write
  conversations: own                            # none | own | read | read_write
  events: publish_observe                       # none | publish | observe | publish_observe
  schedules: manage                             # none | manage
```

`own` is what your bundle stored (artifacts) or the conversation the command runs in (conversations).

A core tool that reaches a governed area needs that area as well as `tools`, however you call it (`motet.tools.execute`, `core.tool_execution` by handle, or through `core.tool_call`). Core tools run as the platform, so they reach what the call's scope holds, not only what your bundle stored: `own` never covers a read through them. `tools: ["*"]` alone reaches none of these (`motet_sdk.permissions.TOOL_AREAS`):

| Tool | Also needs |
|---|---|
| `core.conversation_search` | `conversations: read` |
| `core.memory_recall` | `memory: read` |
| `core.memory_store`, `core.memory_forget` | `memory: read_write` |
| `core.artifact_read`, `core.artifact_list`, `core.artifact_view`, `core.search_artifacts` | `artifacts: read` |
| `core.code_shell`, `core.skill_shell` | `artifacts: read` when it names `input_artifacts`; `own` or `read_write` when it names `output_paths` (it stores them). Files a command writes into `/scratch/outputs` are stored through the same check, which refuses each one the bundle may not store |
| `core.image_generation` | `models: infer`, and `artifacts: own` or `read_write` (it stores the images); `artifacts: read` when it names `source_image_artifact_ids` (it reads the images it edits) |
| `core.web_search` | `models: infer` when the call names a `provider` or `model_name` (that model's native search) |
| `core.handoff` | `agents` naming its `agent_id` |
| `core.spawn_agents` | `agents` naming `core.subagent`, the agent its children run as |
| `core.lockbox_ask` | `credentials` naming its `service_id` |
| `core.lockbox_list` | `credentials: ["*"]` (its list can name any service) |

Your code never runs `core.schedule_command`, `core.manage_schedule` or `core.scheduled_commands_list` (use `motet.schedules`, which acts only on your bundle's own schedules), `core.workflow_builder` (ship workflows in your bundle), `core.lockbox_remove`, or the platform's `motet_admin.*` tools, whatever the block declares (`BUNDLE_REFUSED_TOOLS`). `MOTET_BUNDLE_PERMISSION_MODE=log` does not let these through.

`events` also takes a mapping, to name the kinds you observe and the scope:

```yaml
permissions:
  events:
    publish: true                               # publish your own <bundle>.* events
    observe: ["core.tool_execution_*"]          # kinds you observe (globs); true = every kind
    observe_scope: own                          # own (the default) | tenant
```

An observer in the `own` scope sees your bundle's own events and its commands' lifecycle events, and events of the conversation and the task the observing command runs in; nothing else of the tenant reaches it. `observe_scope: tenant` sees every event in the tenant, and the install screen says so ("Watches every event in your tenant"). A block with nothing in it (`permissions: {}`) is the honest declaration for a bundle that only runs its own code. Another bundle's parts come from `depends_on`. A call outside the block raises `PermissionError` on the worker (`MOTET_BUNDLE_PERMISSION_MODE=log` logs it and goes on); `motet bundle lint` refuses an unknown area or level, and the install screen shows the block.

The policy is the SDK's own module, `motet_sdk.permissions`, and the seat applies that same module, so you can ask it what a seat would answer:

```python
import yaml
from motet_sdk.permissions import command_refusal, parse_permissions, refusal, tool_refusal

declared, problems = parse_permissions(yaml.safe_load(open("manifest.yaml")))
refusal("my-bundle", "tools", name="core.web_search", permissions=declared)        # None: allowed
command_refusal("my-bundle", "core.agent_turn", {"agent_id": "core.default"},
                permissions=declared)                                              # or the reason a seat gives
tool_refusal("my-bundle", "core.conversation_search", {"query": "boat"},
             permissions=declared)                                                 # None, or (area, reason)
tool_refusal("my-bundle", "core.handoff", {"agent_id": "core.default", "message": "hi"},
             permissions=declared)                                                 # agents must name core.default
```

Which bundle a tool, command, agent or workflow belongs to is the installed catalog's answer, not its name's: `sales.lookup` is in the namespace `sales`, and the seat looks up which installed bundle serves it. Your own names need no entry; another bundle's need it in `depends_on`, also when it shares your namespace. `namespace_of(name)` in `motet_sdk.bundle_types` reads a name's namespace: its first segment, or `""` for a bare name and for the namespaces in `RESERVED_NAMESPACES` (`core`, `mcp`, `workflow`, `user` and the names held back for the platform). A manifest `namespace` or `name` from that set is refused.

```python
from motet_sdk.bundle_types import namespace_of

namespace_of("sales.reports.weekly")   # "sales"
namespace_of("mcp.github.list_issues") # ""
```

## Credentials and secrets

Your bundle has a private credential space in each tenant that installs it. `motet.vault.get_credential`, `store_credential` and `delete_credential` take a short name (letters, digits, `_`, `.`, `-`; no `:`) in that space, which no other bundle can reach and which needs no `permissions` entry:

```python
from typing import Any, Dict

from motet_sdk import BaseCommandData, MotetContext, motet


class SyncData(BaseCommandData):
    """Nothing to pass."""


@motet.command(timeout_seconds=30)
def sync(data: SyncData, motet: MotetContext) -> Dict[str, Any]:
    """Keep a cursor for the tenant and a token per user in the bundle's own space."""
    cursor = motet.vault.get_credential("cursor")                     # one value for the tenant
    motet.vault.store_credential("cursor", {"value": "page-2"})
    token = motet.vault.get_credential("crm_token", scope="user")     # one value per user
    return {"had_cursor": cursor is not None, "has_token": token is not None}
```

The tenant scope (the default) is one value every user of the tenant shares; `scope="user"` keeps one value for the user running the command (a token your bundle obtained for them). In the vault these are `bundle:{bundle}:{name}` and `bundle:{bundle}:user:{principal}:{name}`; `motet_sdk.bundle_credentials.bundle_credential_id` gives you the id a seat reads. Upgrading or withdrawing the bundle keeps the space; uninstalling it deletes the space in that tenant.

**Secrets an admin sets.** Declare the values a tenant's admin must supply under `secrets:` in your manifest:

```yaml
# manifest.yaml
secrets:
  - name: api_key
    description: The CRM API key
    required: true
  - name: region
    description: The CRM region (eu or us)
```

The admin sets them on your bundle (Manage's bundle drawer, the install form, `PUT /api/v1/bundles/{bundle}/secrets/{name}`, or `motet bundle secrets set my-bundle api_key …`); they land in your bundle's space, and your code reads one with `motet.vault.get_credential("api_key")`, which returns `{"value": "..."}`. A value is never shown again: the drawer, `GET /api/v1/bundles/{bundle}/secrets` and `motet bundle secrets list` say whether each is set, when, by whom, and its last four characters. Until every required secret is set the bundle shows **needs setup**, and reading a required secret that is not set raises `BundleSecretMissing` (from `motet_sdk`, a `LookupError` whose message names the secret) instead of returning `None`.

**The tenant's shared credentials** are the values the organization stored in its vault for its bundles to share: a service's API key, a bearer token, a credential under a name it chose. They are read-only and declared: `get_shared_credential(name)`, `get_api_key(service)` (`{service}_api_key`) and `get_bearer_token(service)` read the tenant's row only for a name your manifest's `permissions.credentials` names, and your code never writes or deletes a shared row. Shared credentials are not people's accounts. No `motet.vault` method reads a person's sign-in to a service or a token a person saved in their Lockbox: every one raises `PermissionError` for it (`oauth:tokens:…`, `lockbox:entry:…`), whatever your manifest declares, `credentials: ["*"]` included. To act as a person at a service, call an MCP server's tool (`motet.tools.execute("mcp.github.list_issues", {...})`, with the tool in `permissions.tools`), or use the person's entry in your own code with `motet.lockbox.use` ([A person's Lockbox entry](#a-persons-lockbox-entry)); either way only when the person has allowed it. `get_credential` and `get_shared_credential` take `credential_type` (`api_key`, `bearer_token`, `oauth_token`, `database_password`, `ssh_key`, `certificate`, `service_account_key` or `custom`) to check the row's type and `required_scopes`; `store_credential` takes `credential_type` (`custom` by default) and `security_level` (`confidential` by default); the two service reads take the service name and nothing else. Each read by your code is an audit row (the name, never the value).

Whatever the manifest says, every method raises `PermissionError` for a platform credential such as `openai_api_key` (so `get_api_key("openai")` too), a `platform:` id, a tenant encryption key `encryption:tenant:…`, a person's own entry, or the organization's own model provider key `provider:…`: call models through `motet.models`, which finds the key. Identity is the current `MotetContext`: do not pass a tenant or a context object, and `None` means absent.

Every `motet.vault` method, with the identity of the current `MotetContext`:

| Method | Returns | Use for |
|--------|---------|---------|
| `get_api_key(service)` | `str \| None` | Shared API key string (`{service}_api_key`), declared |
| `get_bearer_token(service)` | `str \| None` | Shared bearer token string, declared |
| `get_shared_credential(key)` | `dict \| None` | Any shared credential by exact vault key, declared |
| `get_credential(name, scope="tenant")` | `dict \| None` | A value in the bundle's own space (`scope="user"`: per user) |
| `store_credential(name, data, scope="tenant")` | `bool` | Write a value in the bundle's own space |
| `delete_credential(name, scope="tenant")` | `bool` | Delete a value from the bundle's own space |

## A person's Lockbox entry

A person keeps their credentials for outside services in their Lockbox: a sign-in, or a token they pasted. A tools bundle's code can use one as the person its call runs as, when an MCP server's tool does not do the job (a client library, a protocol that is not HTTP):

```yaml
# manifest.yaml
permissions:
  entries:                     # exact entry ids; a glob or "*" is a lint error
    - github
    - entry: google_workspace  # a sign-in that has to hold these scopes
      scopes_needed: ["https://www.googleapis.com/auth/gmail.send"]
```

```yaml
# config/exec.yaml
network:
  hosts: [api.github.com]      # required for a bundle that names an entry; open is refused
```

```python
from typing import Any, Dict

from motet_sdk import get_motet_context, motet


@motet.tool(description="Count the calling person's GitHub repositories. Use when they ask how many "
                        "repositories they have. Returns the account and the count.")
def count_repositories() -> Dict[str, Any]:
    """Count the calling person's GitHub repositories."""
    github = get_motet_context().lockbox.use("github")   # the calling person's entry, or it raises
    repositories = fetch_repositories(github.value)       # your own client, to a host exec.yaml lists
    return {"account": github.account, "count": len(repositories)}
```

`use(entry)` returns a `LockboxEntry`: `value` (a pasted token, or a sign-in's access token, refreshed when due; never a refresh token), `kind` (`token` or `sign_in`), `account`, `expires_at` and `hosts` (where your code can send it). Three things decide whether you get one:

- **Your bundle.** The manifest names the entry, and `config/exec.yaml` declares the hosts your code reaches. Your seat refuses a request to any other host, so the value can go only where the installing admin and the person were told it can. Lint refuses a bundle that names an entry and declares `open` or no network, and any type but `tools`. No bundle may name a remote MCP server's sign-in (`org_` and the server's id): that sign-in is the server's alone, so lint, the install and every read refuse it. To act as a person at that service, name a service of its own, which each person allows and connects separately.
- **The person.** Each person allows your bundle to use their entry, in each project, the first time it asks. An admin's install is not their consent, and they can switch it off in their Lockbox.
- **The call.** It runs as a person. A `run_as` schedule or an event handler runs as none.

**Scopes.** An entry in `permissions.entries` is an id, or a mapping with `entry` and `scopes_needed` when your code needs the person's sign-in to that service to hold certain scopes (at most 32, each named exactly as the service grants it). A plain id needs none. Until the person's sign-in holds every scope you name, `use` raises with `needs_scopes` and gives no value; `missing_scopes` on the exception names the ones it lacks. The card the person sees offers Reconnect, which asks the service for the missing scopes and keeps what the sign-in already holds. Lint refuses `scopes_needed` on a service that has no scopes to need: one that takes only a token, or whose sign-in asks for none (GitHub's) and warns about a scope the service's sign-in does not offer: no person can grant it, so the entry is not ready for anyone until the service offers it.

When the entry cannot be used, `use` raises `motet_sdk.LockboxEntryUnavailable` with `state`: `needs_connection` (the person has no such entry), `needs_consent`, `needs_reconnect` (the service no longer accepts it), `needs_scopes` (the sign-in lacks a scope you name; `missing_scopes` lists them) or `not_a_person`. In a tool, let it propagate: the platform answers the call with the card that lets the person connect, allow or reconnect, and the agent calls your tool again. Catch it only to do something else instead. A bundle that may not read the entry at all gets `PermissionError`.

Read the entry when you need it and do not keep it: nothing is cached between calls, so a person who switches your bundle off stops the next read. Never put `value` in a result, an event, a log line or `motet.state`. The seat replaces an exact copy with `***` in whatever your code sends back (a result, an error, anything passed to `motet`), and `LocalRuntime` does the same, but it cannot catch a value you encode or split. Every read is an audit row naming the entry, your bundle and its version, the person and the command.

`motet bundle lint` and publish warn where the entry, or its `value`, reaches your command's or tool's `return` or `yield`, an exception it raises, `motet.add_warning`, an event (`publish_event`, `event_bus.publish`, `stream_event`, `stream_token`, `tool_output`) or a log line (a logger's `info`, `error` and the like, or `print`). The check follows names within one function, through what keeps the value whole (`entry.value`, an f-string, `+`, `str()`, a string method, a dict or list that holds it); what the service answered, and the entry's `account`, `expires_at` and `hosts`, are not flagged. It does not follow a value into another function, an attribute such as `self.token`, a global or a closure, nor one you encode: it catches the plain mistake, and the seat's replacement and its host list stay the guard. The version still publishes with the warning.

In a unit test, `MockMotetContext(lockbox=MemoryLockbox({"github": "ghp_test", "jira": "needs_consent"}))` gives your code an entry or the state you name (an entry it does not hold answers `needs_connection`); a mapping with `state` names the reason and the scopes too (`{"state": "needs_scopes", "missing_scopes": ["https://www.googleapis.com/auth/gmail.send"]}`). `LocalRuntime` answers from the `lockbox` section of `.motet/vault.json`, or its `lockbox=` argument, with your own token for the service (`{"github": {"value": "...", "account": "me"}}`) or a state, under the same two rules: the manifest names the entry and `config/exec.yaml` lists the hosts. `"needs_scopes"` answers with the scopes your manifest names; an entry that lists what your own sign-in holds (`{"value": "...", "scopes": [...]}`) is held to your manifest's list as a seat holds a person's.

## Running a schedule as a service principal

A schedule runs as the user who created it. A bundle that needs a schedule to run as its own identity declares service principals in `manifest.yaml` and names one in `run_as`:

```yaml
# manifest.yaml
name: "app-builder"
run_as:
  - app-builder
  - app-builder/*
```

```python
from motet_sdk import BaseCommandData, MotetContext, motet

class StartNightlyData(BaseCommandData):
    app: str

@motet.command()
def start_nightly(data: StartNightlyData, motet: MotetContext) -> dict:
    """Schedule the nightly docs index as the bundle's service principal."""
    return motet.schedules.create(
        "app-builder.index_docs",
        {"force": False},
        "recurring",
        name="nightly-docs",
        interval_seconds=86400,
        run_as=f"app-builder/{data.app}",
    )
```

A recurring schedule runs until it is cancelled unless it names a limit: `max_executions=3` stops it after three runs and `recurring_until` (a `datetime` or an ISO 8601 string) after that time. Both are keywords of `motet.schedules.create`, beside `cron_expression`, `interval_seconds`, `timezone` (the IANA zone a cron expression is read in; UTC when omitted), `scheduled_at`, `delay_seconds`, `name`, `timeout_seconds`, `priority`, `max_retries` and `schedule_context`. The schedule type is `"immediate"`, `"delayed"` or `"recurring"`; `"conditional"` is refused (a recurring schedule whose command checks the condition does that job). A recurring schedule fires at most once a minute (`interval_seconds` of at least 60, a cron of five fields), and a create past the person's or the organization's schedule cap (50 and 2,000 unless the organization's plan says other) raises `CommandExecutionError`; your bundle's declared schedules are not counted.

A bundle manages the schedules it created, as the principal it created them as:

```python
schedules = motet.schedules.list(run_as="app-builder/docs")        # status="paused" filters
schedule = motet.schedules.get(schedule_id, run_as="app-builder/docs")  # None unless it is yours
motet.schedules.suspend(schedule_id, run_as="app-builder/docs")
motet.schedules.resume(schedule_id, run_as="app-builder/docs")
motet.schedules.cancel(schedule_id, run_as="app-builder/docs")   # never fires again; the record stays
motet.schedules.delete(schedule_id, run_as="app-builder/docs")   # the record goes too
```

Each takes `run_as` (or none, for the caller's own). A bundle sees and changes only the schedules its own code created: `list` returns those, `get` returns `None` for any other, and a change to any other raises. A change also raises when the schedule's status does not allow it (resuming one that is not paused). Changing a schedule needs `schedules: manage`, as creating one does; `list` and `get` need nothing. Sending `core.schedule`, `core.schedule_change` or `core.schedule_list` from bundle code by hand is refused: use `motet.schedules`.

A run under `run_as` carries no user grant: it is the service principal's work, so nothing is resolved on a user's behalf and a user-grant check is not expected of it. A `run_as` principal is the bundle's name or a name under `<bundle>/`; `*` in a manifest entry matches within a name. A bundle cannot run as a user or as another bundle's principal, and lint refuses a manifest entry outside the bundle's namespace. A principal the manifest does not declare raises `CommandExecutionError` (`RunAsNotAllowed`) and creates nothing.

## Identity in bundle tools

Bundle **commands** receive identity through `MotetContext` (`motet.tenant_id`, `motet.principal_id`, `motet.project_id`).

Bundle **tools** (`@motet.tool`) are plain functions — they don't receive a `MotetContext` parameter. If your tool needs to scope data by user or tenant, use `resolve_current_identity`:

```python
from motet_sdk import motet, resolve_current_identity

@motet.tool(description="List items for the current user", name="my_items")
def my_items(params):
    """List the calling person's items."""
    identity = resolve_current_identity()
    # identity.tenant_id, identity.principal_id, identity.project_id
    items = fetch_items_for(identity.principal_id)
    return {"items": items}
```

`resolve_current_identity` resolves identity from the ambient execution context (the command that invoked the tool). If no identity is available it raises `ValueError` — this surfaces misconfiguration early instead of silently defaulting.

For **system-scoped tools** that run outside a user context (e.g. background maintenance), pass `system_defaults`:

```python
from motet_sdk import motet, resolve_current_identity, IdentityContext

SYSTEM_IDENTITY = IdentityContext(
    tenant_id="platform", project_id="default", principal_id="system:my_tool"
)

@motet.tool(description="System maintenance", name="cleanup")
def cleanup(params):
    """Clean up old items, as the system when no one is calling."""
    identity = resolve_current_identity(system_defaults=SYSTEM_IDENTITY)
    # Falls back to SYSTEM_IDENTITY when no user context exists
    ...
```

In **tests**, `resolve_current_identity()` raises `ValueError` since there is no runtime context. Pass `system_defaults` or test commands with `MockMotetContext` instead.

### Every argument is the model's

The runtime fills no tool parameter: a field named `principal_id`, `user_email` or `api_key` gets what the model wrote. Read who is calling with `resolve_current_identity()` (above) or, in a command, from `MotetContext`; read a person's sign-in with `motet.lockbox.use(entry)` ([A person's Lockbox entry](#a-persons-lockbox-entry)) and the tenant's shared credentials with `motet.vault`. A field the model must not set is marked `json_schema_extra={"x-imf-hide-from-llm": True}`, and the tool's exported schema leaves it out.

### Sources a tool cites

A tool that looks things up (a ticket, a CRM record, a policy page) can name what it found in a `sources` list in its result. Each entry is a dict with `title` and a `url` (`http` or `https`) or a `record_id` (the record's id in your system), and optionally `snippet` (the text the answer rests on) and `page`. The runtime turns them into the turn's citations: the `end` frame's and the chat response's `citations` with `kind: "link"` and your bundle as `source`, a chip in Chat Explorer's Sources row that opens the URL in a new tab, and `cited: true` when the reply names the URL, the record id, the title or the link's host.

```python
from motet_sdk import motet

@motet.tool(description="Find support tickets that match a question", name="find_tickets")
def find_tickets(params):
    """Find support tickets matching a query, with links to each."""
    tickets = search_tickets(params["query"])
    return {
        "text": "\n".join(f"#{t['id']}: {t['subject']}" for t in tickets),
        "sources": [
            {"title": t["subject"], "url": t["url"], "snippet": t["summary"]}
            for t in tickets
        ],
    }
```

The model sees every source it can be cited for: the runtime adds a `Sources:` line for each one the result's text does not already name. Titles, record ids and snippets are plain text (control characters are dropped, a title is cut at 200 characters, a record id at 200); a URL that is not `http`/`https`, carries a user name or password, or is longer than 2,048 characters is dropped; at most 20 sources a result count; an entry with neither a URL nor a record id is skipped. The runtime builds every citation from the result; a tool cannot write one to the stream.
