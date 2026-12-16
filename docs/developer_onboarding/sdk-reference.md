# Motet SDK Reference

This page lists the public API you use when writing bundles. Install the SDK with `pip install motet-sdk` (or use the repo’s editable install). Your bundle's code runs in its own bundle process on its bundle seat, where every `motet.*` call is served by the seat's runtime; when you test locally or in CI, the SDK provides types, stubs and `LocalRuntime` so you can run and test commands without a full stack.

The larger topics have pages of their own:

- [Permissions, credentials and identity in a bundle](./sdk-permissions-and-credentials.md)
- [Memory and conversation search in a bundle](./sdk-memory-and-search.md)
- [Events and event handlers](./sdk-events.md)
- [The bundle manifest, exec configuration and image](./bundle-manifest-and-image.md)
- [TypeScript bundles](./typescript-bundles.md)
- [Device link](./device-link.md)

## Package version

- **`__version__`** — SDK package version (`from motet_sdk import __version__`). It matches the Motet runtime version and `motet --version`. It comes from `motet-sdk/pyproject.toml`, not from file headers. To inspect versions on a running stack (API, workers, and configured siblings), use `motet version` (`GET /api/v1/version`).

## Decorator

- **`@motet.command(...)`** — The decorator for bundle commands (`from motet_sdk import motet`). Use on functions with signature `(data: YourData, motet: MotetContext) -> ...`. In the SDK this is a no-op so you can call the function directly; in the runtime it registers the command and injects context. Optional `description=` sets the help/discovery summary; if omitted, the runtime uses the first line of the function docstring. Pass `resumable=True` to allow `suspend=True` waits in the body (see Composition below); the body must route side effects through child commands and keep composition-call order stable across re-entry — verify with `run_resume_check`. Pass `activity="Looking up orders"` to show the command as a row in the client's activity view while it runs: the runtime writes the row (`activity` frames, with your bundle as `source`) when the command starts and when it returns or raises. The label is plain text on one line, at most 80 characters, and a string literal; the decorator raises `ValueError` on a bad one and `motet bundle lint` reports it.
- **`@motet.tool(description, name=None, ...)`** — Register a bundle tool function. The tool receives `params: Dict[str, Any]` and is registered as `{bundle_id}.{name}` when loaded by the bundle loader. `description` is required (`bundle lint` refuses a tool without one). With `schema=` (a Pydantic model), every call's parameters are validated before the function runs and the function receives the model's dump, defaults filled in; parameters that do not match raise **`ToolInputError`** (`motet_sdk.motet_namespace`, a `ValueError`) naming each field, for example `tool 'notes.shout' input does not match ShoutParams: text: Field required`, and the function does not run. A seat, `LocalRuntime` and the runtime's workers all apply it. Use `resolve_current_identity()` inside the function if you need identity — see [Identity in bundle tools](./sdk-permissions-and-credentials.md#identity-in-bundle-tools). The live observation keeps the start of the result by default; optional `presentation={"observation_clip": "tail"}` keeps the end instead, for a tool whose verdict comes last; add `"observation_max_chars": <n>` when the tool already bounds its own output and that bound should be the observation ceiling, and `"offload_result": false` when the result is a view over something that already exists and must never be stored as a tool artifact. Optional `presentation={"observation_media": "image"}` attaches a stored image artifact as a vision sidecar. Optional `presentation={"drop_arguments": ["filename"]}` hides those parameters from the model schema and strips them at execution. Optional `presentation={"activity": "Looking up orders"}` names the tool's step in the client's activity view (the `label` on its `tool_execution_started` frame); without it the client shows the tool's name. The label follows the `@motet.command(activity=...)` rule: plain text on one line, at most 80 characters, and a string literal; the decorator raises `ValueError` on a bad one and `motet bundle lint` reports it.
- **`@motet.on(*kinds, where=None, batch=10, window_seconds=0, run_as=None, concurrency=1)`** — An event handler: the platform calls it with batches of the events it matches, as `(events: EventBatch[T], motet: MotetContext)`, at least once per event. See [Event handlers](./sdk-events.md#event-handlers).
- **`@motet.on_hibernate` / `@motet.on_wake`** — Lifecycle hooks: plain functions with no arguments, defined in the bundle's own modules. The worker that loaded the bundle calls `on_hibernate` hooks before its process state stops being live (a seat quiescing for a snapshot, worker shutdown) and `on_wake` hooks before it takes work again (after its startup bundle load, and after each resume from a snapshot). Close pools, keep-alive sessions and websockets, and drop secrets cached in memory, in `on_hibernate`; reopen them in `on_wake`. A snapshot keeps whatever the process holds, and a resumed process has dead sockets. Each hook runs with a timeout (`MOTET_BUNDLE_HOOK_TIMEOUT_SECONDS`, default 5); one that raises or runs long is logged and skipped, and never blocks the hibernate or the wake. Async functions work. A reload or unload drops the bundle's hooks with its code without calling them. Both `@motet.on_wake` and `@motet.on_wake()` work; test them with `run_hibernate_wake_cycle`.
- **`get_motet_context()`** — Returns the current `MotetContext` when running in the runtime; returns `None` in SDK-only mode. Prefer passing `motet` as the second argument to your command instead.
- **`resolve_current_identity(*, system_defaults=None)`** — Resolve the current principal identity from the ambient execution context. Returns an `IdentityContext` (frozen dataclass with `tenant_id`, `project_id`, `principal_id`). Raises `ValueError` when no identity is available (unless `system_defaults` is provided). Use this in `@motet.tool` functions that need to know who is calling them — see [Identity in bundle tools](./sdk-permissions-and-credentials.md#identity-in-bundle-tools) below.

## Context type

- **`MotetContext`** — Protocol (type) for the second parameter of your command. The runtime supplies a real implementation. Use it for:
  - **Identifiers:** `task_id`, `conversation_id`, `command_id`, `tenant_id`, `principal_id`, `project_id`, `metadata`, `stream_key`
  - **Resource helpers:** `memory` (store/recall/forget: the person's facts — see [Memory](./sdk-memory-and-search.md#memory) below), `tools` (execute/get/list with canonical names), `agents` (list/get/turn), `models` (list/get/infer/stream), `workflows` (list/get/run), `schedules` (create/list), `commands` (list/get/run by type), `conversations` (list/get/clear/register/rename/search — see [Conversation search](./sdk-memory-and-search.md#conversation-search) below). These delegate to the corresponding distributed commands when context exists.
  - **State:** `state` (`get` / `set` / `delete` / `keys`) is your bundle's own key-value store — see [Bundle state](#bundle-state) below.
  - **Other resources:** `vault` (your bundle's own credential space through `get_credential` / `store_credential` / `delete_credential`, the tenant's shared credentials read-only through `get_shared_credential` / `get_api_key` / `get_bearer_token` — see [Credentials and secrets](./sdk-permissions-and-credentials.md#credentials-and-secrets) below), `lockbox` (`use(entry)`: a Lockbox entry of the person the call runs as, for a tools bundle's own code — see [A person's Lockbox entry](./sdk-permissions-and-credentials.md#a-persons-lockbox-entry)), `events` (`publish`) and `artifact_store` — see [Events](./sdk-events.md#events) and [Artifacts](#artifacts) below
  - **Errors:** helpers raise on infrastructure failure. An empty list or `None` means the item is absent, not that something broke. `tools.execute` is the exception — tool-level failure is `{"status": "error", "error": ...}` so the model can see it. `tools.execute(name, params, timeout=30)` waits at most that many seconds and answers `{"status": "timeout", "error": ...}` when they pass; the tool's own run is not interrupted, and a call from inside a tool has no such limit ([Tools reference](tool-ecosystem.md), "Set timeouts in the right place"). It returns the tool's whole result, however large: one too large to pass back directly is read from the copy the platform stored, and a large result the platform does not store (a sign-in or download tool's) is `{"status": "error", ...}`. Use `motet.maybe(...)` when you want a soft `(data, error)` tuple.
  - **Composition:** `do()`, `join()`, `apply()`, `maybe()`, `dispatch()`. Each takes the child's `timeout_seconds`, `priority`, `max_retries` and `metadata` as keywords (so does `commands.run`); the platform decides who the child runs as and where. In a `resumable=True` command, `do` / `join` / `apply` / `maybe` accept `suspend=True`: the children are enqueued, the worker slot is released for the duration of the wait, and the body re-enters from a journal when they complete. Suspended commands survive worker restarts and deploys. Keep sub-second children on the default parked wait; suspend waits measured in seconds-to-minutes. `dispatch` never takes `suspend` (it already returns immediately) but is journaled in resumable bodies so replay does not re-fire it.
  - **Replay awareness:** `replaying` (bool) — True while a resumable body is fast-forwarding its journal on re-entry. The runtime already skips `stream_event` / `stream_token` / `publish_event` during replay; gate any other repeat-unsafe side effect on `if not motet.replaying:`. Always False in non-resumable commands and on the first slice.
  - **Streaming:** `ensure_stream()`, `stream_event()`, `stream_token()`, `publish_event()`
  - **Helpers:** `add_warning()`, `last_metadata`, `resolve_conversation_id()`, `log_fields()`, `observe_events()`

## What the lookups return

The `get` and `list` helpers return plain values, never the runtime's own objects:

| Call | Returns |
|---|---|
| `motet.commands.get(name)` | A `CommandHandle`, or `None` |
| `motet.commands.list(bundle_id=None)` | Command names |
| `motet.tools.get(name)` | A `ToolInfo` (`name`, `description`, `category`, `keywords`, `priority`, `json_schema`), or `None` |
| `motet.tools.list()` | A dict of tool name to `ToolInfo` |
| `motet.tools.describe(name)` | The tool as a dict of JSON values, or `None` |
| `motet.agents.list()` | A list of agent dicts |
| `motet.agents.get(agent_id)` | The agent's dict, or `None` |
| `motet.agents.turn(agent_id, messages, context=None, overrides=None)` | The turn's result. `context`: `mode`, `page_context`, `handback_tools`, `handback_tool_names`, `max_tools`, `continue_after_budget`, `prefilled_tool_calls`; `overrides`: model, `temperature`, lower limits. Any other key is refused |
| `motet.models.list(provider=None)` | A list of model dicts |
| `motet.models.get(provider, name)` | The model's dict, or `None` |
| `motet.workflows.list()` | Workflow ids |
| `motet.workflows.get(workflow_id)` | The workflow's dict, or `None` |
| `motet.schedules.list(run_as=None, status=None)` | The schedules the bundle created (as the caller, or `run_as`) |
| `motet.schedules.get(schedule_id, run_as=None)` | One of them, or `None` |

Every lookup answers for the whole tenant, wherever the bundle's code runs: on a bundle's own worker, which holds only that bundle's parts, `agents.get`, `models.list` / `get` and `workflows.list` / `get` ask a standard worker, and `commands.list` and `tools.list` include the other bundles' commands and tools.

An agent dict has `qualified_id` (`<bundle>.<agent>`, the id `motet.agents.turn` takes), `agent_id` (the bare id), `bundle_id`, `display_name`, `description`, `allowed_roles`, `selectable`, `aliases` and the agent's model and loop settings. A model dict has `provider`, `name`, `display_name`, `capabilities`, `max_output_tokens` and `released_at`. A workflow dict has `workflow_id`, `name`, `description`, `step_count`, `source`, `bundle_id`, `input_parameters`, `required_inputs`, `use_for`, `output_field` and `presentation`.

## Calling another bundle's command

A bundle imports its own commands and passes the function to `motet.do`. It cannot import another bundle's code, so it gets that command by its registered name. Everything after that line is the same:

```python
from motet_sdk import BaseCommandData, MotetContext, motet

from .summarize import SummarizeData, summarize      # this bundle's own command

class DigestData(BaseCommandData):
    topic: str
    text: str

@motet.command()
def digest(data: DigestData, motet: MotetContext) -> dict:
    """Fetch the news on a topic and summarize the text, in parallel."""
    fetch = motet.commands.get("get-news.fetch_articles")     # another bundle's command
    articles, summary = motet.join([
        (fetch, {"topic": data.topic}),
        (summarize, SummarizeData(text=data.text)),
    ])
    return {"articles": articles, "summary": summary}
```

| | This bundle's command | Another bundle's command |
|---|---|---|
| Get it | `from .summarize import summarize` | `motet.commands.get("get-news.fetch_articles")` |
| Data | The command's data class | A dict; the worker that runs the command validates it |
| `do` / `join` / `apply` / `maybe` / `dispatch` | Yes | Yes |

`motet.commands.get(name)` returns a `CommandHandle` (`name`, `description`, `schema`, `timeout_seconds`, `bundle_id`), or `None` when no command has the name. `motet.commands.run(name, data)` is the short form of `motet.do(motet.commands.get(name), data=data)`.

When both bundles are hosted (each runs on its own worker), the calling bundle names the other in its manifest, so a user's grant may travel to it:

```yaml
# manifest.yaml
depends_on:
  - get-news
```

Calls to `core` commands need no entry; another bundle's commands, tools, agents and workflows do, hosted or not. Without the entry the runtime refuses the call. `motet.commands.list()` names the commands of `core` and of every bundle the tenant has; `motet.tools.execute(name, params)` calls any of their tools.

`depends_on` also decides installs. An organization that installs your bundle without a bundle it names is refused, with the missing bundle named, until the admin installs it too (`motet deploy install --with-deps`, or "Also installs" in Manage). Uninstalling a bundle that an installed bundle names is refused the same way (`--with-dependents` removes both). So a product split into `sales` and `sales-tools`, each naming the other, installs and uninstalls as a pair. Each version you publish records the version of each bundle it names that your registry held then (`depends_on_versions` in its catalog); publish a product's bundles one after another, the one the others depend on first where they do not name each other.

**User grants and your bundle.** A command run for a user carries the platform's signed statement of which user it is for, and a seat checks it before running the command ([Identity and authorization in your code](./identity-and-authorization.md#user-grants)). Three consequences reach bundle code:

1. **A call to another hosted bundle for a user needs `depends_on`.** The grant is narrowed to your bundle when it reaches your seat, and it travels on to another bundle's seat only when your manifest names that bundle. Without the entry the call arrives without a grant, and where grants are enforced the other seat refuses it: a `CommandExecutionError` whose message says `user grant refused: missing`. The entry, not a permissions line, is the fix.
2. **A schedule holds no grant.** A stored schedule never carries one; each run is minted its own for the schedule's owner, with the roles the owner holds when it fires, or runs as the `run_as` service principal with no grant and no user. Code that needs the user who created the schedule has the owner's identity, not the user's live session.
3. **Suspend length never matters.** A grant lives 15 minutes, but a command resumed after a longer suspend gets a fresh one with the same claims before it runs. Nothing in your code refreshes or stores a grant, and `motet` never exposes one.

## Where your code runs

Nothing in the contract depends on it, but it helps to know. A bundle's commands and tools run in their own process inside the bundle's seat (the bundle is **hosted**: any bundle with commands or tools is), on the platform's interpreter for the bundle's runtime and the packages of the bundle's own image: the SDK the bundle was published with, the SDK's dependencies (pydantic, PyYAML, typing-extensions), and the packages `config/exec.yaml` `worker_requirements_path` names, if any. Nothing else is importable there: the runtime supplies the interpreter and its standard library only. That process imports your `commands/*.py` and `tools/*.py` once, keeps their module state for its life, and runs each call on a thread of its pool. The `motet` your command receives there is the SDK's own `RemoteMotetContext`: every helper call crosses to the seat's runtime, which serves it with the command's real context, so `motet.state`, `motet.do`, `motet.tools.execute` and the rest behave as the contract says, at the cost of one round trip per call (keep chatty loops of state or memory calls in mind). What comes back keeps its type: a failed child is `CommandExecutionError`, a call outside your `permissions` block is `PermissionError`, and an exception your code raises reaches the caller under its own name. `get_motet_context()` works in your tools and helper functions in both places. Every call has its own thread. The process holds no lease, key or database connection, so the only way to the tenant's data is through `motet`; and the process has no network of its own. Outbound HTTP and HTTPS go through a proxy the runtime serves, set in `HTTP_PROXY` / `HTTPS_PROXY`, which `requests`, `httpx` and `urllib` use without any code of yours; it reaches public internet addresses only. A client that ignores those variables, or a protocol other than HTTP and TLS, has no route out. `motet.observe_events` delivers events on a thread of your process, and your `custom_filter` runs there; a subscription you leave open ends with the call.

## Bundle state

`motet.state` stores JSON values under string keys for your bundle. Nothing in it is visible to another bundle or another tenant.

```python
from motet_sdk import BaseCommandData, MotetContext, motet

class SavePlanData(BaseCommandData):
    plan: dict

@motet.command()
def save_plan(data: SavePlanData, motet: MotetContext) -> dict:
    """Save this conversation's plan."""
    motet.state.set("plan", data.plan, scope="conversation")
    motet.state.set("last_saved_by", motet.principal_id)
    return {"keys": motet.state.keys(scope="conversation")}
```

| Method | Returns |
|---|---|
| `get(key, scope="project")` | The value, or `None` when the key holds nothing |
| `set(key, value, ttl_seconds=None, scope="project", if_absent=False)` | `True` when the value was stored; `value` must be JSON-serializable and at most 256 KB as JSON (`ValueError` otherwise; store larger data as an artifact and keep its id). `if_absent=True` stores only when the key holds nothing, atomically — a claim or a lock |
| `delete(key, scope="project")` | `True` when the key held a value |
| `keys(prefix="", scope="project")` | The scope's keys that start with `prefix`, sorted |

`scope` names who shares the value:

| Scope | Shared by |
|---|---|
| `"namespace"` | Every project in the tenant, and every bundle in your namespace |
| `"project"` (default) | One project |
| `"user"` | One user in one project |
| `"conversation"` | One conversation |

The project, user and conversation come from the command's identity, so a key names only the value. A scope whose id the command lacks raises `ValueError` — a scheduled command has no conversation, for example. `"conversation"` state always expires: without `ttl_seconds` it lasts 30 days. A key is at most 512 characters. On a seat, values are encrypted under your tenant's key and kept durably: they survive a loss of the working store. `MockMotetContext` and `LocalRuntime` apply the same key and size rules. State belongs to your namespace, not to one bundle: the bundles of one product (its `tools` bundle and its `app` bundle, say) read and write the same values. Inside a `@motet.tool` function, `get_motet_context().state` is the state of the tool's namespace.

## Model inference and streaming

Registered providers and flagship ids: [Supported models](./supported-models.md).

From a bundle command, call the models helper. It runs the canonical model commands (`core.model_inference`, `core.model_stream`):

- **`motet.models.infer(provider, model_name, messages, ...)`** — non-streaming inference; returns a dict with `content`, `finish_reason`, usage, etc.
- **`motet.models.stream(provider, model_name, messages, ...)`** — streaming; the model's tokens are written to the task stream as they arrive, and the call returns the final result.

For **structured output** (e.g. generative UI or any JSON-schema-constrained response), set `output_contract` in the data of `core.model_inference` or `core.model_stream`, run by name: `motet.commands.run("core.model_inference", {"messages": [...], "output_contract": {...}})`. The runtime maps it to each provider's native mechanism — JSON-schema-constrained decoding for local models, `response_format` for OpenAI Chat Completions and Moonshot, `text.format` for OpenAI Responses, `response_json_schema` for Gemini, tool-forcing for Anthropic — and degrades gracefully when a model can't enforce it.

Pass `temperature`, `max_tokens`, `stop`, `enable_thinking`, `reasoning_effort`, `tools`, `request_context` and `model_settings` as keyword arguments (`infer` also takes `stream`). Every helper names its options: a keyword a helper does not name is a `TypeError` in your process, before anything reaches the platform, and the seat's runtime refuses an upcall that carries one. To compose a model call with other commands, get its handle: `motet.commands.get("core.model_inference")`.

## Streaming

A command writes to the stream its caller is reading:

```python
from motet_sdk import BaseCommandData, MotetContext, motet

class ReportData(BaseCommandData):
    sections: list[str]

@motet.command()
def write_report(data: ReportData, motet: MotetContext) -> dict:
    """Write the report section by section, streaming progress."""
    for index, section in enumerate(data.sections, start=1):
        motet.stream_event("progress", step=index, total=len(data.sections))
        motet.stream_token(f"## {section}\n")
    return {"sections": len(data.sections)}
```

| Call | What it does |
|---|---|
| `stream_token(token)` | Appends text to the response the user sees; tokens are batched before they are written |
| `tool_output(text, stream="stdout")` | In a tool, shows live output on the tool call's card while it runs (`"stdout"` or `"stderr"`); the model never sees it and the tool's result is unchanged. Sent about every quarter second, a piece keeps its last 4 KiB, and a call's output stops at 1 MiB. Outside a tool call it goes nowhere. `MockMotetContext.tool_outputs` and `motet bundle run` show what a card would get |
| `stream_event(event_type, **fields)` | Writes a structured event to the stream (progress, status, a custom type). A caller watching the task's stream (`GET /api/v1/tasks/{task_id}/events`) receives it by that name with its fields; the chat stream forwards only its documented events. Name it `^[a-z][a-z0-9_.]*$` and not after a documented event or one of the runtime's own (`agentic_loop_*`, `agent_turn_*`, `command_*`): those raise `PermissionError` (`motet_sdk.streams`) |
| `ensure_stream(ttl_seconds=3600)` | Sets the stream's TTL, from a minute to a day; the command's later events keep it, refreshing it within a quarter of the TTL (a minute at most). Without it, events keep a one-hour TTL the same way |
| `motet.models.stream(...)` | Streams the model's tokens to the same stream; they do not pass through your command |

The stream is the task's response stream unless the command was given another `stream_key`, which is written as `{tenant}:stream:{key}`; naming another task's response stream raises `PermissionError`. `MockMotetContext(bundle_id=...)` and `motet bundle run` apply the same rules as a seat. While a resumable command replays, `stream_token`, `stream_event` and `publish_event` do nothing, so output is not repeated.

## Artifacts

`motet.artifact_store` stores and reads payloads for the command's tenant, project and user:

```python
artifact_id = motet.artifact_store.put(
    b"# Notes\n...",
    content_type="text/markdown",
    kind="user_upload",
    metadata={"tags": ["notes"], "conversation_id": motet.conversation_id},
)
meta = motet.artifact_store.get_metadata(artifact_id)      # ArtifactMetadata
first_kb = motet.artifact_store.get_range(artifact_id, 0, 1023)
```

| Method | Returns |
|---|---|
| `put(payload, content_type="application/json", metadata=None, ttl_seconds=None, kind="unknown", source_artifact_id=None)` | The new artifact's id; `payload` is bytes, str or a dict |
| `get(artifact_id)` | The payload as stored, or `None` |
| `get_range(artifact_id, start, end)` | The bytes from `start` to `end` inclusive, or `None` |
| `get_metadata(artifact_id)` | `ArtifactMetadata`, or `None` |
| `update_metadata(artifact_id, metadata_patch)` | The updated `ArtifactMetadata`, or `None` |
| `list(kind=None, conversation_id=None, source_artifact_id=None, limit=50, offset=0)` | A list of `ArtifactMetadata` |
| `delete(artifact_id)` | `True` when it deleted the artifact |
| `find_derived(source_artifact_id, kind)` | The first artifact of `kind` derived from the source, or `None` |

`None` or `False` means the artifact does not exist or belongs to another identity. `ArtifactMetadata` has `id`, `kind`, `content_type`, `bytes`, `checksum_sha256`, `created_at`, `expires_at`, `source_artifact_id`, `tenant_id`, `principal_id`, `project_id`, `payload_format` and the `metadata` bag. To have an artifact indexed for search, create it with `motet.commands.run("core.create_artifact", {...})`.

## Concurrency

Use **concurrency primitives** from the SDK (`WorkerLock`, `worker_sleep`, `WorkerExecutor`, …) so command and bundle code does not branch on pool type. A bundle's calls run on its bundle process's thread pool, and the SDK provides these names on stdlib threading (locks are threading; `WorkerLocal` is contextvars), the same in the bundle process, `LocalRuntime` and tests.

Import from the package or the submodule:

- **`from motet_sdk import WorkerLock, worker_sleep, WorkerExecutor`**
- **`from motet_sdk.concurrency import WorkerLock, WorkerRLock, WorkerEvent, WorkerSemaphore, WorkerLocal, WorkerThread, WorkerExecutor, worker_sleep, run_async_safe, run_blocking_io`**

Use these instead of `threading.Lock`, `time.sleep`, or `ThreadPoolExecutor` in bundle code. Use **`run_async_safe(coro)`** to run async code from sync command code (e.g. `httpx.AsyncClient`, Playwright). Use **`run_blocking_io(fn, ...)`** only for sync libraries with no async client.

Do not hold `WorkerLock` across `motet.do`, `worker_sleep`, `run_async_safe`, or an SDK call — it is `threading.Lock` and will deadlock the worker if another command blocks on the same lock. Unconverted blocking I/O on a command portal freezes every in-flight task; prefer `run_async_safe`.

Example (lock + async HTTP):

```python
from motet_sdk.concurrency import WorkerLock, worker_sleep, run_async_safe

# Sync: lock only around in-memory work, then sleep after release
shared = {}
lock = WorkerLock()
with lock:
    shared["n"] = shared.get("n", 0) + 1
worker_sleep(0.1)

# Async from sync command (e.g. inside a @motet.command)
async def fetch(url: str):
    async with httpx.AsyncClient() as client:
        return (await client.get(url)).json()

data = run_async_safe(fetch("https://api.example.com/data"))
```

For in-process fan-out, prefer **`WorkerExecutor`** over importing `ThreadPoolExecutor` directly. See [Concurrency Primitives](./concurrency-primitives.md#workerexecutor---pool-aware-concurrent-execution).

```python
from motet_sdk.concurrency import WorkerExecutor

with WorkerExecutor(max_workers=20) as executor:
    results = list(executor.map(process_item, items))
```

## Components

A bundle is its own routing component (`bundle:<id>`): its commands, tools and event handlers run on its bundle seat, so `@motet.command` takes no routing arguments (lint and publish refuse routing keywords such as `preferred_pool_type`). Work in another component goes through the core tool or command in it: `motet.tools.execute("core.device_shell", ...)` runs on the person's device, and a media command the manifest lists under `permissions.commands` runs on the tenant's media seat. `CommandMetadata.component` (on `motet.last_metadata`) names the component a child command belonged to.

## Models

- **`IdentityContext`** — Frozen dataclass carrying `tenant_id`, `project_id`, and `principal_id`. Returned by `resolve_current_identity()`. Use it directly when constructing `system_defaults` for system-scoped tools.
- **`BaseCommandData`** — Base Pydantic model for command input. Subclass it and add your fields (e.g. `message: str`). The runtime may add fields like `conversation_history`; your subclass can ignore them or use them.
- **`CommandError`** — Structured error type (`type`, `message`, `details`, `recoverable`, `retry_recommended`) for building or parsing error responses.
- **`CommandMetadata`** — Execution metadata (`command_id`, `command_type`, `execution_time_ms`, `worker_id`, `component`, etc.) for observability. `spend_usd` is the estimated USD of the priced model calls the command and the commands it waited for made; it is absent when none was priced.
- **`CommandExecutionError`** — Raised by `motet.do()` when a child command fails. Catch this in bundle commands; the runtime raises the same class (`from motet_sdk import CommandExecutionError`).
- **`GatherExecutionError`** — Raised by `motet.join()` when parallel execution fails. `partial_results` is the same unwrapped list a successful join would have returned (domain data per child, or `{_error: True, ...}`).
- **`ApplyExecutionError`** — Raised by `motet.apply()` when every batch item fails.

## Testing

- **`MockMotetContext`** — Test double for `MotetContext`. Construct it with the IDs and resources you need (`memory`, `tools`, `models`, `agents`, `workflows`, `schedules`, `commands`, `conversations`, `vault`, `lockbox`, `events`, `artifact_store`); override `do`, `join`, `apply`, `maybe` (or other methods) in tests to stub sub-commands. Resources you do not pass stay `None`, so a command reaching for one it was not given fails in the test instead of silently no-opping (`lockbox` is an empty `MemoryLockbox`, which answers `needs_connection`). `state` is the exception: it defaults to an in-memory `MemoryState` that behaves as the runtime's does. Pass one `MemoryState` (from `motet_sdk.testing`) to several contexts to test state shared between commands. The mock keeps what a command streams and publishes in `stream_events`, `stream_tokens`, `tool_outputs` (a tool's live output, as its card would show it) and `published_events`; a published event is recorded with the mock's `tenant_id`, and one naming another tenant raises `PermissionError`, as in the runtime. `MemoryFacts`, `MemoryConversations`, `MemoryArtifactStore` and `RecordingEventBus` (from `motet_sdk.testing`) are working doubles for `memory`, `conversations`, `artifact_store` and `event_bus`. Use it when unit-testing bundle commands without a running Motet runtime.

```python
from unittest.mock import Mock
from motet_sdk.testing import MockMotetContext

motet = MockMotetContext(
    models=Mock(infer=Mock(return_value={"content": "generated text"})),
    tools=Mock(execute=Mock(return_value={"main_content": "page text"})),
)
result = my_command(MyData(query="x"), motet)
```

A worked example lives in `tests/unit/bundles/test_deep_research_bundle.py`, which tests the `deep-research` example bundle's commands with mocked LLM and tool resources and `MockMotetContext`'s in-memory `state`.

- **`LocalRuntime(bundle_dir, *, launcher="plain", fresh=False, stubs=None, models="stub", ...)`** — Runs your bundle as a seat runs it, with no platform: its bundle process (`launcher="plain"`, or `"in-process"` for speed) against a stand-in for the seat's runtime that answers every `motet` call from local fakes, applies your manifest's `permissions` with the seat's own policy, sends HTTP(S) through the seat's egress rule (public addresses only), and checks every message against the process interface. `call(name, data)` returns a `RunResult` (`data`, `error`, `upcalls`, `refusals`); `emit(*events)` delivers events to your `@motet.on` handlers with the platform's rules (the handlers it would subscribe, their kinds, `where` and observe scope; one batch per handler) and returns one `RunResult` per handler called; `report()` has the rest (warnings, logs, published events, violations, the state). `state` lives in `.motet/state.json` unless `fresh=True`; `.motet/vault.json` stands in for the vault: its `credentials` hold values under the ids a seat reads (your space as `bundle:{bundle}:{name}`, a secret as `{"value": "..."}` there, per-user values as `bundle:{bundle}:user:local-user:{name}`, shared credentials under their own names) and `api_keys` / `bearer_tokens` / `oauth_tokens` hold the shared values by service; a required secret that is missing raises `BundleSecretMissing`, and a platform credential or tenant encryption key is refused with the `PermissionError` a seat raises even when `vault.json` holds it and `credentials` is `["*"]`; another bundle's commands and `core.*` calls are refused as in a seat unless `stubs={"name": answer}` answers them; models are a deterministic stub unless `models="key"`. Use it in your bundle's tests:

```python
from motet_sdk.testing import LocalRuntime

def test_probe_is_refused_what_the_manifest_does_not_name(tmp_path):
    with LocalRuntime("bundles/local-probe", launcher="in-process", fresh=True) as rt:
        run = rt.call("probe", {"text": "hi"})
        assert run.ok and run.data["shouted"] == "HI"
        assert [u.method for u in run.refusals] == ["tools.execute"]
        assert rt.report()["violations"] == []
```

`motet bundle run NAME [PATH]` does the same from the shell, by default in your bundle's image the way a Docker seat runs it (two containers: the stand-in and your bundle process with no network but the proxy, as `nobody`, read-only, with the seat's limits): `--data '{...}'`, `--fresh`, `--stub NAME=answer.json`, `--models key`, `--json`; `--in-process` runs it in your interpreter (fast; nothing of the image or sandbox) and `--no-container` starts the process on your interpreter.

- **`run_resume_check(command, data, *, child_results=None, child_executor=None, base_context=None, max_resumes=50)`** — Harness for `resumable=True` commands: forces every `suspend=True` composition call through an in-memory suspend/resume cycle, re-entering the body from the top against a recorded journal — the same discipline the runtime applies. Fails with **`ResumeCheckError`** when re-entry diverges from the recording (unstable call order) or a child would execute twice; returns a **`ResumeCheckReport`** (`resume_count`, `journal_entries`, `child_executions`, `result`). The harness context implements `motet.replaying`, so a body that gates side effects on it can assert they fire exactly once across all simulated slices. The command function must accept the context as its second parameter. Children execute via `child_results` (canned results keyed by child command label), a `child_executor` callable, or by calling the child function directly. Run it in the bundle's unit tests so a contract violation fails in CI instead of stranding a suspended command.

<!-- docs-validate: skip -->
```python
from motet_sdk import run_resume_check

def test_my_command_is_resume_safe():
    report = run_resume_check(
        my_command,
        MyData(query="x"),
        child_results={"fetch_page": {"content": "..."}},
    )
    assert report.resume_count >= 1
```

- **`run_hibernate_wake_cycle(*, clear=False)`** — Calls every recorded `@motet.on_hibernate` hook, then every `@motet.on_wake` hook, as a worker does around a snapshot. Import the modules that define the hooks first. A hook that raises fails the test. Returns the names called, by kind.

```python
from motet_sdk import run_hibernate_wake_cycle

import my_bundle.commands.search  # defines the hooks

def test_the_pool_survives_a_snapshot():
    called = run_hibernate_wake_cycle(clear=True)
    assert called["on_wake"] == ["open_pool"]
```

- **`motet_sdk.tool_description`** — The check `motet bundle lint` runs on `@motet.tool`. `description_problems(text)` lists what a tool description is missing: when to use it, when not to, what it returns (it looks for cue words such as "Use when", "Do not", "Returns"), or length. `undescribed_parameters(schema)` lists JSON-schema properties with no description. `wire_tool_references(text)` finds tool names written in the provider form (`core__memory_store`); write `canonical_name(...)` of each instead (`core.memory_store`), since Motet converts known tool names for the model. `model_tool_name(name)` (also `from motet_sdk import model_tool_name`) gives the name the model's tool list shows; use it when a string your tool returns names another tool, since results reach the model as written. Standard library only.

```python
from motet_sdk.tool_description import description_problems, undescribed_parameters

from my_bundle.tools.lookup import LOOKUP_DESCRIPTION, LookupParams

def test_lookup_tool_text_is_complete():
    assert description_problems(LOOKUP_DESCRIPTION) == []
    assert undescribed_parameters(LookupParams.model_json_schema()) == []
```

## Example

```python
from motet_sdk import motet, MotetContext, BaseCommandData
from pydantic import Field

class MyData(BaseCommandData):
    query: str = Field(..., description="Search query")

@motet.command(timeout_seconds=60)
def my_command(data: MyData, motet: MotetContext):
    """Answer the query with a model."""
    response = motet.models.infer(
        "openai",
        "gpt-4o-mini",
        [{"role": "user", "content": data.query}],
    )
    answer = response.get("content", "")
    return {"answer": answer}
```

## CLI

The same package provides **`motet`** (`motet_sdk.cli`) for bundle and local workflows: `bundle init`, `bundle lint`, `bundle check`, `bundle run`, `bundle test`, `bundle hot-deploy`, `local up`, `local down`, `local status`, etc. `pip install "motet-sdk[cli]"` is enough for all of it: the CLI never imports the Motet runtime, and every group that reads a stack does so over its API. `bundle init` scaffolds a hosted bundle a tenant can publish (a manifest with `permissions: {}`, `config/exec.yaml` with `worker_requirements_path: worker/requirements.txt`, an example command and tool, and tests). Every command exits non-zero on failure, and with `--json` prints its answer, or `{"ok": false, "error": {"kind", "message", ...}}`, on stdout ([Machine-readable output](./motet-cli-reference.md#machine-readable-output)). **`motet chat`** calls `POST /api/v1/chat`, persists `conversation_id` in `~/.motet/config.json` between runs, supports **`--provider`**, **`--model-name`**, and **`--model-profile`** (merged into request `overrides` as `model_provider`, `model_name`, and `model_profile_name`). The agent searches the person's files itself, so there are no file-scope flags. To connect your machine as a **device** your agents can use, install the device runtime (`pip install motet-device`) and use **`motet device`**: `register` (with **`--share`** for each folder and **`--exec`**, **`--clipboard`**, **`--processes`** for what else it may do), `configure` to change that, `start` / `stop` / `status` / `logs`, plus `list` and `revoke`. Full walkthrough: [Connect your machine as a device](./connect-your-machine-as-a-device.md). Command list: [Motet CLI Reference](./motet-cli-reference.md#devices-device).
