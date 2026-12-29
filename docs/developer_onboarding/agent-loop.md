# Agent Loop

For a developer who runs the loop from a workflow step or another command, or who wants to know what a chat turn runs on. It covers the `core.agent_loop` command, how a run goes, sub-agents, and what happens when a turn runs out of budget. An agent's YAML, the turn hooks and the command's input are in the [Agents reference](./agents-reference.md).

The **Agent Loop** command (`core.agent_loop`) builds loop context and runs the **agentic loop** on the current worker (one or more iterations: LLM → tools → continue). Model calls, tools, and workflows are still distributed commands.

It is **not** the chat-turn entry point. Chat and the OpenAI-compatible **agent** mode use **`agent_turn`** (hooks, memory, finalize). That path runs the loop **in-process** so it does not park a second worker for the whole turn.

`core.agent_loop` is the distributed entry for:

- **Workflow steps** that need a loop over a prompt (analyze, summarize, score) without a chat turn. The step payload is `AgentData`: `input` is required; `agent_id` names this run (default `"agent"`) and does **not** load a registry agent.
- **Parallel sub-agents**, spawned by the `core.spawn_agents` tool, where overlapping workers are the point.
- **OpenAI-compatible `hosted_tools`**, which needs one HTTP→worker hop but not chat-turn hooks. That dispatch does **not** select a registry agent (`cursor.backend` is agent mode). The loop gets `inject_meta_tools=False` so it does not inject Motet's fallback system prompt, and resume has no owning `agent_id` to attach memory hooks.

```mermaid
sequenceDiagram
    participant Caller
    participant agent as core.agent_loop
    participant run_agent as run_agent
    participant build_loop as build_loop_context
    participant resolve as resolve_conversation_history
    participant agentic_loop as agentic_loop

    alt workflow / spawn_agents / hosted_tools
        Caller->>agent: motet.do(agent_loop) / command_type=core.agent_loop
        agent->>run_agent: run_agent(motet, AgentData(...))
    else agent_turn
        Caller->>run_agent: run_agent(motet, AgentData(...)) in-process
    end
    run_agent->>build_loop: build_loop_context(loop_id, base_stream_key, ...)
    build_loop-->>run_agent: LoopContext
    run_agent->>resolve: resolve_conversation_history(loop_context, history)
    resolve-->>run_agent: conversation_history
    run_agent->>run_agent: Build AgenticLoopData
    run_agent->>agentic_loop: in-process loop on this worker
    Note over agentic_loop: iterations in-process, model/tools via motet.do
    agentic_loop-->>run_agent: result (final_response, tool_results, ...)
    run_agent-->>Caller: result
```

## When to call it

- **What it is**: Builds `LoopContext` + loop data from `AgentData`, then runs the agentic loop. Callers pass `agent_id`, `input`, and optional overrides.
- **Where it lives**: `motet/core/reasoning/react/agent.py` (builder + command) and `agent_data.py` (input model).
- **When to `motet.do(agent_loop)` / `core.agent_loop`**: a workflow step that should run the loop, or a parallel sub-agent (`core.spawn_agents` does one per task). The OpenAI-compatible API also dispatches this command for **`hosted_tools`**. Do **not** use it from `agent_turn` — that calls `run_agent` on the same worker. A full chat turn (hooks, persist, a registered agent) is `agent_turn`.

## How a run goes

1. **Caller** either:
   - calls `run_agent(motet, AgentData(...))` in-process (`agent_turn`), or
   - `motet.do(agent_loop, data=AgentData(...))` / a workflow step `command_type="core.agent_loop"` so the loop runs as its own command (workflow step or `core.spawn_agents` child).
2. **run_agent**:
   - Builds a **LoopContext** via `build_loop_context(loop_id=data.agent_id, base_stream_key=..., conversation_history=..., parent_agent_id=data.parent_agent_id, metadata=...)`.
   - Resolves **conversation history** with `resolve_conversation_history(loop_context, data.conversation_history)`.
   - Builds **AgenticLoopData** (input, conversation_history, tools, max_iterations, stream_key, model settings, etc.). If `data.tools` is provided, discovery is skipped; otherwise the agentic loop will run **registry-based tool discovery** on the first iteration.
   - Runs the **agentic loop** in-process and returns its result. Each iteration may `motet.do` model inference, tools, or workflows.
