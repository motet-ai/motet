# Distributed Command System

For a developer who writes commands, in a bundle or in the runtime. Commands are the only unit of work in Motet. This page covers how one executes, what it can reach, and how they compose.

```mermaid
sequenceDiagram
    participant Client
    participant Orchestrator
    participant Router
    participant Redis
    participant Worker
    participant Result

    Client->>Orchestrator: Create Command
    Orchestrator->>Router: Route Command
    Router->>Redis: Serialize & Enqueue
    Redis->>Worker: Deliver Task
    Worker->>Worker: Deserialize & Execute
    Worker->>Worker: Access Resources (MotetContext)
    Worker->>Worker: Execute Logic
    Worker->>Redis: Store Result
    Redis->>Orchestrator: Return Result
    Orchestrator->>Client: Return Response
```

## How a command executes

A command is created with its data, routed to a worker that serves its component, serialized onto a Redis queue, executed, and its result written back for the caller to collect.

Two consequences follow from that path. Command data must be serializable, because it crosses a queue. And the round trip costs milliseconds to tens of milliseconds, which is negligible beside a model call and significant beside a function call.

What this buys you is that scaling is an operational decision rather than a rewrite: add workers and throughput rises, because nothing in a command body knows how many exist. Worker failures stay contained to the command that was running, and retries and timeouts are per-call parameters rather than something you build.

## What a command looks like

```python
from motet_sdk import motet, MotetContext, BaseCommandData
from pydantic import Field
from typing import Dict, Any

class MyCommandData(BaseCommandData):
    """Command input data."""
    input_value: str = Field(..., description="Input description")

@motet.command(timeout_seconds=60)
def my_command(data: MyCommandData, motet: MotetContext) -> Dict[str, Any]:
    """
    Command description.

    Args:
        data: Command parameters
        motet: Resource access

    Returns:
        Command results
    """
    # Access resources
    tools = motet.tools
    memory = motet.memory

    # Execute logic (use canonical tool name: core.* for built-ins, mcp.* for MCP)
    result = tools.execute("core.web_search", {"query": "Motet"})

    # Return data (automatically wrapped in standard response format)
    return {"result": result}
```

Three things are doing work here. The Pydantic model gives you validation at the boundary rather than a `KeyError` deep inside the body. The command runs on your bundle's own seat, and the tools and commands it calls are routed to the workers that serve them (`core.web_search` here, `core.device_shell` on the person's device). And returning a plain dict is enough — the decorator wraps it in the standard envelope, so commands return domain data or raise, and never build a response by hand.

## Resource helpers versus command composition

- **Resource helpers** (`motet.tools`, `motet.memory`, `motet.agents`, `motet.models`, `motet.workflows`, `motet.schedules`, `motet.commands`, `motet.conversations`) are for **single operations**: one tool run, one memory store or recall, one agent turn, one model inference. When task context is present these delegate to the matching distributed command, so you get the same observability without calling `motet.do` yourself.
- **Command composition** (`motet.do`, `motet.join`, `motet.apply`, `motet.maybe`, `motet.dispatch`) is for **multi-step or mixed flows**: several commands in sequence, several in parallel, one command over many inputs, or fire-and-forget.

Prefer the helper for the common case and reach for composition when you are chaining or combining.

Every property and helper on the context is in the [SDK reference](./sdk-reference.md).

## Composition

A command calls others five ways: `motet.do` (one after another), `motet.join` (several in parallel), `motet.apply` (one command over many inputs), `motet.maybe` (a failure is tolerated) and `motet.dispatch` (fire-and-forget). Each child is a command of its own, routed to a worker that serves it.

These differ mainly in what happens on failure — `do` and `join` raise, `apply` returns one entry for each input with a failed one as `{_error: True, ...}`, `maybe` hands you the error. [Compose commands](./command-composition-patterns.md) has a sample of each and a table for choosing between them.

## Suspending waits (resumable commands)

By default a composition call parks: your command's worker slot stays
occupied while the child runs. A command declared
`@motet.command(resumable=True)` may pass `suspend=True` to `do`, `join`,
`apply`, or `maybe` instead. The children are enqueued, the worker slot is
released, and the body re-enters from the top when they finish — completed
calls replay their recorded results from a journal, so no work is re-done.
A suspended command survives worker restarts and deploys: whichever worker
finishes the last awaited child resumes the parent.

```python
@motet.command(resumable=True)
def research_command(data: ResearchData, motet: MotetContext) -> Dict[str, Any]:
    """Research a topic: load the profile, then scrape the sources in parallel."""
    # Cheap lookup: default parked wait (a resume slice would cost more).
    profile = motet.do(load_profile, data={"user_id": data.user_id})

    # Minutes-long fan-out: release the slot while the scrapes run.
    pages = motet.apply(
        scrape_page,
        inputs=[{"url": u} for u in profile["urls"]],
        suspend=True,
    )

    # Model call: also worth suspending.
    summary = motet.do(
        summarize_pages, data={"pages": pages}, suspend=True,
    )
    return {"summary": summary}
```

Two rules make a body resumable, and both are checked by
`run_resume_check` (see the [SDK reference](./sdk-reference.md)):

