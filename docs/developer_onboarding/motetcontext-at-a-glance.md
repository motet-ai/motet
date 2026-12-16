# MotetContext at a glance

A short reference for what a command or tool reaches through `motet`: composition, workflows, memory, tools, models and events. The [SDK Reference](./sdk-reference.md) has every signature and rule; this page is the short form.

## MotetContext API

The samples in this section, and every sample on this page that uses `motet.` without importing the runtime, are bundle code. A sample introduced as runtime code is for work on Motet itself.

Resource **helpers** (`motet.tools`, `motet.memory`, `motet.agents`, etc.) are for **single operations** (one tool run, one memory op, one agent turn, list conversations, etc.); they delegate to the corresponding distributed command when context exists. Use **command composition** (`motet.do`, `motet.join`, `motet.apply`) for multi-step or parallel flows.

### Resource Access

```python
# Model inference (use helper or commands; no motet.agent)
motet.models.infer("openai", "gpt-4o-mini", messages=[...])   # Non-streaming
motet.models.stream("openai", "gpt-4o-mini", messages=[...]) # Streaming
# To compose a model call in join or dispatch: motet.commands.get("core.model_inference")

# Memory (helper: store, recall, forget; facts about the person)
motet.memory.store("You live in Lisbon", kind="profile", subject="home city", source="user_stated")
motet.memory.recall("where do I live?", limit=10)
motet.memory.forget(subject="home city")

# The bundle's own data (helper: get, set, delete, keys)
motet.state.set("last_report", {"rows": 12}, scope="project")
motet.state.get("last_report")

# Tools (helper: use canonical names core.*, mcp.<server>.<tool>)
motet.tools.execute("core.web_search", {"query": "value"})
motet.tools.list()   # dict of canonical name -> tool (name, description, category, keywords, json_schema)
motet.tools.get("core.web_search")

# Agents (helper: list, get, turn)
motet.agents.list()
motet.agents.turn("core.default", messages=[...])

# Workflows (helper: list, get, run)
motet.workflows.list()
motet.workflows.run("my_workflow", context={...})

# Schedules (helper: create, list)
motet.schedules.create("core.tool_execution", {...}, "recurring", cron_expression="0 * * * *",
                       max_executions=24, recurring_until="2026-12-31T00:00:00Z")  # limits optional
motet.schedules.list()

# Commands (helper: list names, get a handle, run by name)
motet.commands.list()
motet.commands.get("get-news.fetch_articles")   # CommandHandle for do / join / apply / maybe / dispatch
motet.commands.run("core.tool_execution", data={...})

# Conversations (helper: list, get, clear, register, rename)
motet.conversations.list(limit=100)
motet.conversations.get("conv-id")
motet.conversations.register("conv-id", title="My Chat")

# Vault, State, Event Bus
motet.vault.get_credential("cursor")          # a bundle's own space; elsewhere the tenant's
motet.state.set("last_run", {"ok": True})   # the bundle's key-value state, by scope
motet.events
```

### Command Composition (PREFERRED)

`command` is a command function of your own bundle, or a handle from `motet.commands.get(name)` with the data as a dict. The errors come from `motet_sdk` (`CommandExecutionError`, `GatherExecutionError`, `ApplyExecutionError`).

```python
# Sequential execution with automatic unwrapping
result = motet.do(command, data=CommandData(...))
# Returns: data directly (or raises CommandExecutionError)

# Parallel execution with automatic unwrapping
results = motet.join([
    (command1, Data1(...)),
    (command2, Data2(...)),
    (command3, Data3(...))
])
# Returns: List[data] (or raises GatherExecutionError)

# Apply one command to many inputs
results = motet.apply(
    command,
    inputs=[{"file": "a.pdf"}, {"file": "b.pdf"}],  # List[dict], not data models
    command_template={"format": "markdown"},        # Optional: merged into every input
    batch_size=10                                   # Optional: limit concurrency
)
# Returns: List[data] (or raises ApplyExecutionError)

# Optional execution (graceful error handling)
data, error = motet.maybe(command, data=CommandData(...))
# Returns: (data, error) tuple - error is None on success

# Fire-and-forget
task_ids = motet.dispatch([
    (command1, Data1(...)),
    (command2, Data2(...))
])
# Returns: List[task_id]
```

### Context Properties

```python
# Command Metadata
motet.command_id              # Current command ID
motet.task_id                 # Current task ID
motet.conversation_id         # Current conversation ID

# Security Context
motet.tenant_id               # Current tenant ID
motet.principal_id            # Current principal (user) ID
```