3. **agentic_loop** runs one or more iterations (LLM → tools/workflows → continue) and returns the final response, tool results, and metadata. Iteration boundaries are stream events, not separate commands. Child model/tool/workflow commands carry `agentic_loop_iteration` so task flow can group work by round.

## How it relates to the chat turn

- **agentic_loop** is the **loop body**: one iteration (LLM call → tool/workflow execution → maybe continue). It is not a distributed command and not the "agent" object; it is the engine the agent runs on the same worker.
- **Chat turn**: `agent_turn` runs hooks, then `run_agent` on the same worker. The loop never sits behind a nested `agent_loop` worker.
- **Workflow step**: `command_type="core.agent_loop"` runs the same loop as a command. No registry agent, no turn hooks, no transcript finalize. Use `agent_turn` on a step only when you want a full chat turn.
- **Sub-agents**: `core.spawn_agents` joins `agent_loop` once per task so those runs overlap on different workers. Each uses a distinct live `agent_id` (`{parent}.spawn-N`) and an isolated conversation (opaque id, parent/root pointers). Live tokens still write to the parent task stream so the chat UI can attribute each slice. After persist, the child is listed under the parent chat agent; follow-up is `agent_turn` as `core.subagent` (prompt, hooks, rails, and the stored tool cage).

`agent_turn` calls `run_agent` in-process (same builder, no nested worker):

```
agent_turn → run_agent (same worker) → agentic_loop
```

Fan-out does not change that shape. `core.spawn_agents` runs as an ordinary tool inside the loop and does `motet.do(agent_loop)` per task, so the sub-agents overlap while the parent loop waits on one tool result (or, with `wait: false`, goes on and reads each result as it arrives).

## Where its events go

- **Chat turn and `core.spawn_agents` children**: `use_task_stream=True` writes to the task-level stream (`task:{task_id}:response`) so the chat UI receives every slice. Frames carry `agent_id` so the parent and each `{parent}.spawn-N` child stay distinct inside one turn. Child frames also carry `parent_agent_id`.
- **Other `core.agent_loop` runs** (default): events go to a loop-scoped stream key derived from `agent_id`.

## Which tools the loop gets

A key differentiator of Motet is **registry-based tool discovery**:

- If you **do not** pass `tools` in `AgentData`, the agentic loop will run **semantic search over the tool registry** (and workflows) on the first iteration. No fixed tool list is required to "start" the agent.
- If you **do** pass `tools`, that list is used and discovery is skipped (useful for testing or constrained tool sets).

So callers can invoke `core.agent_loop` with only `agent_id` and `input` (and optional conversation history); tools are resolved from the registry by the agentic loop.

## How to run it

### Using the agents helper (recommended from commands)

From inside another command, the preferred way to run a single agent turn or to discover agents is the **agents helper** on MotetContext. It delegates to the agent_turn path when task context exists and keeps the call site simple.

- **`motet.agents.list()`** – List the visible agents, one dict each (`qualified_id`, `agent_id`, `display_name`, `description`, …) (e.g. for UI or routing).
- **`motet.agents.get(agent_id)`** – Resolve agent config by id (or `None` if not found).
- **`motet.agents.turn(agent_id, messages, context=None, overrides=None)`** – Run one turn with that agent; delegates to the agent_turn command and returns the result. `context` takes `mode`, `page_context`, `handback_tools`, `handback_tool_names`, `max_tools`, `continue_after_budget` and `prefilled_tool_calls`; `overrides` takes the model (`model_provider`, `model_name`, `model_profile_name`, `enable_thinking`, `reasoning_effort`), `temperature` and lower limits (`max_cost_usd`, `max_prompt_tokens`, `max_model_calls`, each a positive number). Any other key is refused.

