# Distributed Orchestration Package

This package implements the **distributed orchestration system** for the AI stack with **distributed command execution**, **worker coordination**, and **intelligent routing**.

## Overview

The distributed orchestration architecture:

1. **Fully Distributed**: All operations execute as distributed commands across Taskiq workers
2. **Worker Coordination**: Intelligent routing based on the components a worker serves and its state
3. **Command Pattern**: Unified command system for all AI operations
4. **Event-Driven**: Real-time event streaming and worker-to-worker communication
5. **Fault Tolerant**: Circuit breakers, retries, and graceful degradation
6. **Principal-Based**: Consistent identity and tenant context across all commands
7. **State-Aware**: Dynamic routing based on worker state and the components it serves

## Package layout

| Path | Responsibility |
|------|----------------|
| `orchestrator.py` | `DistributedOrchestrator` — entry point that turns a request into a turn: the caller's options become the turn's typed `context` and `overrides`, the route's own values (verified roles, surface, memory policy, approvals) go on the command's metadata |
| `turn/` | The turn lifecycle: `agent_turn` / `resume_agent_turn` commands, phase commands (prepare_context, finalize_turn, page_context), Turn Runtime (`runtime/` package, persist, in-process `start` / `continue_after_budget`, private resume re-entry), and helpers (`turn_context.py`: which keys of a turn come from the caller and which only from Motet, and the turn's working context built from both; `gate.py` turn gate, `prepare.py`, `hooks.py`, `complete.py`, `outcome.py`, `turn_inbox.py` (the turn holds its conversation, reads the messages people send while it works, and starts what comes next), `subagent_turn.py` (the same for a `core.spawn_agents` child), `budget_continue.py` for issue #188 Continue — shared TurnCheckpoint rehydrate with fresh-budget policy) |
| `context/` | context preparation providers |
| `scheduling/` | Scheduled and recurring command execution |

The command **framework** and the **built-in command library** are not here —
they live in [`motet/core/commands/`](../commands/README.md). Workflow definition,
registry, and execution live in [`motet/core/workflow/`](../workflow/README.md) as a
peer of this package (not nested under turns). Orchestration is a consumer of those
frameworks like any other package. What stays here is the turn lifecycle, which is
orchestration's actual job.

## Core Components

### **Distributed Orchestrator**
The main orchestrator coordinates all AI operations through distributed commands:

```python
from motet.core.orchestration.orchestrator import DistributedOrchestrator

orchestrator = DistributedOrchestrator()
response = await orchestrator.run(stack, messages)
```

### **Distributed Command System**
All operations are implemented as distributed commands. The commands themselves
live in [`motet/core/commands/`](../commands/README.md) — `builtin/tool.py`,
`builtin/memory.py`, `builtin/model.py`, `builtin/workflow.py`
and the rest — and orchestration composes them into turns.

### **Context Preparation Providers**
The `prepare_context` distributed command uses the provider pipeline in
`motet.core.orchestration.context` to keep context assembly modular. Providers
run in deterministic order for conversation history replay, memory recall,
the Files section, the connected-device line (a person with a device connected
is told which device tools it offers, so the model looks for them),
artifact content parts, the disabled RAG extension point, and token budgeting.
The token budget stage also puts one line before the oldest kept turn when
earlier turns are left out, saying how many and to search them with
`core.conversation_search`. The last stage (`EarlierTurnsSummaryProvider`)
puts the conversation's summary of those turns before that line: decisions,
open tasks, files, names and identifiers, and the person's instructions
word for word. When the history's start has moved past what the stored
summary covers, the turn waits while the organization's extraction model
folds the newly left-out turns into it (at most two calls a turn).

The token budget's estimate (characters / 4) is multiplied by the turn's
calibration ratio, the provider's reported prompt tokens over the estimate
for the same model, which `agent_turn` reads from the previous turn's
assistant message. `prompt_fit.py` holds the rest of fitting a prompt to a
model: its context window (the catalog's, or one a
refusal named), its prompt limit, and clearing older tool outputs
to stubs that name their stored artifact, which the agentic loop runs
before each model call. A turn's history size is the agent's
`history_tokens`, else the organization's memory-policy default, else
`MOTET_HISTORY_TOKENS`, held to the organization's ceiling. Over it, stored
tool results that a sub-agent's history holds in full are replaced by notes,
the oldest first, before any turn is dropped.

### **Worker Coordination**
- **State-Aware Routing** - Routes commands to workers that serve their component
- **Load Balancing** - Distributes commands across available workers
- **Circuit Breakers** - Fault tolerance and graceful degradation
- **Event Streaming** - Real-time communication between workers

## Distributed Command Examples

### Agent Turn Execution
Chat and scheduled turns run `agent_turn`:

```python
from motet.core.orchestration.turn import agent_turn
from motet.core.commands.command_data_classes import AgentTurnData
from motet.core.workers import global_invoker

command = agent_turn(
    data=AgentTurnData(messages=messages),
    command_id="turn-123",
    task_id=distributed_context.task_id,
    conversation_id=distributed_context.conversation_id,
)

# Execute across distributed workers (sync invoker; use asyncio.to_thread in async code)
global_invoker.initialize
result = global_invoker.execute_command(command)
```

### Tool Execution Command
Distributed tool execution with parameter enhancement:

```python
from motet.core.commands.builtin.tool import tool_execution, ToolExecutionData
from motet.core.workers import global_invoker

# Create distributed tool command (decorator-based API)
command = tool_execution(data=ToolExecutionData(tool_name="core.http_get",
 parameters={"url": "https://api.github.com/users/octocat"},),
 command_id="tool-456",
 task_id=distributed_context.task_id,
 conversation_id=distributed_context.conversation_id or "default",)

# Execute on appropriate worker
global_invoker.initialize
result = global_invoker.execute_command(command)
```

### Memory Operations
Distributed memory management (decorator-based API):

```python
from motet.core.commands.builtin.memory import memory_store
from motet.core.commands.command_data_classes import MemoryStoreData
from motet.core.workers import global_invoker

# Store memory across distributed workers
command = memory_store(data=MemoryStoreData(content="Important conversation context",
 tags=["conversation", "important"],
 type="note",),
 command_id="memory-789",
 task_id=distributed_context.task_id,
 conversation_id=distributed_context.conversation_id,)

global_invoker.initialize
result = global_invoker.execute_command(command)
```

## Core Architecture

### DistributedOrchestrator

The main orchestrator coordinates all operations through distributed commands:

```python
from motet.core.orchestration.orchestrator import DistributedOrchestrator

# Initialize distributed orchestrator
orchestrator = DistributedOrchestrator()

# Process messages with distributed execution
response = await orchestrator.run(stack, messages)

# Stream events for real-time interaction
async for event in orchestrator.stream_events(stack, messages):
 print(f"Event: {event}")
```

**Key Features:**
- **Distributed-Only**: All operations execute as distributed commands
- **Worker Coordination**: Intelligent routing and load balancing
- **Event Streaming**: Real-time event emission for UI integration
- **State Management**: Task lifecycle and worker state tracking
- **Circuit Breakers**: Built-in fault tolerance

### Distributed Command Pattern

All operations are distributed commands built with the decorator API and run
through `global_invoker`:

```python
from motet.core.commands.builtin.model import model_inference
from motet.core.commands.command_data_classes import ModelInferenceData
from motet.core.workers import global_invoker

command = model_inference(
    data=ModelInferenceData(
        messages=messages,
        model_settings={"provider": "openai", "model_name": "gpt-4o", "temperature": 0.7},
    ),
    command_id="cmd-123",
    task_id="task-123",
    conversation_id="conv-789",
)

# Execute across distributed workers (use asyncio.to_thread in async code)
global_invoker.initialize()
result = global_invoker.execute_command(command)
```

### Circuit Breaker Pattern

Named circuit breakers guard calls to an unreliable service. An open breaker
raises instead of calling through:

```python
from motet.core.resilience import get_breaker_configured

breaker = get_breaker_configured(
 "model_service",
 default_failure_threshold=3,
 default_reset_timeout_seconds=30.0,
)
result = breaker.call(lambda: some_external_service_call())
```

### Workflow Pattern

Workflow definition, registry, and execution live in the peer package
[`motet/core/workflow/`](../workflow/README.md) (`motet.core.workflow`). Turns may
invoke workflows as tools; workflows do not require a turn. See that README
for the current API (`Workflow`, `WorkflowStep`, `WorkflowRegistry`,
`WorkflowExecutor`).

### Event Bus

The worker event bus lives in `motet.core.workers`:

```python
from motet.core.workers import global_bus
from motet.core.workers.observers import Event, EventPriority

global_bus.publish_event(Event(
    event_type="task_completed",
    source="orchestrator",
    data={"task_id": "task-123", "result": "success"},
    priority=EventPriority.HIGH,
))
```

## Configuration

### OrchestrationConfig

Current distributed orchestrator configuration:

```python
from motet.core.orchestration.orchestrator import OrchestrationConfig

config = OrchestrationConfig(enable_observers=True)
```

## Advanced Features

### Workflow Templates

Built-in and bundle-registered workflow templates live in
[`motet/core/workflow/`](../workflow/README.md) (`WorkflowRegistry`, `builtins.py`).
Register custom workflows with `WorkflowRegistry.register(...)` and execute via
the `workflow_execution` command or `WorkflowExecutor`.

## Monitoring and Observability

### Statistics and Metrics

Runtime state is exposed through streaming events emitted during turn execution:

```python
# Stream execution events for a turn
async for event in orchestrator.stream_events(stack, messages):
 print(event)
```

### Event Monitoring

Read the event bus counters (published count, history size, Redis channel):

```python
from motet.core.workers.events import global_bus

stats = global_bus.get_stats()
```

## Using the Orchestrator

The orchestrator provides streaming and aggregated response interfaces:

```python
orchestrator = DistributedOrchestrator(config=OrchestrationConfig)
await orchestrator.initialize(stack)

# Aggregated response (collects tokens into a single Response)
response = await orchestrator.run(stack, messages)

# Stream full event dicts (turn state, reasoning, tool calls, tokens, end)
async for event in orchestrator.stream_events(stack, messages):
 print(event)
```

Terminal events: the stream ends on `end` (turn complete), `error`, or
`suspended`. An `error` event carries `code`, the user-safe message as `error`,
`retryable`, `retry_after_seconds` and `task_id`; the internal reason
is logged as `chat_turn_error`. A stopped turn ends with `end` and
`stop_reason: "cancelled"`. `run` raises `PublicErrorException` for a failed
turn instead of returning the failure as the response content.

## Best Practices

1. **Use Circuit Breakers** for all external service calls
2. **Implement Fallback Strategies** for critical services
3. **Design Workflows** for complex multi-step operations
4. **Monitor Events** for system health and performance
5. **Track Commands** for audit and debugging
6. **Handle State Transitions** explicitly for predictable behavior

## Performance Considerations

- Circuit breakers reduce cascade failures
- Command pattern adds slight overhead but provides audit trails
- Workflow engine enables parallel execution where possible
- Observer pattern allows loose coupling between modules
- State machines provide predictable error recovery

## Error Handling

The enhanced orchestrator provides multiple layers of error handling:

1. **Circuit Breakers** prevent cascade failures
2. **Command Pattern** tracks failures with retry capabilities
3. **State Machine** handles errors with explicit transitions
4. **Observers** can react to and analyze failures
5. **Workflows** can continue despite step failures (configurable)

## Future Enhancements

- Integration with Temporal.io for durable workflows
- Advanced resource-aware scheduling
- Machine learning-based failure prediction
- Auto-scaling based on load patterns
- Distributed execution across multiple nodes
 - Formal HealthCheckable protocol across subsystems