1. **Side effects go through commands.** The body is orchestration; work
   that writes anywhere runs in child commands, which the journal records
   exactly once.
2. **Composition-call order is stable.** Do not branch between waits on
   wall-clock time, randomness, or anything outside the command's data and
   prior call results — on re-entry the same calls must happen in the same
   order.

Use `suspend=True` for waits measured in seconds-to-minutes (model calls,
tool runs, scrape fan-outs). Keep sub-second children on the default
parked wait; a resume slice costs a task prologue. The agent turn, spawn
children (`agent_loop`), and the `core.spawn_agents` barrier pass
`suspend=True` on those long waits when `MOTET_TURN_SUSPEND_WAITS` is on
(local compose and EC2 default on; set `0` or `off` to park). Workflow
step waits (`workflow_execution` / `resume_workflow`) use the same pattern
behind `MOTET_WORKFLOW_SUSPEND_WAITS`. Domain `PAUSED` (handback /
elicitation / operator) still completes the command. `dispatch` never takes
`suspend` — it already returns without waiting (and in a resumable body it
is journaled, so a replay does not re-fire it).

On re-entry the glue between completed calls runs again. Event emission is
handled for you — `stream_event`, `stream_token`, and `publish_event` are
skipped while the journal is replaying — and any other repeat-unsafe side
effect can be gated the same way with `motet.replaying`:

```python
if not motet.replaying:
    metrics.increment("research_started")  # fires once across all slices
```

## What comes back, and what a failure looks like

The decorator wraps whatever you return:

```python
# Your command returns data
return {"result": "success"}

# Decorator wraps it as:
{
    "status": "success",
    "data": {"result": "success"},
    "error": None,
    "metadata": {"command_id": "...", "command_type": "...", "execution_time_ms": 123},
    "warnings": []
}
```

Raise to fail. Any exception fails the command, and its class name becomes the error's `type`:

```python
@motet.command()
def my_command(data: MyData, motet: MotetContext) -> Dict[str, Any]:
    """Count the items."""
    if not data.items:
        raise ValueError("items is empty")
    return {"count": len(data.items)}
```

Which arrives as:

```python
{
    "status": "error",
    "data": None,
    "error": {
        "type": "ValueError",
        "message": "items is empty",
        "details": {...},
        "recoverable": False,
        "retry_recommended": False
    },
    "metadata": {"command_id": "...", "command_type": "...", "execution_time_ms": 4},
    "warnings": []
}
```

A caller that ran the command with `motet.do` does not see the envelope. It gets a `CommandExecutionError` whose `error_type` is `"ValueError"`, with `message`, `details`, `recoverable`, `command_type` and `command_id` beside it. There is no need to raise `CommandExecutionError` yourself: it is what a caller catches, and its constructor takes all six of those values.

## What crosses the queue

Command data crosses a queue, so it must serialize:

```python
from motet_sdk import BaseCommandData
from typing import Dict, Any

# Command data must be serializable (use BaseCommandData for distributed commands)
class MyCommandData(BaseCommandData):
    value: str  # Serializable
    data: Dict[str, Any]  # Serializable
    # Non-serializable types will fail
```

This is the constraint people hit first: no open file handles, sockets, or database cursors between commands. Pass a reference and reopen on the other side.

Task ID, conversation ID, principal ID, tenant ID, and parent command ID propagate on their own, including into child commands:

```python
@motet.command()
def my_command(data: MyData, motet: MotetContext) -> Dict[str, Any]:
    """Count the items."""
    # Context automatically available
    task_id = motet.task_id
    conversation_id = motet.conversation_id
    principal_id = motet.principal_id
    tenant_id = motet.tenant_id

    # Context automatically propagated to child commands
    result = motet.do(other_command, data=OtherData(...))
    # other_command automatically gets same context
```

That propagation is what makes a correlation ID usable across a whole request, and it is why identity should never be a field on your input model.

## How a command is registered

The decorator registers a command when its module is imported. For the runtime's own commands, `COMMAND_MODULES` in `motet/core/commands/command_modules.py` lists the modules the runtime imports. A module under `motet/core/commands/builtin/` that is not in that list is never imported, and its commands answer "Unknown command type".

Bundle commands and tools are registered by the bundle loader; see [Your first bundle](./your-first-bundle.md).

## The limits

- Command data must be serializable, because it crosses a queue: no open file handles, sockets, or database cursors between commands.
- The round trip costs milliseconds to tens of milliseconds, which is negligible beside a model call and significant beside a function call.
- By default a composition call parks: your command's worker slot stays occupied while the child runs.
- A resumable body runs again from the top. Side effects go through commands, and the order of composition calls must be stable.
- `dispatch` never takes `suspend`.
- A module under `motet/core/commands/builtin/` that is not in `COMMAND_MODULES` is never imported, and its commands answer "Unknown command type".

## Where to go next

- [Building your first command](./building-your-first-command.md): a hands-on tutorial
- [Compose commands](./command-composition-patterns.md): composition in depth
- [Worker System & Routing](./worker-system-routing.md): how a command finds a worker
- [Agent Loop](./agent-loop.md): the tool-using loop, itself a command
- [SDK reference](./sdk-reference.md): every helper on `MotetContext`
