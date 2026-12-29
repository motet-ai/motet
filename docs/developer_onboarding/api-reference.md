# API Reference

For the developer whose application or script calls Motet over HTTP. This page covers the routes it calls: chat, conversations, files, workflows, a person's lockbox, and the errors every route shares. When the API server is running, `/redoc` has every route's schema.

Three neighbouring pages hold the rest:

- [Admin API reference](./admin-api-reference.md): organizations and projects, user grants, cost and budgets, provider keys, the vault
- [The OpenAI-compatible endpoint](./openai-compatible-endpoint.md): the `/v1` routes for clients that speak the OpenAI API
- [MotetContext at a glance](./motetcontext-at-a-glance.md): what a command reaches through `motet`, in Python

**See the APIs in action:** The [Chat Explorer](./chat-explorer.md) is a reference chat UI that uses the Conversations, Chat, Artifacts, Auth, and Models APIs to demonstrate framework capabilities ([the APIs it uses](./chat-explorer-code.md#apis-it-uses)).

## REST API endpoints overview

All REST APIs use the prefix `/api/v1/{resource}` and shared authentication (see [Authentication](./authentication.md)). When the API server is running, interactive docs (ReDoc) are available at `/redoc` and on the manage API page.

| Prefix | Purpose |
|--------|---------|
| `/api/v1/auth` | OAuth login flow (login, callback, refresh, logout). See [Authentication](./authentication.md) for the full flow. |
| `/api/v1/identity/me`, `/api/v1/identity/tenant` | The current principal, and its tenant. `/me` reports `is_platform_admin`, `is_tenant_admin` and `ignored_roles` (roles held that have no effect here, each with the reason). `roles` lists what the token's roles claim carried; see [JWT authentication](./authentication.md#jwt-authentication-production) |
| `/api/v1/identity/organizations` | Every organization the caller's sign-in serves (`id`, display `name`), from the token's memberships; needs no `X-Motet-Organization`. A service account or API key lists its one organization |
| `/api/v1/identity/grants` | The caller's own open approver and reviewer assignments in its organization, each with the project and agent it covers (null for all). Manage reads it to let an approver or reviewer who is not an admin open their pages |
| `/api/v1/tenants` | Tenant / project catalog — list/create/update/delete tenants and nested projects; `POST /ensure-defaults` for local seed |
| `/api/v1/surfaces` | An organization's conversation surfaces catalog — list/create/update/delete |
| `/api/v1/commands` | Execute commands, list registered types (`?tenant_id=` / `?project_id=` optional) |
| `/api/v1/chat` | Chat (POST with SSE streaming), WebSocket (`/ws`). See [Chat API](#chat-api). |
| `/api/v1/conversations` | List (GET), get (GET /:id), rename (PATCH /:id), clear (POST /:id/clear), delete (DELETE /:id) |
| `/api/v1/artifacts` | List (optional `q` contains match), semantic `/search`, upload, bulk indexing status, metadata/tag patching, download, preview, reindex/task status, preparation strategies/plan, indexing policy, delete |
| `/api/v1/memories` | The caller's facts (`/facts`: list, remember, edit, forget, `/facts/search` by meaning), a search of the caller's conversations (`/conversations/search`), a conversation's extraction switch, and for tenant admins the memory policy, per-person fact counts, audited view/export/forget of a person's facts, and project facts. See [Memory reference](./memory-reference.md#memory-api) |
| `/api/v1/tools` | List tools (`?tenant_id=` / `?project_id=` optional), MCP discover, plugin load |
| `/api/v1/mcp` | Per-service MCP health and control (ops **MCP Servers** page) |
| `/api/v1/workflows` | List, execute, validate/register/unregister/export `user.*` definitions; see [Workflows HTTP](#workflows-http) |
| `/api/v1/workflows/runs` | List the caller's paused workflow runs (`?status=paused`); every person's for the organization's admin |
| `/api/v1/workflows/runs/{workflow_run_id}` | Get a paused/running run summary: the caller's own run, or any run for the organization's admin (who can also pause and cancel it, and cannot resume it) |
| `/api/v1/workflows/runs/{workflow_run_id}/resume` | Resume with tagged payload (`kind`, observations/answers/decision); use `kind=operator` after an operator pause |
| `/api/v1/workflows/runs/{workflow_run_id}/pause` | Operator pause (no-op if already paused; cooperative signal if running) |
| `/api/v1/workflows/runs/{workflow_run_id}/cancel` | Cancel (immediate if paused; cooperative if running; cascades to nested child/parent) |
| `/api/v1/schedules` | CRUD scheduled commands, suspend, resume. Create takes `max_executions` and `recurring_until` to end a schedule, refuses a timing more often than once a minute (`interval_seconds` under 60, a six-field cron: 400) and a create past the person's or the organization's schedule cap (409); list and detail show them beside `execution_count`. A recurring schedule in the list has `repeats`, how often it fires in words |
| `/api/v1/tasks` | Live orchestration tasks: list (`GET /live`), get, cooperative cancel (`POST /{task_id}/cancel`). Manage Tasks uses cancel on running rows. |
| `/api/v1/workers` | Workers under the prefix: `/readiness`, `/health`, a worker's `/{worker_id}/start`, `/stop`, `/restart`, `/terminate` (the prefix itself answers nothing) |
| `/api/v1/version` | Motet product versions for this API process, registered workers, and the configured sibling (embedding-server), plus a `skew` flag (authenticated) |
| `/api/v1/models` | List models (includes `requires_api_key` / `has_api_key` / `key_source` / `available`), get/update model config. Catalog: [Supported models](./supported-models.md) |
| `/api/v1/vault` | Credentials (store, retrieve, list, delete), MCP environment/servers, health, stats, metrics |
| `/api/v1/debug` | Task flow, commands, traces, routing stats (platform admin + `MOTET_DEBUG_MODE=true`) |
| `GET /api/v1/health` | An organization's health for its admin (24 h unless `hours`): each agent's turns, failures and median reply; runs and failed runs by cause (agents, tools, files, handlers, other); agents that could not start; approvals waiting; what needs the admin now (`attention`). `/health/agents` (7 days) and `/health/connections` (people who must reconnect a service); `tenant_id` for a platform admin |
| `GET /api/v1/devices` | The signed-in person's own devices: name, registered, last connected, whether a relay holds each now (`connected`) and the device tools it offered the last time it was used (`tools`; null before its first use). `POST /register`, `DELETE /{device_id}` and `/{device_id}/rules` register, revoke and keep its command rules |
| `GET /api/v1/devices/organization` | The organization's live devices for its admin: owner, name, registered, last connected, connected now, sandboxed, the owner's rule count; never a key, token or rule |
| `/api/v1/events` | SSE stream of the caller’s tenant EventBus events (command/turn lifecycle; not the chat token stream). `event_kinds=records.changed` adds the organization's record changes (`data.records`, `data.task_ids`; `data.resync` means refetch everything), for the organization `tenant_id` names when the caller may see it |
| `/api/v1/service-accounts` | Service account CRUD. An account has one `scope`: `deploy` (the default, the deploy routes), `api` (every route its roles allow), `cost` (the cost reads only) or `erase` (only `POST /api/v1/privacy/people/{id}/delete-all`; it must carry `tenant-admin`) |
| `/api/v1/grants` | User grants: disable or enable a principal's grants, list disabled principals, revoke one grant (tenant admin); the seat exchange. See [User grants API](./admin-api-reference.md#user-grants-api) |
| `/api/v1/oauth` | The sign-in flow for MCP tools (popup ticket, popup start, initiate, callback, refresh). User login uses `/api/v1/auth`. |
| `/api/v1/identity-providers` | The other sign-ins an organization trusts (organization admin): `GET` lists them, `POST` adds one, `PATCH /{provider_id}` changes or disables one, `DELETE /{provider_id}` removes a disabled one, `GET /{provider_id}/people` lists the people it has signed in, most recently seen first (`limit` up to 200, `cursor` from the previous page's `next_cursor`). See [Your application's own sign-in](./authentication.md#your-applications-own-sign-in). |
| `/api/v1/lockbox` | The signed-in person's lockbox: their sign-ins and pasted tokens, what uses each, and never a value. See [Lockbox API](#lockbox-api). |
| `/api/v1/cost` | Cost summary, usage with budget status, budget config (GET/PUT), cost events, seat time per day |
| `/api/v1/logs` | Seat logs: `GET` lines in a window (`since`, `until`, at most 7 days; default the last hour), filtered by `seat_id`, `role`, `source` (`bundle`, `mcp`, `workspace`, `egress`, `runtime`, `host`, `platform`) and `command_id`, oldest first, paged with `cursor`. A user reads their own commands' lines, a tenant admin the tenant's, a platform admin any tenant's (`tenant_id`) and `channel=operator` (the seats' raw consoles). `GET /api/v1/logs/live`: the newest lines of the tenant's running seats, asked of their hosts (a few seconds behind), after `after`; poll again with the returned `last_t`. Same scopes and filters, tenant channel only. On a local stack both read the Docker seats' lines from the checkout's `.motet/seat-logs` (no operator channel); 503 where seat logs are kept nowhere |
| `/api/v1/handlers` | A tenant's bundle event handlers (`@motet.on`): `GET` each handler (`{bundle}:{handler}`) with its kinds, filter, `run_as`, paused or active, events delivered and failed, what waits (`queued`, and `queued_by_project`), why its batches waited (`held_waking`, `held_invoke_rate`, the last hold's reason and time) and the dead letter count, plus the removed handlers whose counters and dead letter are still kept (`removed`); `GET /{id}` adds the dead letter (each batch's project, event ids and kinds); `PATCH /{id}` `{"paused": true\|false}`; `POST /{id}/replay` (`batch_ids`, or every dead batch; each goes back on its project's queue). A tenant admin for their tenant, a platform admin for `tenant_id` |
| `/api/v1/webhooks` | A tenant's webhook sources: `GET` (URL, kind, project, event kinds, accepted / refused / duplicates), `POST` `{name, kind: github\|stripe\|generic, project_id?, description, secret?}` (`project_id`: an active project, `default` when omitted; its deliveries' handlers run there) (a generated secret is in the answer, once), `POST /{name}/rotate`, `PATCH /{name}` `{enabled}`, `DELETE /{name}`. A tenant admin for their tenant, a platform admin for `tenant_id` |
| `POST /api/v1/events/{source}` | A webhook delivery: signed by the sender (`X-Hub-Signature-256`, `Stripe-Signature`, or `X-Motet-Signature` + `X-Motet-Timestamp`) with `?tenant_id=`, or posted with a service account's or tenant admin's token. Appended for the tenant's handlers as `webhook.{source}.{type}`; 401 bad signature, 404 unknown or disabled source, 413 too large, 429 past the source's rate; a repeated delivery id answers `duplicate: true` |
| `/api/v1/people` | An organization's people, for its admin: list, give and take a role, remove and restore a person, invitations. See [People and roles](./people-and-roles.md) |
| `/api/v1/services` | Which services the organization's people can connect in their lockbox, and what reaches each one, for its admin. See [Set up sign-in services](./set-up-sign-in-services.md) |
| `/api/v1/providers` | An organization's model provider keys: whose key a call would use, set, replace, test and remove a key, the key policy. See [Provider keys API](./admin-api-reference.md#provider-keys-api) |
| `/api/v1/tool-policy` | An organization's rules for its agents' tools (`/rules`, `/provider-tools`), for its admins, and what applies to a member in their project (`/notice`). See [Tool policy and approvals](./tool-policy-and-approvals.md) |
| `/api/v1/approvals` | Calls that wait for approval under the tool policy: list, read, approve, reject, `/metrics`, and who approves (`/approvers`) |
| `/api/v1/action-record` | What an organization's agents did, one entry per tool call and one per turn (`/entries`), where it is kept (`/scopes`) and who reviews it (`/reviewers`). See [What agents did](./what-agents-did.md) |
| `/api/v1/checks` | The organization's machine checks: how each runs (`/settings`) and what they found (`/flags`) |
| `/api/v1/cases` | An organization's cases, for its admins: open, read, renew and close a case, diagnostics, search. See [Your people's data](./your-peoples-data.md) |
| `/api/v1/support` | A person shares turns of one of their conversations with their organization's admins (`/preview`, `/requests`), and the admins read what was shared |
| `/api/v1/privacy` | What a member is told about who can see their data (`/notice`), how long it is kept (`/retention`), and `POST /people/{person_id}/delete-all` |
| `/api/v1/audit` | The command audit record: one row per command, newest first, paged with a cursor; `/tasks`, `/principals`, `/commands/{command_id}/content` |
| `/api/v1/deploy` | Bundles: deploy, upload, validate, the packages and namespaces, install, withdraw, status, schedules, seats, rollback, remove |
| `/api/v1/bundles` | The secrets an installed bundle's manifest declares (`/{bundle_id}/secrets`): set, replace, clear, and each one's status, never its value |
| `/api/v1/skills` | The installed Agent Skills (`GET`) |
| `/api/v1/exec` | The image stacks the platform knows (`GET /image-stacks`). See [Image stacks](./skills-reference.md#image-stacks) |
| `/api/v1/workspaces` | A conversation's workspace (read, reset, keep awake) and a person's own workspaces (`/own`). See [Workspace tools](./workspace-tools-reference.md) |
| `/api/v1/previews` | The person's previews: list, close, open, wake. See [Showing a server: previews](./workspace-tools-reference.md#showing-a-server-previews) |
| `/api/v1/developer-docs` | List/get developer onboarding markdown, grouped by nav section, plus product `version` (no auth) |
| `/api/v1/developer-docs/search` | Search the documentation by words (`?q=`, a question or a few words; no auth) |
| `/api/v1/developer-docs/images/{name}` | A screenshot the pages embed, as PNG (no auth) |

Details for a given resource live in the corresponding topic (e.g. [Artifacts](./artifacts-reference.md), [Streaming](./streaming-responses.md), [Schedules](./schedules-reference.md), [Authentication](./authentication.md)). Conversations have a section on this page, and cost and usage are in the [Admin API reference](./admin-api-reference.md#cost-and-usage-api). For request/response schemas, use the interactive docs at `/redoc` or the source under `motet/interfaces/api/v1/`.

## Errors

[Errors and retries](./errors-and-retries.md) says what each `code` asks of your app. A failed request answers with its real status and one body shape. `detail` is a message safe to show a user; `code` is stable to branch on; `retryable` and `retry_after_seconds` say whether the same request can succeed later and when (also as a `Retry-After` header). Internal causes (worker routing, breaker state) are only in the server logs.

```json
{
  "detail": "Your workspace is starting up. Try again in a few seconds.",
  "code": "tenant_waking",
  "retryable": true,
  "retry_after_seconds": 10
}
```

| Status | `code` | Meaning |
|---|---|---|
| 503 | `tenant_waking` | The tenant's seats are starting; retry after the wait |
| 503 | `no_worker_available` | No worker can take the request right now |
| 503 | `service_recovering` | Recent failures paused this tenant's dispatches for a few seconds |
| 503 | `unavailable` | A backing service failed; retry after the wait |
| 504 | `timeout` | The work ran past its time limit |
| 404 | `agent_not_found`, `conversation_not_found`, `command_not_found` | Unknown id, or a command type no worker has |
| 404 | `project_not_found` | An authenticated request that works in a project (not sign-in, identity, the tenant catalog, compute, keys, cost, audit or logs): the project it works in (`X-Project-Id`, the token's project claim, or `default`) is not an active project of the caller's tenant |
| 400 | `organization_required` | The token lists several organizations and the request names none with `X-Motet-Organization` |
| 403 | `organization_not_member` | `X-Motet-Organization` names an organization the token does not list (or, for a service account or API key, not its own) |
| 403 | `access_denied`, `tenant_disabled`, `admin_access_off`, `reason_needed` | Not allowed, the tenant is disabled, or an admin's read of another person's data needs a case or a reason (`reason_needed`) or is off in the organization (`admin_access_off`) |
| 422 / 500 | `command_failed` | `POST /api/v1/commands/{type}/execute`: the command raised. `detail` is `"<Type>: <message>"`, `error_type` the exception type (422 for `ValueError`, `ValidationError`, `TypeError`, `KeyError`); `command_type`, `task_id` and `result` are included |
| 500 | `record_unreadable` | Data the request needs is stored but could not be decrypted; an operator has to act (nothing is reported as missing) |
| 429 | `budget_exceeded` | A spending limit refused a model call: the organization's daily or monthly limit, or your own per-person limit. The message names which, its amount and when it resets (00:00 UTC, or the 1st of the month); a tenant admin can raise it |
| 409 | `model_key_needed` | A model call has no key it may use: none is set for the provider, or the organization's allowance for the platform's keys is used up. The message says which, and where an admin adds one |
| 500 | `turn_failed`, `internal_error` | The work failed |
| 400 | `invalid_request` | `/api/v1/chat`: the request cannot run as sent (Continue without `conversation_id`, an agent not allowed on the surface, an override with an invalid value) |
| 409 | `turn_running` | `/api/v1/chat`: a turn is running in the conversation and the message cannot join it, or `if_running` is `refuse`. `task_id` names the turn |
| 409 | `queue_full`, `not_queued` | Ten messages already wait in the conversation; the queued message named has started its turn or was deleted |
| 400 | `invalid_redirect_uri` | `GET /api/v1/auth/login`: `redirect_uri` is not a path on this server |

`/api/v1/chat`, `/api/v1/conversations`, `/api/v1/agents`, the project check on every request that works in a project, artifact upload (`POST /api/v1/artifacts`) and command execute use this shape. Validation errors from the request body stay FastAPI's `422` with `detail` as a list. On a seat, a command that raised also leaves a `runtime` line with its error in the tenant's [seat logs](#rest-api-endpoints-overview) (`/api/v1/logs?command_id=...`).

## Artifacts API

Artifacts store large/binary payloads (user uploads, tool outputs) outside conversation memory. See the [Artifacts reference](./artifacts-reference.md#artifacts-api) for every route, the metadata patch body and the store in code.

## Chat API

The chat API has a REST endpoint that streams over SSE, and a WebSocket. Both need `Authorization: Bearer <token>` (a JWT or a service account's `sa_...` token).

### REST (SSE)

`POST /api/v1/chat` with `stream: true` returns an SSE stream (`text/event-stream`). The request body:

```json
{
  "messages": [{"role": "user", "content": "Hello"}],
  "stream": true,
  "conversation_id": "conv-abc",
  "agent_id": "core.default",
  "surface_id": "demo_chat",
  "overrides": {
    "model_provider": "anthropic",
    "model_name": "claude-sonnet-5-5",
    "enable_thinking": true,
    "reasoning_effort": "high",
    "max_cost_usd": 0.25
  },
  "context": {"mode": "auto"}
}
```

**`overrides`** sets the turn's model (`model_provider`, `model_name`,
`model_profile_name`, `enable_thinking`, `reasoning_effort`), `temperature`,
and lowers its limits (`max_cost_usd`, `max_prompt_tokens`, `max_model_calls`).
A limit must be a positive number (anything else is `invalid_request`) and the
turn takes it only when it is under the agent's own limit, so a request can
lower a limit but never raise or remove it. Other keys are ignored.

**`context`** carries per-request turn options: `mode` (`auto`, `no_tools`,
`agentic`), `page_context`, `handback_tools`, `handback_tool_names`,
`output_contract` and `max_tools`. Any other key is dropped and logged; model
choice and limits go in `overrides`. Handoffs come from the agent's own
`handoffs` list, never from the request.

**`if_running`** says what to do when a turn is already running in the
conversation. Leave it out and the message joins that turn: the agent reads it
before its next step, and the request is answered with that turn's reply. The
stream opens with a [`steered`](./chat-stream-reference.md#steered) frame, whose
`not_applied` names settings the running turn did not take; with
`stream: false` the reply names the turn in `joined_turn`.

| `if_running` | With a turn running |
|---|---|
| (absent) | The message joins the running turn |
| `queue` | `202` with `message_id`, `place` and `running_task_id`: the message gets a turn of its own, with this request's settings, after the running one. At most 10 wait in a conversation (`409 queue_full`) |
| `interrupt` | The running turn is stopped, then the message runs |
| `refuse` | `409 turn_running`, with the running turn's `task_id` |

A message that needs a turn of its own kind (client tools, an output contract,
`prefilled_tool_calls`, Continue, another agent or surface) cannot join and
gets `409 turn_running`. With no turn running, every value starts one.

**`mentions`** names other conversations the last user message is about:

```json
{
  "messages": [{"role": "user", "content": "Ask the finance chat what is left for travel."}],
  "conversation_id": "conv-abc",
  "mentions": [{"conversation_id": "conv-finance"}]
}
```

For this turn the agent may ask their agents (`core.ask_agent`) without the
person confirming, and they read what the person wrote. Send only conversations
the person picked. Up to 5, each another of the caller's conversations in the
project; anything else is `400`.

A conversation has one agent: a request on an existing conversation that names
another `agent_id` is `400`.

**Optional `prefilled_tool_calls`.** For a fully deterministic turn — where the
caller already knows both the tool(s)/workflow(s) to run and their arguments —
the request may include a `prefilled_tool_calls` list:

```json
{
  "messages": [{"role": "user", "content": "Run the assessment"}],
  "agent_id": "core.default",
  "prefilled_tool_calls": [
    {
      "tool_name": "workflow_my_workflow",
      "arguments": {"asset_id": "asset-123"}
    }
  ]
}
```

When present, the agent runs those tool call(s) as the turn's **first action**
without a planning model call, then continues normally. Multiple entries execute
together in parallel (as a model could emit parallel tool calls in one turn); a
single deterministic action is just a one-element list. For convenience a single
object is also accepted and coerced to a one-element list. Each call passes the
same checks as a call the agent makes through `core.tool_call`: the tool or
workflow must exist, be one of the agent's tools (its declared list, or its
tool filter's prefix, category and exclusions), be offered to the person (their
devices, their view of an MCP server's tools), and its `arguments` must satisfy
the tool's schema (a workflow's required fields). A call that fails a check
fails the turn before anything runs, and the error says why: the stream sends
an `error` frame with `code: "invalid_request"` and the reason as `error`
(`Prefilled tool call rejected: unknown workflow 'workflow_my_workflow'`), then
`end` with `stop_reason: "error"`; with `stream: false` the same error is an
HTTP 400. The first call that fails is the one named; the frame carries the
message only, not the tool's schema. Omit the field for normal model-driven turns.

Every event the stream sends, with a table of its fields, is in [Chat stream reference](./chat-stream-reference.md). Frames may carry `agent_id` for multi-agent attribution; nested loops also carry `parent_agent_id`. The stream ends with `end`, `suspended` or `error`.

An unknown `agent_id` is `404` before any stream starts. A failure during a stream is an `error` frame with the user-safe message as `error`, `code`, `retryable` and `retry_after_seconds`; a stopped turn ends with `end` and `stop_reason: "cancelled"`. With `stream: false`, a failure is an HTTP error (see [Errors](#errors)), never `content`.

### WebSocket

`WS /api/v1/chat/ws` runs the same turns over one socket. Credentials (and an optional `X-Role`) go on the handshake headers, which a browser's `WebSocket` cannot set, so the sample below runs where headers can be set (Node, for example). Each message the client sends is a REST request body; the socket always streams. Each message the server sends is one SSE frame as `{"event": "<name>", "data": {...}}` ([WebSocket](./streaming-responses.md#websocket)).

```javascript
// Node, with the `ws` package
import WebSocket from 'ws';

const ws = new WebSocket(`${process.env.MOTET_API_URL.replace(/^http/, 'ws')}/api/v1/chat/ws`, {
  headers: { Authorization: `Bearer ${process.env.MOTET_JWT_TOKEN}` },
});
ws.onopen = () => ws.send(JSON.stringify({
  messages: [{ role: 'user', content: 'Hello' }],
  conversation_id: 'conv-abc',
  agent_id: 'core.default',
}));
let reply = '';
ws.onmessage = (e) => {
  const { event, data } = JSON.parse(e.data);
  if (event === 'token') reply += data.t;
  else if (event === 'end') reply = data.content;
  else if (event === 'error') console.error(data.code, data.error);
};
```

### Client-side protocol (`@motet/client`)

Chat Explorer folds the stream with `reduceChatEvent` from `@motet/client`, a reducer with no UI framework that an app of your own installs ([Add an agent to your app](./add-an-agent-to-your-app.md)). It has no case for `suspended`: a client that hands tool calls back reads that frame itself ([TypeScript client](./streaming-responses.md#typescript-and-react)). See [Chat Explorer's code and the shared UI library](./chat-explorer-code.md) for the reducer.

## Commands API

| Method | Path | Purpose |
|--------|------|---------|
| GET | /api/v1/commands | List registered command types (`?tenant_id=` / `?project_id=` optional). Each row has `open_to`: `members`, `authors` or `internal` |
| GET | /api/v1/commands/{command_type} | Describe one command and its schema |
| POST | /api/v1/commands/{command_type}/execute | Run a command as you. Your bundle's commands and the core commands open to members (models, tools, memory, conversations, agents, workflows) run for any member; any other core command needs the platform role. `open_to` on the describe route says where a core command may be named: `members` (here, in a schedule, and everywhere an author may), `authors` (a workflow step, a turn hook or bundle code), or `internal` (only Motet sends it) |

A command you published answers on its namespaced type; this one is the `text-tools` bundle from [Building your first command](./building-your-first-command.md):

```bash
curl -X POST $MOTET_API_URL/api/v1/commands/text-tools.text_analysis/execute \
  -H "Authorization: Bearer $MOTET_JWT_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"data": {"text": "This is a wonderful day! The weather is great."}}'
```

## Conversations API

Conversations are chat sessions for a principal in a tenant. The API lists, retrieves, renames, clears, and deletes conversations. Auth: same as chat (`Authorization: Bearer` with a JWT or a service account token). For using conversations from **commands** (list/get/clear/register/rename via `motet.conversations`), see [Conversations](./conversations.md).

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/v1/conversations` | List conversations (id, title, created_at, updated_at, optional agent_id, surface_id, turn_agent_id, and `parent_conversation_id` — null for root chats). Spawn children stay listed under the parent chat agent, set `turn_agent_id` to `core.subagent`, and set `parent_conversation_id` to the parent chat |
| GET | `/api/v1/conversations/{id}` | Get conversation details (a page of history, counts, optional summary). The history is the newest `page_size` turns (default 50, at most 200), oldest message first; `cursor` (the previous answer's `next_cursor`) reads the turns before them, and `next_cursor` is null on the page that starts the conversation. History items are `user` and `assistant` messages; a `user` item an agent wrote has `inbox.sender` (`parent`, or `agent` for another conversation's, with `inbox.from_conversation_id` and `inbox.from_title`); an assistant item's tools are its `tool_summaries` (name, status, `code` on failure, preview, and `output`, the end of what a command printed). History items may include `citations` (the turn's file citations, as on the `end` frame), `cost_usd`, `history_sent` (how much of the conversation the turn's model was sent, as on the `end` frame) `spawn_children` (child thinking, tool summaries, and cost when stored on the child) and `stopped` (true on a reply the person stopped: the text that had streamed); the conversation may include a priced `cost_usd` rollup, `turn_agent_id` when follow-up uses a different agent than the list scope, and `parent_conversation_id` (null for root chats) |
| PATCH | `/api/v1/conversations/{id}` | Rename conversation (body: `{"title": "..."}`) |
| POST | `/api/v1/conversations/{id}/clear` | Clear conversation (registry + memory/vector) |
| DELETE | `/api/v1/conversations/{id}` | Delete conversation and isolated descendants (same as clear) |
| PUT | `/api/v1/conversations/{id}/queue/{message_id}` | Change what a queued message says (body: `{"text": "..."}`); it keeps its place and settings |
| DELETE | `/api/v1/conversations/{id}/queue/{message_id}` | Take a message off the queue |
| POST | `/api/v1/conversations/{id}/queue/{message_id}/send` | Send a queued message now. `outcome` is `joined` (the running turn, `task_id`), `started` (its own turn, `task_id`) or `held` |

`GET /api/v1/conversations/{id}` lists your queued messages in `queue.messages`. `queue.held` says why the queue waits for you, or is null while it runs on its own: a turn that was stopped, failed or hit a limit holds it until you send or delete a message. A queued turn has no request of its own: the `end` frame of the turn before it names it in `next_task_id`, and `GET /api/v1/tasks/{task_id}/events` follows it. The queue routes answer `409 not_queued` once a message's turn has started.

New conversations are created implicitly when starting a chat with a new conversation ID; no separate create endpoint. Until its first turn, an ID is unknown: `GET`, `PATCH`, `clear` and `DELETE` of it answer `404` with code `conversation_not_found` (a client that mints IDs treats that as an empty new chat). Another principal's conversation is `403`. When the list or history cannot be read the answer is `503` with a code and retry hint, never an empty list or history.

## Lockbox API

A person's lockbox holds the accounts and tokens agents and tools use for them: a sign-in (made through `/api/v1/oauth/{service}/initiate`, which takes `every_project`: `true` for every project of the organization, `false` for this project's own; the browser's `GET` also takes `add_scopes`, scopes from the service's list to add to what the sign-in holds) or a token they paste. A server that acts as each person, such as the operator's GitHub server, uses the caller's entry and no shared key. The lockbox is a person's own entries (the accounts they signed in to and the tokens they pasted, each with where it is used and what may use it, its value never returned); the vault is the raw store beneath it, an organization's and the platform's rows by id.

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/v1/lockbox/entries` | Every service the person can have an entry for in their organization (the services Motet knows, a token's and a sign-in's, and the organization's remote servers that sign in), with the entry the request's project uses: `state` (`connected`, `needs_connection`, `needs_reconnect`), `kind` (`sign_in`, `token`), `scope` (`organization` or `project`), the account it acts as, a token's last four characters, expiry, and its uses. `asked_by` lists the MCP servers the organization installed that ask for the entry (`consumer`, `server_id`, `title`) and the bundles whose installed version asks for it (`bundle_id`, `bundle_type`, `publisher`, `hosts`; a skills bundle also `access`, the level it declares): the only things a person can allow to use it. A skills bundle's use carries `access` (what the person allowed) and `asked` (what the bundle declared when they answered). `replaces` describes the person's entry for every project when the request's project uses its own in its place. `agent_accounts` says whether the project lets its members give the agent's own code their accounts, and an entry's `code_reaches` what that code would reach with it. |
| GET | `/api/v1/lockbox/entries/{entry}` | One entry. A sign-in's token is checked with its provider where the provider can say, and a rejected one is marked `needs_reconnect`; also `scopes`, `has_refresh_token`, `validated`. 404 for a service the organization does not have. |
| PUT | `/api/v1/lockbox/entries/{entry}` | Save a token (body: `token`, `every_project` default `true`, optional `allow` naming a consumer of the uses route below to allow in the request's project, and `approve_changed` for a schedule that runs something else than you approved). The token is checked with its provider first: 400 when the provider does not accept it or the service takes no token, 503 when it could not be checked, 409 when `allow` names such a schedule without `approve_changed`. Nothing is stored on any of these. |
| DELETE | `/api/v1/lockbox/entries/{entry}` | Remove the entry the request's project uses, or the one `scope` names (`project`, `organization`). A sign-in is revoked at its provider when it can be. 404 when there is none. |
| PUT | `/api/v1/lockbox/entries/{entry}/uses/{consumer}` | Allow a tool (`mcp:{server}`, or a tools bundle's code, `bundle:{bundle}`) to use the entry in the request's project, or switch that use on or off (body: `on`). The agent's own code in a workspace is allowed the same way: `conversation:{id}` (one of your chats), `workspace:{id}` (one of your own workspaces) or `conversations` (all your chats in the project), with `access` (`read`, the start, or `write`). A skills bundle (`bundle:{bundle}`) also takes `access`, at the level its installed version declares or below: left out, a new use starts at the declared level and a switch keeps the level. One of your own schedules (`schedule:{id}`) is approved the same way, with `access`: code that runs in that schedule's runs then uses the entry as it does in your chat turns, for what the schedule runs when you approve it. When the schedule runs something else later, the list shows that use with `stale: true` and its runs use no account; switching it on or changing its level then answers 409 unless the body says `approve_changed: true`, which approves what it runs now, read only unless you name `access`. 404 when the chat, workspace or schedule is not yours, 403 while the project's `agent_accounts` is off, 400 for an entry the agent's own code cannot use, for a bundle that does not ask for the entry, for `access` above what a skills bundle declares, and for `access` on a server or a tools bundle. |

Every route takes a signed-in person acting as themselves; a service account, an API key or a header identity is 403. No route returns a token or a sign-in's tokens.

```bash
curl -X PUT "$MOTET_API_URL/api/v1/lockbox/entries/github" \
  -H "Authorization: Bearer $MOTET_JWT_TOKEN" -H "Content-Type: application/json" \
  -d '{"token": "<your GitHub token>", "every_project": true}'
```

## OpenAI-compatible API

The routes under `/v1` answer the OpenAI HTTP API for a service account's token. [The OpenAI-compatible endpoint](./openai-compatible-endpoint.md) says when to use them, how to turn them on, and lists the routes.

### Execution modes

A credential is bound to one of three depths when it is created, and that binding is also its ceiling — a request can ask for a weaker mode but never a stronger one. Use this table to pick a mode; the rows are what that mode enables on the OpenAI `/v1` wire.

| | `passthrough` (default) | `hosted_tools` | `agent` |
|--|-------------------------|----------------|---------|
| **What it is** | Multi-provider model gateway | Gateway + Motet runs allowlisted tools server-side | OpenAI wire in front of the Motet agent stack |
| **Cost / budgets / traces** | Yes | Yes | Yes |
| **Registry models & vault credentials** | Yes | Yes | Yes |
| **Client `model` is binding** | Yes (no silent swap) | Yes | Motet may apply agent routing / profile policy |
| **Client-executed tools** (IDE, local shell, etc.) | Yes — client owns the whole tool loop | Mixed — Motet tools run here; client-declared tools come back as `tool_calls` | Mixed by default — Motet suspends and hands back client tools; resume continues the same turn. Set `MOTET_OPENAI_COMPAT_AGENT_CLIENT_TOOLS=false` to ignore client tools |
| **Motet tools / MCP / `workflow_*`** | No | Yes (`MOTET_OPENAI_COMPAT_HOSTED_TOOLS_ALLOWLIST`) | Yes (agent tool filter / discovery) |
| **Memory & conversation continuity** | No Motet memory | No Motet memory | Yes (stable Motet conversation) |
| **File search and reading** | No | Only if a Motet tool reads/writes artifacts | Yes |
| **Latency class** | Lightest | Medium (bounded tool loop) | Heaviest (full agent turn) |
| **Needs Responses provider adapter?** | No | No — Motet tools use normal Chat Completions–style tool calls | No |
| **Best for** | Open WebUI, SDKs, CLIs, “just give me models” | Server-side Motet/MCP tools without memory/RAG | Cursor / IDE backends that want Motet memory, tools, and client IDE tools together |
| **Cookbook** | [`openai-gateway`](../../motet-sdk/examples/bundles/openai-gateway/) | Same gateway setup + allowlist + `--facade-mode hosted_tools` | [`cursor`](../../motet-sdk/examples/bundles/cursor/) |

Mode selection, most specific first: request `motet_mode` / `X-Motet-Facade-Mode` (only when `MOTET_OPENAI_COMPAT_ALLOW_REQUEST_MODE_OVERRIDE=true`), then a model-id suffix such as `openai/gpt-6-luna:agent`, then the service-account binding. The bound mode remains the ceiling.

Bind mode and model access when you mint the token. The facade needs an `api` token: the default `deploy` scope reaches only the deploy routes.

```bash
motet service-account create \
    --name cursor-desktop \
    --tenant acme \
    --scope api \
    --facade-mode passthrough \
    --allowed-models openai/gpt-6-luna,anthropic/*
```

Model access is deny-by-default: a token with no allowlist can call nothing. To pick a weaker mode per request, append it to the model string, for example `openai/gpt-6-luna:passthrough`.

### Sessions and correlation

Multi-turn continuity works through the standard OpenAI fields. `conversation` or `previous_response_id` maps to a Motet conversation, which is what scopes memory and retrieval in `agent` mode; the two fields are mutually exclusive, as they are with OpenAI. Both `/responses` (`resp_...`) and `/chat/completions` (`chatcmpl_...`) ids are recorded, so a hybrid client can chain `previous_response_id` off either. Every response also carries `X-Motet-Task-Id`, `X-Motet-Conversation-Id`, `X-Motet-Facade-Mode`, and `X-Motet-Model` so you can join a client request to Motet traces and cost records.

Stateless clients (for example Cursor) often resend the full transcript without those fields. In `agent` mode Motet recovers continuity with a visible session banner and optional transcript fingerprinting — see the package README for `MOTET_OPENAI_COMPAT_SESSION_BANNER` and `MOTET_OPENAI_COMPAT_INFER_SESSION`.

A few parameters are rejected rather than silently ignored, because a client could not tell the difference otherwise: `n` greater than 1, `logprobs`, and `top_logprobs`.

## Stack version

Authenticated read of Motet product versions on the running stack. The configured sibling (`MOTET_EMBEDDING_ENDPOINT`) is probed via its health endpoint; an unconfigured sibling is omitted. `GET /health` stays a liveness probe and does not include versions. `motet --version` is the local package only.

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/v1/version` | API process version, each registered worker's stamped version, the configured sibling's version (embedding-server), and `skew` when any worker or configured sibling is unreachable, missing a version, or disagrees with the API. |

```bash
curl -H "Authorization: Bearer $MOTET_JWT_TOKEN" $MOTET_API_URL/api/v1/version
```

## Surfaces catalog API

An organization's catalog of **conversation surfaces** (channels / apps such as `demo_chat`, `openai_compat`, `cursor.cursor_ide`). Used by Chat Explorer pickers and the manage-app Surfaces page. Chat does not add catalog entries: an organization's admin creates them (REST, CLI, Manage), and an installed bundle's `config/surfaces.yaml` adds its own as `<bundle>.<id>`.

Every endpoint takes an optional `tenant_id` query: omitted, the caller's own organization; another needs the platform role. Listing and reading need a member; create/update/delete need the organization's admin (`tenant-admin`). Built-in and bundle surfaces cannot be changed or deleted here (400); a tenant surface's id has no dot and is not a built-in's.

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/v1/surfaces` | List the organization's surfaces. Each has `source` (`builtin`, `tenant` or `bundle:<id>`) and `bundle_id`; the response has `tenant_id` and `can_manage`. |
| POST | `/api/v1/surfaces` | Create one of the organization's surfaces (body: `id`, optional `display_name`, `description`). |
| GET | `/api/v1/surfaces/{surface_id}` | Get one surface. |
| PATCH | `/api/v1/surfaces/{surface_id}` | Update one of its own surfaces' display name / description. |
| DELETE | `/api/v1/surfaces/{surface_id}` | Delete one of its own surfaces. |

Agent allow-lists: `PUT /api/v1/agents/{qualified_id}/surfaces` (body: `allowed_surface_ids` or `clear: true`; `tenant_id` query as above; the organization's admin) sets the agent's override in that organization only. Null/empty allow-list means every surface in the catalog.

CLI: `motet surfaces …` (see [CLI Reference](./motet-cli-reference.md)).

## Workflow API

### Workflows HTTP

Auth: same as other `/api/v1` resources (JWT, API key, or service account). Request/response schemas: interactive docs at `/redoc` or `motet/interfaces/api/v1/workflows.py`.

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/v1/workflows` | List registered workflow templates (`?tenant_id=` / `?project_id=` optional Manage selector) |
| POST | `/api/v1/workflows/execute` | Run the steps in the body as a workflow (`workflow_id` and `workflow_name`, both required, and `steps`: the same fields as a YAML step, `command_type` required, the step id in `step_id` (`step1`, `step2`, ... when left out); an unknown command is refused with 400 before anything runs); `wait: false` or `Accept: text/event-stream` to watch it |
| POST | `/api/v1/workflows/validate` | Dry-run parse/allowlist a definition: `{"yaml": "..."}` for a YAML document or `{"workflow": {...}}` for the same as JSON (the caller's own `user.<handle>.` namespace, where the handle is a short id the platform gives the caller, not their name) |
| POST | `/api/v1/workflows/register` | Validate and register the caller's own durable `user.<handle>.<name>` workflow (the same body as validate; the answer names the full id, which share, export and delete take; callable as `workflow_<id>`); only its author can run it until it is shared |
| POST | `/api/v1/workflows/{workflow_id}/share` | `{"shared": true}` shares the caller's workflow with the project it was registered in (everyone working there can find and run it), under the project's `workflow_sharing`; `{"shared": false}` stops (the author or a tenant admin). 403 when the setting refuses, 503 when it cannot be read |
| DELETE | `/api/v1/workflows/{workflow_id}` | Unregister a `user.*` workflow: the author's own, or anyone's for a tenant admin |
| GET | `/api/v1/workflows/{workflow_id}/export` | Export a `user.*` workflow as bundle-shaped YAML |

CLI mirrors: `motet workflows list|validate|register|share|unregister|export|execute`. Agents can use the `core.workflow_builder` tool with the same modes. Product overview: [Runtime-authored workflows](./workflow-system.md#runtime-authored-workflows-user).

Run control (pause/resume/cancel) uses `/api/v1/workflows/runs/...` — see the [prefix table](#rest-api-endpoints-overview) and [Workflow runs](./workflow-system.md#runs).

## The same calls from a terminal

The `motet` CLI calls these routes, group by group, with the same API URL and sign-in: `motet chat`, `motet artifacts`, `motet memories`, `motet workflows`, `motet service-account`. [Motet CLI Reference](./motet-cli-reference.md) lists every group and subcommand.
