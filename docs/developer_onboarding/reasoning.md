# Reasoning

For a developer who wants to know how a turn decides what to do, and how to shape it.

Motet runs every turn the same way: **one agent loop**. There is no strategy
menu and nothing predicts an execution shape from your request before the model
has read it. When work splits into independent parts, the loop fans out by
calling a tool — the same way it does anything else.

```mermaid
graph LR
    AT[agent_turn] --> G[turn_gate]
    G --> AP[in-process agent run]
    AP --> AL[agentic_loop]
    AL --> AL
    AL -.->|core.spawn_agents| SA[parallel sub-agents]
    SA -.->|one observation| AL
    G -.->|trivial turn| D[direct reply, no tools]
```

## How a turn runs

- **Entry point**: `agent_turn` → `run_agent` on the same worker (or a
  no-tools reply when the gate says so).
- **Default path**: `run_agent` builds loop context and runs **agentic_loop**.
  The loop is self-contained: it discovers tools on the first iteration, uses
  native function calling, and repeats until done or out of budget. See
  [Agent Loop](./agent-loop.md).
- **Fan-out**: the loop calls `core.spawn_agents` with a list of tasks. Each
  runs as a sub-agent on its own worker, and the results come back as a single
  observation the loop reads like any other tool result. With `wait: false` the
  loop goes on meanwhile and reads each result when it is ready.
- **Turn gate**: greetings and acknowledgements skip tools entirely. Always
  on, local, not a hook. A confirmation answering a pending proposal
  (`"ok"` after `"Should I send it?"`) re-enters the loop.

The gate chooses between those last two. It does not choose *how* to
reason — that is the loop's job, made with the tool results in front of it.

## How work splits: `core.spawn_agents`

Give it independent work items and it runs them at the same time:

```python
core.spawn_agents(tasks=[
    "Find current pricing for the Acme enterprise tier",
    "Summarize published Acme outage postmortems from 2026",
    "List Acme's stated SLA commitments and any exclusions",
])
```

Each task becomes one sub-agent. All three results return together, in task
order, and the loop synthesizes them holding everything else it knows about the
turn.

A task may also be an object with the tools it needs and a `title`, a few words
that name its chat in the person's list: `{"instruction": "...", "title": "Acme
pricing", "tools": ["core.web_search"]}`. Without a title the chat is named after
the instruction's first words.

**Going on while they work.** With `wait: false` the call returns the sub-agents'
conversation ids at once, and one task is enough. The loop keeps working and
reads each result as soon as that sub-agent is done. It can tell a running one
something with `core.message_agent` (a correction, or what another one found).
If it has nothing else to do it ends its message, and the turn waits, without
holding a worker, until a result or a message from the person arrives.

```python
core.spawn_agents(wait=False, tasks=["Find current pricing for the Acme enterprise tier"])
core.message_agent(conversation_id="<the id it returned>", message="Only the EU price list matters")
```

Each result costs the loop another model call, so wait for all of them together
(the default) when there is nothing to do in between. A loop can have 8
sub-agents at work this way. When the turn is stopped, fails or reaches a limit,
they are stopped too and their results are lost.

A sub-agent is a conversation of its own, titled from its instruction and listed
beside the parent. What it spends counts toward the root conversation's spend.

**What to put in a task.** Each instruction is the sub-agent's work — it does not see the conversation, the other tasks, or their results. Write it as a standalone instruction, and name the tools that slice needs. Those names are the child's catalog — it cannot search for more. Set `discover: true` on a task only when that slice may need tools you cannot name; declared names are still pinned, but the child can search. Use fan-out for work that genuinely does not depend on the other items; for steps that must happen in order, just call the tools in order, or use a [workflow](./workflow-system.md).

