# agent-watch (example bundle)

agent-watch watches what a tenant's agents do and raises an incident when
a tool keeps failing. It counts failed tool runs per tool, opens an
incident when a tool crosses a threshold, asks a model for a short
diagnosis and keeps it as a markdown note. It also takes alerts from
outside monitoring through a webhook. Any agent can then answer "what is
broken right now?" with its `incidents` tool.

It is the SDK's worked example of event handlers: nothing polls, and no
command has to be running. The platform matches each event to a handler
before anything wakes, then calls the handler with a batch.

## How it fits together

```mermaid
flowchart LR
    F["core.tool_execution_failed<br/>(any user's tool run)"] --> T["tally_failures<br/>batch 50, 30 s window"]
    W["webhook.alerts.*<br/>severity critical or warning"] --> A["take_alert"]
    T -- "threshold crossed" --> D(["agent-watch.tool_degraded"])
    A -- "critical, names a tool" --> D
    D --> G["diagnose<br/>runs as agent-watch/bot"]
    G --> M["models.infer"]
    G --> N["incident note<br/>(markdown artifact)"]
    S[("bundle state<br/>incidents, failures, alerts")]
    T --- S
    A --- S
    G --- S
    I["tool agent-watch.incidents"] --- S
    R["command agent-watch.resolve_incident"] --> X(["agent-watch.incident_resolved"])
    R --- S
```

## What it shows

| Piece | SDK feature |
|---|---|
| `tally_failures` on `core.tool_execution_failed` | A handler on a platform event, `batch` and `window_seconds`, `observe_scope: tenant` so it sees every user's tool runs |
| `seen:<event_id>` claims in state | At-least-once delivery handled with `state.set(..., if_absent=True)`, so a redelivered batch counts once |
| `agent-watch.tool_degraded` | A declared event with a JSON Schema (`schemas/tool_degraded.json`) that other bundles can subscribe to |
| `diagnose` on the bundle's own event | Handlers chained through an event, `run_as` a service principal, `models.infer`, `artifact_store.put` |
| `take_alert` on `webhook.alerts.*` | A webhook handler with a `where` filter: info alerts never wake it |
| `incidents` tool | A tool reading the state the handlers keep, through `get_motet_context().state` |
| `resolve_incident`, `configure` commands | Ordinary commands beside handlers, and settings changed per tenant with no republish |
| `tests/test_agent_watch.py` | Every handler, command and tool tested with `LocalRuntime.emit` and `call`, with no stack |

## Files

| Path | Contents |
|---|---|
| `manifest.yaml` | Name, `run_as`, and permissions: `models: infer`, `artifacts: own`, the observed kinds, the declared events |
| `config/exec.yaml`, `worker/requirements.txt` | Makes the bundle hosted (its code runs on the tenant's bundle seat). It needs no packages beyond the SDK |
| `commands/watch.py` | The three handlers |
| `commands/manage.py` | `configure` and `resolve_incident` |
| `commands/_incidents.py` | The incident record in bundle state, shared by the handlers, the commands and the tool |
| `tools/incidents.py` | The `incidents` tool |
| `schemas/` | JSON Schemas of the two declared events |
| `tests/` | The bundle's own tests |

## Run it locally

The tests play the platform with `LocalRuntime`: `emit` delivers events to
the handlers with the platform's matching rules (kinds, `where`, observe
scope), and an event a handler publishes is fed back with another `emit`.

```bash
pytest motet-sdk/examples/bundles/agent-watch/tests -q
motet bundle lint motet-sdk/examples/bundles/agent-watch
motet bundle check motet-sdk/examples/bundles/agent-watch       # builds the worker image; needs Docker
motet bundle test motet-sdk/examples/bundles/agent-watch        # the tests, inside that image
```

Models are a deterministic stub in `LocalRuntime`, so the diagnosis reads
`[stub ...]`. Pass `models="key"` to `LocalRuntime` to use your own
provider key.

## Use it on a tenant

1. Publish it as the tenant's admin, then install the version the publish
   names (Manage, Bundles, Packages, or `motet deploy install`):

   ```bash
   motet deploy dir-deploy motet-sdk/examples/bundles/agent-watch
   ```

   The install screen shows what it asks for: every tool run in the
   tenant (`observe_scope: tenant`), model inference, its own artifacts,
   and the service principal `agent-watch/bot`.

2. Optionally, tune it. The defaults are 5 failures in 600 seconds, and
   `openai` / `gpt-4o-mini` for the diagnosis:

   ```bash
   motet command run agent-watch.configure --data '{"threshold": 3, "provider": "anthropic", "model_name": "claude-haiku-4-5-20251001"}'
   ```

3. To take outside alerts, register a generic webhook source named
   `alerts` and point your monitoring at the URL it prints. Save the
   secret it shows; it is shown once:

   ```bash
   motet webhooks create alerts --kind generic --description "Monitoring alerts for agent-watch"
   motet webhooks send alerts --tenant-id acme --secret whsec_... --type firing \
     --data '{"title": "Salesforce login failing", "severity": "critical", "tool": "mcp.salesforce.query"}'
   ```

   A delivery's body is the alert: `title`, `severity` (`critical`,
   `warning`; anything else is filtered out before the handler wakes) and,
   optionally, `tool`, the tool it is about. A critical alert that names
   a tool opens an incident at once.

4. Watch it in Manage, Handlers: each handler, what it receives, its
   delivered and failed counts, and its dead letter. A handler that raises
   (a model call with no key, for example) is tried three times, then its
   batch waits in the dead letter for a replay.

Ask any agent "what is broken right now?". It finds `agent-watch.incidents`
and answers from the open incidents and their diagnoses. Close one with
`agent-watch.resolve_incident` (`tool_name`, `note`), which publishes
`agent-watch.incident_resolved` for any bundle that follows it.

## Following agent-watch from another bundle

Another bundle can act on the incidents, for example to post them to a
chat channel. It names agent-watch in `depends_on`, observes the kind, and
subscribes:

```yaml
# manifest.yaml of bundle "notify"
depends_on: ["agent-watch"]
permissions:
  events:
    observe: ["agent-watch.tool_degraded", "agent-watch.incident_resolved"]
```

```python
from motet_sdk import MotetContext, motet
from motet_sdk.events import BundleEvent, EventBatch


@motet.on("agent-watch.tool_degraded")
def tell_the_channel(events: EventBatch[BundleEvent], motet: MotetContext) -> None:
    for event in events:
        motet.state.set(f"told:{event.data['incident_id']}", True)
```

The platform checks each event against agent-watch's declared schema
before it reaches the subscriber.

## Limits

- A `failed` event carries the error's type, not its message, so the
  diagnosis works from failure counts, error types and outside alerts.
- Incidents are kept per tool: the latest one, open or resolved. A tool
  that crosses the threshold again after a resolve opens a new incident.
- The handlers run one batch at a time (`concurrency` 1), which keeps the
  read-modify-write updates of the state in order.
