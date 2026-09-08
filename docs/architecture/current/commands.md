# Commands / envelope

Commands are the only unit of work. A command is created with serializable data, routed to a worker that advertises the required capabilities, executed, and wrapped in one envelope.

## Write a command

Prefer `@motet.command` (namespaced decorator). `@distributed_command` is a supported alias.

```python
from motet import motet
from motet.core.commands.decorator import MotetContext
from pydantic import BaseModel, Field

class MyCommandData(BaseModel):
    input_value: str = Field(..., description="Input description")

@motet.command(
    timeout_seconds=60,
    required_capabilities=[WorkerCapability.TOOL_EXECUTION],
)
def my_command(data: MyCommandData, motet: MotetContext) -> dict:
    return {"result": motet.tools.execute("core.web_search", {"query": "Motet"})}
```

Bundle commands default to a dedicated thread pool. Set `on_loop=True` only when the body never blocks (no `requests.get`, no `WorkerLock` across `motet.do`). Core commands stay on the Taskiq portal. `@motet.tool(on_loop=True)` is the matching opt-in for bundle tools; otherwise `_execute_tool_only` wraps them in `run_blocking_io`.

- Command functions return **domain data** or **raise**. They do not build a response envelope.
- The decorator always wraps `BaseCommandResponse`.
- Keep class-based `DistributedCommand` for infrastructure primitives (`Gather`, `Dispatch`, `Map`) and for orchestration that is still a class (`agent_turn`, workflow execution).

## Envelope

One wrap, one unwrap:

```text
command function     →  domain value T, or raise
decorator / Gather / Map / Dispatch  →  always BaseCommandResponse[T]
Redis JSON           →  model_dump of that object
do / join / apply / maybe  →  T, or CommandExecutionError
```

Unwrap is `BaseCommandResponse.model_validate`. A domain payload that happens to contain `status: "completed"` (workflows) is **data**, not a failed envelope.

`motet.add_warning()` and `motet.last_metadata` are the author surface for warnings and metadata. Do not return `create_response` / `create_error` from command bodies.

## Public composition

| Helper | Role |
|---|---|
| `motet.do(cmd, data)` | Sequential; unwrap or raise |
| `motet.join([...])` | Different commands in parallel; unwrap all |
| `motet.apply(cmd, inputs)` | Same command, many inputs; unwrap |
| `motet.maybe(cmd, data)` | Optional: `(data, error)` |
| `motet.dispatch([...])` | Fire-and-forget; command ids |

`call` / `gather` / `map` are **transport** used by those helpers. Do not call them from command bodies.

All sub-operations go through `global_invoker` (or `motet.do` / helpers, which use it). Commands compose other commands; they do not reach around the invoker.

## Suspending waits

Default waits **park** (the slice stays live and holds its slot). Inside `@motet.command(resumable=True)`, `do` / `join` / `apply` / `maybe` accept `suspend=True`: children are enqueued, continuation state persists to Redis, and the slice ends — slot, park connection, and (thread-side) pool thread released. On child completion the body **re-enters from the top**; journaled composition calls replay their recorded results (`cmd:journal:{id}`, hydrated from `cmd:outcome`), a recorded error raises at the same call site, and sequence/type divergence fails closed. `dispatch` is journaled in resumable bodies and never takes `suspend`.

Invariants:

