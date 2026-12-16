# Events and event handlers

Publishing an event from a bundle, the platform's catalog of typed events, and `@motet.on`, which runs your function when one happens.

## Events

`motet.events.publish(event)` and `motet.publish_event(event)` are the same call: they publish to the command's tenant's event channel, and need `events: publish` in your manifest. Leave `tenant_id` out of the event; the command's tenant is filled in, and an event that names another tenant raises `PermissionError`. Your bundle publishes only in its own namespace: a kind without a dot is put under your bundle's name (`order_placed` from bundle `orders` goes out as `orders.order_placed`), and a kind in another namespace (`core.*`, `webhook.*`, another bundle's), or one ending in `_started`, `_completed` or `_failed` (the platform's names for a command's lifecycle), raises `PermissionError`. Every event leaves with an `event_id` and a `provenance` the runtime sets (`publisher`: your bundle, `command_id`, `principal_id`, `tenant_id`, `depth`); whatever you put in those is replaced, so a consumer can trust them.

`motet.observe_events` receives events while the command runs, and needs `events: observe` covering every kind it names:

```python
seen = []

with motet.observe_events({"orders.order_placed", "orders.order_failed"}, callback=seen.append):
    motet.publish_event({"kind": "order_placed", "data": {"order_id": "123"}})
    result = motet.commands.run("orders.fulfil", {"order_id": "123"})
```

An event is a dict with `kind` and `data`, and usually `task_id`, `source` and `timestamp`. `observe_events` takes the event types, a callback, an optional minimum `priority`, and an optional `custom_filter` function that decides per event. Each command publishes `<command_type>_started`, then `_completed` when it succeeds or `_failed` when it fails, whether its body raised or it returned an error (for example `core.tool_execution_completed`): ids, status, timing, the tool name of a tool execution and a failure's error type. They never carry the command's result or the error's message.

### The event catalog

The platform's documented events have typed models in `motet_sdk.events` (catalog version `CATALOG_VERSION`):

| Kind | Model | `data` |
|---|---|---|
| `<command_type>_started` | `CommandStarted` | `command_id`, `command_type`, `status`, `task_id`, `conversation_id`, `principal_id`, `tool_name` (tool executions), `started_at` |
| `<command_type>_completed` | `CommandCompleted` | as above, plus `execution_time_ms`, `completed_at` |
| `<command_type>_failed` | `CommandFailed` | as above, plus `error.type` |
| `core.conversation_created` | `ConversationCreated` | `conversation_id`, `principal_id`, `agent_id`, `parent_conversation_id` (never the title: it is the person's first message) |
| `core.artifact_created` | `ArtifactCreated` | `artifact_id`, `kind`, `content_type`, `size_bytes`, `source_artifact_id`, `bundle_id` |
| `core.bundle_installed` | `BundleInstalled` | `bundle_id`, `version`, `publisher`, `change` (install, upgrade, reinstall), `installed_by` |
| `core.approval_requested` | `ApprovalRequested` | `approval_id`, `tool_names`, `principal_id`, `project_id`, `agent_id`, `conversation_id`, `expires_at` (never the call's arguments: an approver reads them through `GET /api/v1/approvals/{id}`) |
| `core.approval_decided` | `ApprovalDecided` | `approval_id`, `status` (approved, rejected, expired), `tool_names`, `decided_by`, `edited`, `resume_task_id` (never the arguments or the approver's note) |
| `core.check_flagged` | `CheckFlagged` | `outcome_id`, `check_name` (secrets, personal_data, tool_injection), `verdict` (flag, block), `categories`, `location` (tool_arguments, tool_result, reply), `tool_name`, `principal_id`, `project_id`, `agent_id`, `conversation_id`, `task_id` (never the content the check read) |
| `core.schedule_stopped` | `ScheduleStopped` | `schedule_id`, `status` (failed), `name`, `command_type`, `principal_id` (its owner), `project_id`, `failed_runs`, `recurring` (never the error: read it through `GET /api/v1/schedules/{id}`) |
| `webhook.<source>.<type>` | `WebhookReceived` | `source`, `type`, `delivery_id`, `received_at`, `payload` (see [Reacting to webhooks](#event-handlers)) |

Every model carries the envelope: `event_id`, `kind`, `source`, `timestamp` and `provenance` (`EventProvenance`). A bundle's own events validate as `BundleEvent`; subclass it with a typed `data` for an event you declare. `EventBatch[T]` is a list of typed events, as a handler receives them:

```python
from motet_sdk.events import CommandCompleted, EventBatch, model_for_kind

model_for_kind("core.tool_execution_completed")   # CommandCompleted
batch = EventBatch.validate(CommandCompleted, raw_events)
for event in batch:
    print(event.data.command_id, event.data.tool_name, event.provenance.publisher)
```

Only catalog events and bundles' own events can wake a handler (`is_triggerable`); the rest of the bus (reasoning steps, turn states, MCP health) is live only, for `observe_events`.

## Event handlers

`@motet.on` runs a function when something happens, with no command running and no polling: the platform matches each event to your handler's kinds and `where` before anything wakes, then calls the handler on your bundle's worker with a batch.

```python
from motet_sdk import BaseCommandData, MotetContext, motet
from motet_sdk.events import CommandCompleted, EventBatch


class ReviewData(BaseCommandData):
    command_id: str


@motet.command()
def review_change(data: ReviewData, motet: MotetContext) -> dict:
    """Review a change the event names."""
    return {"reviewed": data.command_id}


@motet.on("core.tool_execution_completed",
          where={"tool_name": "mcp.github.*", "status": "success"},
          batch=20, window_seconds=5, run_as="reviewer/bot")
def review_github_changes(events: EventBatch[CommandCompleted], motet: MotetContext) -> None:
    for event in events:
        if motet.state.get(f"reviewed:{event.event_id}"):
            continue  # delivery is at least once: key on the event id
        motet.dispatch([(review_change, ReviewData(command_id=event.data.command_id))])
        motet.state.set(f"reviewed:{event.event_id}", True)
```

```yaml
# manifest.yaml
name: "reviewer"
run_as: ["reviewer/bot"]
permissions:
  events:
    observe: ["core.tool_execution_*"]
    observe_scope: tenant      # GitHub tools run by anyone in the tenant, not only this bundle's commands
  commands: []
```

- **Where:** in a module under `commands/` or `tools/`. The arguments are literals, because the platform reads them from your files without running them.
- **Kinds:** one or more kinds, globs within one namespace (`core.tool_execution_*`, `reviewer.*`). The kinds you can subscribe to are the [event catalog](#the-event-catalog), your own bundle's events, and the events another bundle declares, when you name it in `depends_on`.
- **`where`:** conditions on the event's `data` fields (or `provenance.<field>`, `kind`, `source`): text equality, a glob, or a list of values that any may match.
- **`batch` / `window_seconds`:** a call gets up to `batch` events, or what arrived within the window once the oldest has waited that long.
- **Project:** each call's events come from one project of the organization (`event.provenance.project_id`: the project of the command that published it, or the webhook source's), and the handler runs in that project, so `motet.state` (project scope by default), memory, artifacts and conversations are that project's. An event about the whole organization, such as `core.bundle_installed`, runs in `default`. Projects take turns: a busy project does not hold another's events back.
- **`run_as`:** the principal the handler runs as: your bundle's name by default, or a name under `<bundle>/` listed in the manifest's `run_as`.
- **`concurrency`:** how many of its batches may run at once, across projects (1 by default: each project's batches arrive in order).
- **Permissions:** `events: observe` must cover every kind. In the default `own` scope a handler sees only your bundle's own events and its commands' lifecycle; `observe_scope: tenant` lets it see every platform event in the tenant, and the install screen says so. Whatever the handler does is checked against your permissions as any of your code is.
- **Failures:** a handler that raises is tried again with backoff, three tries in all, then the batch goes to the handler's dead letter, where an admin can replay it (Manage → Handlers). Delivery is at least once: a try whose outcome was lost runs the batch again, and a replay runs it again, with the same event ids each time, so make a handler idempotent on each event's `id` (the platform queues a stream entry on a handler once, so a crash on its side does not deliver an event twice). An event a handler publishes, or a command it runs, is one level deeper; past three levels the platform drops it, so handlers that trigger each other stop.

The [`agent-watch`](../../motet-sdk/examples/bundles/agent-watch/) example bundle puts these together: a batched handler over the tenant's tool failures, a declared event that a second handler running as a service principal picks up, a webhook handler, and tests for each.

Test a handler with `LocalRuntime.emit` (see [Testing](./sdk-reference.md#testing)): `rt.emit({"kind": "core.tool_execution_completed", "data": {...}})`. Watch and steer them in Manage → **Handlers** (per tenant: what each handler receives, who it runs as, delivered and failed counts, the backlog and why it waited (your bundle's seat waking, or past the invocations per minute), the dead letter with replay, pause and resume), `motet handlers list|get|pause|resume|replay`, or `/api/v1/handlers`. When a version of your bundle drops a handler, or the bundle is uninstalled, its waiting events are dropped a few minutes later; its counts and dead letter are kept for 30 days, and a version that brings the handler back within that time keeps them.

**Telling approvers.** When an agent's call needs approval under the organization's tool policy, `core.approval_requested` goes out, and `core.approval_decided` when someone decides. A handler can post each request to the team's chat so approvers do not have to watch Manage:

```python
import json
import urllib.request

from motet_sdk import MotetContext, motet
from motet_sdk.events import ApprovalRequested, EventBatch


@motet.on("core.approval_requested")
def tell_approvers(events: EventBatch[ApprovalRequested], motet: MotetContext) -> None:
    hook = motet.vault.get_credential("chat_webhook_url")
    if not hook:
        return
    for event in events:
        text = f"Approval needed: {', '.join(event.data.tool_names)} (request {event.data.approval_id})"
        request = urllib.request.Request(str(hook["value"]), data=json.dumps({"text": text}).encode(),
                                         headers={"Content-Type": "application/json"})
        urllib.request.urlopen(request, timeout=10)
```

The manifest observes the kinds in the tenant scope (`events: observe: ["core.approval_*"]`, `observe_scope: tenant`). The event carries ids and tool names only; whoever approves opens the request in Manage › Oversight › Approvals or with `motet approvals show`, and that read is recorded.

**Declaring your events for other bundles.** List what you emit, with a JSON Schema for each, so other bundles can subscribe and the platform checks every payload before it reaches them:

```yaml
# manifest.yaml of bundle "orders"
permissions:
  events:
    publish: true
    publishes:
      - kind: order_placed               # published as orders.order_placed
        schema: schemas/order_placed.json
```

A bundle that reacts to it names you in `depends_on` and observes the kind (`events: observe: ["orders.order_placed"]`), then `@motet.on("orders.order_placed")` with `EventBatch[BundleEvent]` (or a `BundleEvent` subclass with a typed `data`). An event that does not fit its schema goes to that handler's dead letter and never reaches its code. In `LocalRuntime.emit`, pass `declared={"orders": ["order_placed"]}` to play that dependency, and give an event `"provenance": {"project_id": "sales"}` to see the handler run in that project (one call per project, as on a seat).

**Reacting to webhooks.** A tenant admin registers a webhook source in one of the organization's projects (Manage → Handlers → Webhook sources, or `motet webhooks create github --kind github --project default`), which gives the sender a URL (`/api/v1/events/github?tenant_id=<tenant>`) and a signing secret. Each verified delivery is an event `webhook.<source>.<type>` (`WebhookReceived`: `data.source`, `data.type`, `data.delivery_id`, `data.payload`, the parsed body):

```python
from motet_sdk import MotetContext, motet
from motet_sdk.events import EventBatch, WebhookReceived


@motet.on("webhook.github.pull_request", where={"payload.action": "opened"})
def on_pull_request(events: EventBatch[WebhookReceived], motet: MotetContext) -> None:
    for event in events:
        number = event.data.payload["number"]
        motet.state.set(f"pr:{number}", {"delivery": event.data.delivery_id})
```

The manifest observes the kinds (`events: observe: ["webhook.github.*"]`); a webhook reaches the handler in either observe scope. GitHub, Stripe and generic senders are supported; a generic sender signs with `motet_sdk.webhooks.sign_generic(secret, body)` (or test with `motet webhooks send`). A delivery the sender retries is the same event (same `event_id`), and your code never sees the signing secret.

`motet bundle lint` and `bundle check` refuse a handler whose arguments are not literals, whose kinds `events: observe` does not cover, whose `EventBatch[T]` does not fit its kinds (`MotetEvent` fits any), or whose `run_as` is not declared.