Parent linkage is applied for you: when a command calls another, the child's
`parent_command_id` is set to the caller's `command_id`, so traces nest without
you passing anything along.

### Response Helpers

```python
motet.add_warning("Rate limit approaching")  # Copied onto the command envelope
motet.last_metadata                          # Metadata from the last do/join/apply/maybe
```

### Event Observation

```python
# Observe events in context
with motet.observe_events({"core.tool_execution_started", "core.tool_execution_completed"}, callback):
    # Events observed during this context
    pass
```

## Command Decorator

```python
from typing import Any, Dict

from motet_sdk import motet, MotetContext

@motet.command(
    timeout_seconds=60,                   # Command timeout
    priority=None,                        # Queue priority (optional)
    streaming_enabled=False,              # Emit incremental events (optional)
    resumable=False,                      # Journaled re-entry with suspend=True waits (optional)
    description=None                      # Shown in command listings (optional)
)
def my_command(data: MyData, motet: MotetContext) -> Dict[str, Any]:
    """Command description."""
    return {"result": "success"}
```

## Defining workflows in Python

In-process definition and registry. This is runtime code; bundle code cannot import it. For HTTP validate/register of runtime `user.*` workflows, see [Workflows HTTP](./api-reference.md#workflows-http). For bundle YAML, see [Workflow System](./workflow-system.md#the-file).

```python
from motet.core.workflow import (
    Workflow, WorkflowStep, WorkflowRegistry, WorkflowExecutor
)

# Define workflow
workflow = Workflow(
    workflow_id="my_workflow",
    name="My Workflow",
    description="Workflow description",
    required_inputs=["input1", "input2"],  # Required inputs
    input_parameters={                     # Input schemas (optional)
        "input1": {
            "type": "string",
            "description": "Input 1 description"
        }
    },
    steps={
        "step1": WorkflowStep(
            step_id="step1",
            name="Step1",
            command_type="tool_execution",
            command_data={"tool_name": "tool1", ...},
            dependencies=[],                          # Step ids that must finish first
            skip_condition="if_failed:upstream_step",  # Skip condition (optional, string)
            fallback_step_id="fallback"               # Fallback step (optional)
        )
    }
)

# Register workflow
WorkflowRegistry.register(workflow)

# Get workflow
workflow = WorkflowRegistry.get("my_workflow")

# List all workflows
all_workflows = WorkflowRegistry.list_all()

# Export for LLM function calling
schemas = WorkflowRegistry.export_for_llm_function_calling()
```

## Executing Workflows

Bundle code runs a workflow by id:

```python
result = motet.workflows.run("my_workflow", context={"input1": "value"})
```

Runtime code can use the executor or the workflow command:

```python
from motet.core.commands.builtin.workflow import workflow_execution
from motet.core.workflow import WorkflowExecutor

# Execute workflow
executor = WorkflowExecutor()
result = executor.execute_workflow(workflow, motet)

# Or via command
execution_data = workflow.to_execution_data(context_overrides={...})
result = motet.do(workflow_execution, data=execution_data)
```

## Memory API

Long-term memory is **facts**: one sentence each about the person the command runs for, written to them ("You live in Lisbon"), with a `kind`, a `subject` and a `source`. [Memory](./memory-management.md) covers the layers, the tools and the HTTP routes.

### Store a fact

```python
result = motet.memory.store(
    "You live in Lisbon",
    kind="profile",            # preference, profile, instruction, plan, event, knowledge
    subject="home city",       # a newer fact with this subject supersedes the current one
    source="user_stated",      # user_stated, user_confirmed, tool_result, inferred (default)
    entities=["lisbon"],
)
result.id, result.stored, result.status, result.superseded, result.duplicate_of
```

Returns a `StoreResult` (`motet_sdk.models`). Third-person text is turned around ("The user lives in Lisbon" is stored as "You live in Lisbon"). `source="admin"` is refused. Unknown arguments raise `TypeError`.

### Recall facts

```python
facts = motet.memory.recall("where do I live?", limit=5)       # by meaning
newest = motet.memory.recall(limit=10)                          # newest first
history = motet.memory.recall("where did I live?", include_superseded=True)
```

Returns the person's and the project's facts as `Fact`s (`id`, `text`, `kind`, `subject`, `source`, `owner`, `status`, validity, `relevance`), most relevant first; newest first without a query.

### Forget facts

```python
motet.memory.forget(["mem_abc123"])
motet.memory.forget(description="my favourite fruit is the persimmon")
motet.memory.forget(description="where I live", subject="home city")
```

Returns a `ForgetResult`: `forgotten` and `cascaded` (`id` and `text` of the facts deleted and of the older facts they had superseded) and `candidates` (the closest current facts as `Fact`s, when a description or subject matched nothing). The [Memory and conversation search in a bundle](sdk-memory-and-search.md#memory) lists every field.

## Tool API

Use **canonical (namespaced) tool names**: built-ins are `core.<name>` (e.g. `core.web_search`), MCP tools are `mcp.<server_id>.<tool_name>`. Do not use wire format (`core__web_search`) when calling from Motet code.

### Execute Tool

```python
# Execute tool (canonical name; params as dict)
result = motet.tools.execute(
    "core.web_search",
    {"query": "value1", "max_results": 5}
)

# Execute with error handling
try:
    result = motet.tools.execute("core.http_get", {"url": "https://example.com"})
except Exception as e:
    logger.error("Tool execution failed", error=str(e))
    raise
```

### Discover Tools

```python
# List all available tools
tools = motet.tools.list()

# Get specific tool (canonical name)
tool_info = motet.tools.get("core.web_search")
```

## Model inference API

Call the models helper. It runs the canonical model commands, `core.model_inference` and `core.model_stream`:

```python
messages = [{"role": "user", "content": "Hello!"}]

# One-shot completion; returns a dict with content, finish_reason and usage
response = motet.models.infer("openai", "gpt-4o-mini", messages, temperature=0.2)

# Streaming: tokens go to the task stream as they arrive; returns the final result
final = motet.models.stream("openai", "gpt-4o-mini", messages)
```

Keyword arguments: `temperature`, `max_tokens`, `stop`, `enable_thinking`, `reasoning_effort`, `tools`, `request_context`, `model_settings` (and `stream` on `infer`). Any other keyword is a `TypeError`.

## Canonical LLM protocol

Model inference and streaming use a **provider-agnostic canonical protocol**. Orchestration depends only on canonical types; **provider adapters** translate at the vendor boundary. See [Supported Models](./supported-models.md) for the catalog and [Canonical LLM Protocol](./canonical-llm-protocol.md) for the protocol.

- **Request**: `LLMRequest` (messages, tools, model_settings, etc.); messages use **Message** with canonical content parts (**TextPart**, **MediaPart**), not provider-specific blocks.
- **Response**: `LLMResponse` (output_items, output_text, stop_reason, usage, citations).
- **Streaming**: Canonical events (e.g. `text_delta`, `tool_call_delta`, `tool_call_complete`, `stop`, `usage`, `error`); adapters map provider deltas to these.
- **Tool calls**: Canonical `ToolCallRequest` / `ToolCallResult` in orchestration and transcripts; provider formats only in adapters.
- **Routing**: **ModelSpec** (per-model capabilities, supported adapters) and **ModelProfile** (per-tenant policy, preferred adapter, tool allowlists).

## Event Bus API

Publishing is synchronous, and the event type is carried in `kind` — not
`type`. A bundle publishes only in its own namespace: a kind without a dot
is put under the bundle's name (`custom_event` from bundle `orders` goes
out as `orders.custom_event`), and a kind in another namespace raises
`PermissionError`. Every published event carries an `event_id` and the
runtime's `provenance` (publisher, command, principal, tenant, project, depth).

```python
# Publish an event
motet.publish_event({
    "kind": "custom_event",
    "source": "my_command",
    "data": {"order_id": "123"},
})

# The same call, on the bus
motet.events.publish({"kind": "custom_event", "data": {"order_id": "123"}})
```

To react to events inside a command, use the `observe_events` context manager.
It registers and unregisters the observer for you, so there is no
long-lived `subscribe` call to clean up. A bundle needs `events: observe`
in its manifest for the kinds it names, and by default sees only its own
events and commands and those of the conversation it runs in.

```python
seen = []

with motet.observe_events({"orders.custom_event"}, seen.append):
    motet.do(work_command, data=WorkData(...))

# `seen` now holds the Event objects published during that block
```

`observe_events(event_types, callback, priority=None, custom_filter=None)`
takes a **set** of event type names, and the callback receives an `Event`
object (with `.event_type`, `.data`, `.source`, `.priority`), not the raw dict.