- Completion is a command fact, not a slice fact: resume slices reuse the first slice's Taskiq task id, so only the finishing slice persists an outcome and wakes the waiter. Suspended slice returns skip outcome persistence, completion events, and the middleware wait-outcome synthesizer.
- Suspended `join` / `apply` use the continuation node's barrier — no `GatherCommand` / `MapCommand` slice. The resume synthesizes a gather-shaped envelope so typed unwrap is unchanged.
- Exactly-once: resume enqueue and slice start are epoch-claimed; stale deliveries drop without executing the body.
- Authoring contract (enforced by `motet_sdk.run_resume_check`): side effects go through commands; control flow between waits does not branch on unjournaled inputs. `suspend=True` outside a resumable command raises.
- `resumable` is orthogonal to `on_loop`. `WorkerLock`s and `observe_events` subscriptions do not span a suspend point.
- Replay is emit-silent: `motet.replaying` is True while re-entry fast-forwards the journal, and `stream_event` / `stream_token` / `publish_event` drop during it — glue between journaled calls re-runs on every slice without duplicating events. Code after the last journaled call is live (`replaying` False). Bodies with other replay-unsafe effects check the property directly.
- `CommandSuspended` derives from `BaseException`: a body's `except Exception` (e.g. model-call error handling) cannot intercept a suspension; the decorator catches it explicitly.
- Turn-shaped long waits (`agent_turn`, spawn `agent_loop`, and the `core.spawn_agents` tool barrier hosted by `tool_execution`) pass `suspend=True` when `MOTET_TURN_SUSPEND_WAITS` is on (local compose and EC2 default on; `0` / `off` parks). Real work (`model_stream`, a browser fetch) still occupies a slot. Workflow step waits (`workflow_execution` / `resume_workflow`) use the same pattern behind `MOTET_WORKFLOW_SUSPEND_WAITS`. Domain `PAUSED` (handback / elicitation / operator) still completes the command.
- Manage task-flow colors nodes by command family. Live status is a chip plus border on the same `command_id` node: blue dashed executing vs purple dashed suspended (`resume_epoch` on the chip). Duration for a wait is shown as waiting. Workers **Active** is slot occupancy and does not count a suspended parent.

## MotetContext

Resource access: `motet.memory`, `motet.tools`, `motet.vault`, `motet.redis`, `motet.event_bus`, `motet.artifact_store`.

`motet.vault` is a bound helper. `get_credential("openai_api_key")` uses this command’s `tenant_id` / `principal_id` / `motet_id`. Do not pass a context object, tenant, or principal. The process-wide vault client stays for runtime internals that already hold a `CommandContext`.

Helpers (single operations that delegate to the matching command): `motet.models`, `motet.agents`, `motet.workflows`, `motet.schedules`, `motet.commands`, `motet.conversations`.

Absence is data; failure is not. List and recall reads raise on infrastructure failure — an empty list means none exist. Writes raise `CommandExecutionError` instead of zero-count dicts. `get` returns `None` only for a lookup miss. `tools.execute` is the exception: tool-level failure is the observation dict `{"status": "error", "error": ...}`; transport errors raise. `agents.list` may fall back to local discovery after a command-transport failure (logged). Callers that want a soft read use `motet.maybe`.

`motet.stack` and `motet.distributed_context` exist on the runtime object for internals. They are not part of the SDK Protocol.

There is no `motet.llm` or `motet.agent`. Model work is `model_inference` / `model_stream`. Bundle authors import from `motet_sdk`; the runtime injects implementations in `bundle_reload.py`.

Identity on the context: `command_id`, `task_id`, `conversation_id`, `tenant_id`, `principal_id`. Nested `join` / `apply` children each have their own MotetContext (`WorkerLocal` is contextvars) so siblings on the same worker thread do not share identity. Builtin tools that need conversation, task, or schedule fields read `get_tool_execution_context()` (MotetContext). They do not write those fields onto the process-wide MotetStack.

## Paths

- Decorator and context: `motet/core/commands/decorator.py`, `motet/core/commands/context/` (`motet_context.py` is a compatibility shim)
- Continuation (journal, node, sweeper): `motet/core/commands/continuation.py`; harness: `motet-sdk/src/motet_sdk/resume_check.py`
- Envelope: `motet/core/commands/response_models.py`
- Invoker: `motet/core/workers/command_invoker.py` (`global_invoker`)
- SDK contract: `motet-sdk/src/motet_sdk/context.py`, `__init__.py`