What a sub-agent is told, what it streams and how a follow-up reaches it are under [Sub-agents](./agent-loop.md#sub-agents) on the Agent Loop page.

## Modes

Most callers never set one. `auto` is the default and is right for nearly everything. Pin a mode only when you need a guaranteed shape — most often `no_tools`, when you want an answer and nothing else.

| Mode | Behavior |
|---|---|
| `auto` | The agent loop. Trivial turns get a direct reply. |
| `no_tools` | Answer directly from the model, no tool discovery and no loop. Useful for safety, compliance, and tests. |

`agentic` skips the trivial gate and otherwise runs the same loop as `auto`
— useful in tests, not something to pin in product code. Forced mode is
`context["mode"]` only. Any other value runs as `auto`. Parallel work is
`core.spawn_agents` from inside the loop.

From a bundle command, run a turn through the `core.agent_turn` command:

```python
# Default: the agent loop
result = motet.commands.run(
    "core.agent_turn",
    {"messages": [{"role": "user", "content": "What's the weather in Paris?"}]},
)

# Answer without tools
result = motet.commands.run(
    "core.agent_turn",
    {
        "messages": [{"role": "user", "content": "Summarize this text"}],
        "context": {"mode": "no_tools"},
    },
)
```

`motet.agents.turn(agent_id, messages, context={"mode": "no_tools"})` runs the same turn as a named agent. A turn's `context` takes only the caller's options (`mode`, `page_context`, handback tools, `max_tools`, Continue, prefilled tool calls); the model and limits go in `overrides`. The turn's data takes **`messages`**, a list of `{role, content}` items — there is no `prompt` field.

## Where a turn runs

Reasoning runs as distributed commands:

```mermaid
sequenceDiagram
    participant Client
    participant API
    participant Router
    participant TurnWorker as Worker running the turn
    participant OtherWorker as Worker serving a model or tool call

    Client->>API: Chat request
    API->>Router: Route core.agent_turn
    Router->>TurnWorker: Run the agent loop
    TurnWorker->>OtherWorker: Model inference
    OtherWorker->>TurnWorker: Return response
    TurnWorker->>API: Return result
    API->>Client: Return response
```

The loop itself runs in-process on the turn's worker. Model calls, tool
executions, and `core.spawn_agents` sub-agents are the parts that fan out to
other workers.

## How to shape what an agent does

There is no strategy plugin registry, and adding one is not how you extend
reasoning. You extend it by giving the agent more to reason *with*:

- **Add a tool.** The loop discovers registered tools, so a new `@motet.tool`
  is immediately available. See [Tools reference](./tool-ecosystem.md).
- **Add a command and call it from a tool.** Deterministic multi-step logic
  belongs in a command you invoke with `motet.do()`.
- **Encode a fixed process in a workflow.** For a known sequence of steps, a
  [workflow](./workflow-system.md) is a better fit than asking a model to
  rediscover the sequence each time.

## How to see what a turn did

Reasoning emits trace events rather than a metrics API. Inspect a run with
`motet traces list` and `motet traces show --trace-id <trace_id>`, or watch it live
with `motet traces watch`. Fan-out shows up as a `core.spawn_agents` tool
call with its sub-agents nested underneath. See
[Observability & Debugging](./observability-debugging.md).

## The limits

Fan-out has these:

| Limit | Behavior |
|---|---|
| Width | At most 8 tasks. More is rejected with the limit stated, never silently truncated. |
| Recursion | Sub-agents cannot fan out again — they do not receive the tool. |
| Scope | Sub-agents inherit the parent agent's tool filter, so they can never reach a tool the parent was denied. |
| Failure | One failed branch comes back marked as an error; the others still return. |
| Child limits | Each sub-agent has the default agent's limits: 100 rounds, the turn cost and prompt-token limits, no tool-time limit. A spawn of eight can spend up to eight times one turn's cost limit. |
| Your messages | A person can write to a sub-agent while it works, in the conversation its card opens. The sub-agent reads the message before its next step, and the parent sees it with the sub-agent's result. |
| Workspace | Sub-agents work in the parent conversation's workspace at the same time. Two that change the same file overwrite each other; give each a task that names its own files. |

Fan-out is available to agents that use tool **discovery**. An agent pinned to an explicit tool list or a prefix has a fixed grant that cannot be handed down faithfully, so the call is refused rather than guessed at.

## Where to go next

- [Agent Loop](./agent-loop.md): `core.agent_loop`, how a run goes, sub-agents
- [Turn budgets and Continue](./agent-loop.md#turn-budgets-and-continue): the limits that stop a turn
- [Workflows reference](./workflow-system.md): a fixed sequence, declared instead of reasoned
- [Tools reference](./tool-ecosystem.md): what the loop can call
- [Several agents on one problem](./advanced-concepts.md): a fixed panel, or a facilitator that picks who speaks