To compose a turn with other commands in `join` or `dispatch`, get its handle with `motet.commands.get("core.agent_turn")` and pass the data as a dict. For more on when to use helpers vs composition, see [Distributed Command System – Resource helpers vs command composition](./distributed-command-system.md#resource-helpers-versus-command-composition) and the [SDK Reference](./sdk-reference.md).

### From a workflow

A workflow step can run the loop with `command_type="core.agent_loop"`. The step payload is `AgentData`: `input` is required. Omit `agent_id` unless you want a label other than `"agent"` — it names the run and does not load a registry agent. Use `core.agent_turn` on a step only when you want a full chat turn (hooks, persist, a registered agent). See [Build a workflow](./building-workflows.md). The Python step below is runtime code; a bundle writes the same step in its workflow YAML.

```python
from motet.core.workflow import WorkflowStep

analyze = WorkflowStep(
    step_id="analyze",
    name="Analyze",
    command_type="core.agent_loop",
    command_data={
        "input": "Analyze: {{extract.content}}"
    },
    dependencies=["extract"],
)
```

### From code (e.g. another command)

Prefer **`motet.agents.turn(...)`** / `agent_turn` for a chat turn. Call `core.agent_loop` when you need the **loop without a registered agent** — a workflow step, or a **parallel sub-agent**:

```python
agent_loop = motet.commands.get("core.agent_loop")

# Parallel sub-agent: the extra worker is intentional
result = motet.do(agent_loop, data={
    "agent_id": "agent.spawn-1",
    "input": "Gather live pricing for this product",
    "conversation_history": [
        {"role": "user", "content": "Gather live pricing for this product"},
    ],
})

# Constrained tool set (skip discovery)
result = motet.do(agent_loop, data={
    "agent_id": "agent.spawn-1",
    "input": "Summarize this document",
    "tools": my_tool_schemas,
    "max_iterations": 20,
    "model_name": "gpt-4.1",
})
```

## Sub-agents

When the agent loop calls `core.spawn_agents`, each task in the list becomes one
sub-agent: the tool dispatches `core.agent_loop` per task with a distinct
`agent_id` (`{parent}.spawn-N`) on the parent task stream, so the runs overlap on
different workers and the chat UI can attribute each slice. Sub-agents get the parent's tool filter minus
`core.spawn_agents` itself. Tools the task declared become that child's
catalog. Set `discover: true` on a task to leave catalog search on; that
is opt-in, not the default. The first-turn brief is `core.subagent`'s
system prompt — not the parent transcript and not the Motet assistant
fallback — including that agent's iteration, tool-call, and tool-time
rails. The loop's last-two-rounds wrap-up is the same notice a parent
turn gets. The user instruction is the rest of the brief. Each successful
child is persisted as its own conversation (opaque id) — user brief plus
assistant reply and tools — and listed under the parent chat agent.
Follow-up is `agent_turn` as `core.subagent` with the stored tool cage.
The parent turn keeps a card pointer (`spawn_children`). Live tokens
still stream on the parent task as `{parent}.spawn-N`. See
[Reasoning](./reasoning.md).

With `wait: false`, `core.spawn_agents` returns at once and the parent loop goes
on. Each result then reaches the loop as a message that says it is an automated
notice and not the person's words, before the loop's next model call. A turn does
not end while its sub-agents work: it waits for them, and the text the agent
already wrote stays in the reply. If all of them wait for an approval, the turn
is suspended until one is decided. A loop in a workflow step, or in a turn
another agent handed over, cannot use `wait: false`.

A finished sub-agent can be given more work with `core.ask_agent`
(`conversation_id`, `message`, `wait`), from the conversation that started it.
It runs again in its own conversation with its task, its earlier replies and
its earlier tool calls with their results in full, and with the tools its spawn
gave it, less any the asking turn may no longer hand on. When those results no
longer fit its history, the oldest large ones become short notes that name a
saved copy. The results are as they were when it read them. Its brief tells it to
call the tool again before it states something that can change, but a small model
may still answer from the old result, so ask for a fresh look when that matters.
A turn a person starts in the sub-agent's own chat keeps only a short preview of
each longer result, as any chat does.
A turn makes at most 8 asks.

The same tool asks the agent of another of the person's conversations in the
project. That ask is a chat turn there, under that conversation's agent, not a
sub-agent. It runs at once when the person's message mentioned the conversation,
and otherwise once they confirm it ([Chat Explorer](./chat-explorer.md#ask-another-chat)).

Sub-agents share a short worker brief for their mode (caged: stay on the listed tools; discovery: search if needed; the round limit, that the turn also stops at its cost or prompt-token limit, and that earlier tool results are not refreshed) so they do not inherit the parent assistant prompt. The loop itself tells any agent — parent or child — when it is on its last two rounds, so the model can write up instead of fetching once more. If a rail still fires, the loop asks for one tools-off write-up so a budget stop can return findings instead of silence. Repeating a web fetch or search with the same arguments while the last result is still fresh returns a short cached notice instead of hitting the network again. A successful fan-out comes back as each child's full write-up (status, stop reason, and the text it returned) so you can synthesize immediately. Repeating a child's exact same web fetch or search this turn is refused and pointed back at that observation — the parent does not have the child's page text.

`core.agent_loop` is reused for those sub-agents; only `agent_id`, `input`,
tools, and stream options change. The top-level chat turn does **not** go
through this hop.

## Turn budgets and Continue

Each agent turn has hard safety rails: `max_iterations` (Motet-tool recursion) and
`max_model_calls` (model inference calls). When either is exhausted the turn
**ends** with `stop_reason` of `max_iterations` or `max_model_calls` — it does
**not** suspend, and the budget is **not** silently extended.

A turn also stops at its cost, prompt-token and tool-time limits and when it
stops making progress (`max_cost`, `max_prompt_tokens`, `max_tool_time`,
`stalled`). The [`end` frame](./chat-stream-reference.md#end) lists every
`stop_reason`.

The loop also tells the model when those rails are almost gone. On the last two
Motet-tool rounds it appends a short trailing note — iteration N of M, write up
what you have — so the model can finish instead of spending the last calls
fetching. The note is a user message, not a rewrite of the system prompt, and
it is replaced (not stacked) if the turn continues into the final round.
`hosted_tools` turns do not get it.

If a rail still fires, the loop makes one last model call with tools turned off
and asks for a write-up of what it already has. The stop reason stays the rail
— Continue still works — but the response is findings, not "Maximum iterations
reached."

| Signal | Meaning | Next step |
|--------|---------|-----------|
| `stop_reason: max_iterations` / `max_model_calls` | Turn budget exhausted | **Continue**: start a **new** turn (fresh budget) |
| SSE `suspended` event (not a `stop_reason`) | Client/workflow handback | **Resume** the same turn (same remaining budget) |

**Continue** (consent to spend another budget chunk):

- Chat API: set `continue_after_budget: true` (requires `conversation_id`), or send
  the typed user message `Continue working on this task.`
- Streaming: read `stop_reason` on the SSE `end` event
- Non-streaming chat: `ChatResponse.stop_reason`
- OpenAI-compatible facade: `X-Motet-Stop-Reason` on non-streaming replies; streaming
  replies append a short Continue tip before the Motet session banner
- Continuity: the prior turn soft-persists the same loop snapshot used for
  handback resume; Continue rehydrates it with a **fresh** iteration /
  model-call budget and a short steering note so work resumes from the latest
  tool observations instead of re-discovering from scratch

**Resume** is a different path used when the model called a client-owned tool and
the turn paused for tool results. Resume must not reset or grow the iteration /
model-call counters.

Raise agent-level `max_iterations` / `max_model_calls` in the agent config when
long tool loops should finish in one turn; use Continue when a stop is expected
and the user/client consents to another chunk.

## The limits

- `core.agent_loop` is not the chat-turn entry point. A full chat turn (hooks, persist, a registered agent) is `agent_turn`.
- A workflow step that runs `core.agent_loop` gets no registry agent, no turn hooks and no transcript finalize.
- `agent_id` names the run. It does not load a registered agent's configuration, and it does not choose the oversight settings the run is held to: those are the settings of the agent whose turn the loop is part of, or the project's and the organization's when no agent's turn started it ([Tool policy and approvals](./tool-policy-and-approvals.md#which-agents-settings-apply)).
- The command times out at 300 seconds and runs on the tenant's Core seat, never on a device, platform worker or bundle seat.
- When a turn's budget is exhausted the turn ends. It does not suspend, and the budget is not silently extended.

## Where to go next

- [Agents reference](./agents-reference.md): an agent's YAML, the turn hooks, structured output, handoffs and `AgentData`
- [Reasoning](./reasoning.md): how a turn decides what to do, and the `mode` that overrides it
- [Workflows reference](./workflow-system.md): `core.agent_loop` as a workflow step
- [Chat stream reference](./chat-stream-reference.md): the frames a turn writes, `stop_reason` among them
- [Distributed Command System](./distributed-command-system.md): the command lifecycle the loop runs on
