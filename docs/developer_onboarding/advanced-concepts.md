# Several agents on one problem

For a developer who has shipped a bundle and now wants more than one agent on the same work. You will be able to choose between a workflow that fixes the cast and an agent that picks it, and you will know what Motet leaves for you to build.

A deployment can register many agents, each with its own system prompt, tool filter, model, and turn hooks. Agents come from bundles (`agents/agents.yaml`) or from core registration, and they are addressed by qualified ID: `core.default`, `expert-panel.synthesizer`.

There are two ways to route between them, and the difference is who decides.

## A workflow decides: declared routing

The `expert-panel` example bundle is the reference. Three agents analyze a topic, two of them concurrently:

```mermaid
graph LR
    T["Topic"] --> O["core.agent_turn<br/>optimist"]
    T --> S["core.agent_turn<br/>skeptic"]
    O --> SY["core.agent_turn<br/>synthesizer"]
    S --> SY
    SY --> R["Balanced assessment"]
```

Each step is a `core.agent_turn`, so every agent gets the full lifecycle — system prompt, memory reset, context preparation, tool access, and turn finalization — not just a bare LLM call. The synthesizer receives the other two responses templated into its user message:

```yaml
  synthesize:
    command_type: core.agent_turn
    command_data:
      agent_id: "expert-panel.synthesizer"
      messages:
        - role: user
          content: >
            --- OPTIMIST ANALYSIS ---
            {{analyze_optimist.final_response}}

            --- SKEPTIC ANALYSIS ---
            {{analyze_skeptic.final_response}}
    dependencies:
      - analyze_optimist
      - analyze_skeptic
```

Here the **workflow is the coordinator**. One agent's output becomes another's input because a step declared it, and the cast is fixed before the run starts. That is what makes the exchange inspectable and replayable.

See [`expert-panel`](../../motet-sdk/examples/bundles/expert-panel/) and [Build a workflow](./building-workflows.md).

## An agent decides: the facilitator pattern

When you do not know the cast in advance, put the choice in a tool instead of a graph. `MotetContext.agents.turn()` takes the agent ID as an argument, so a tool that exposes it as a schema field hands the selection to the calling model:

```python
from motet_sdk import get_motet_context, motet
from pydantic import BaseModel, Field

class InviteParams(BaseModel):
    """Who to invite and what to ask them."""
    agent_id: str = Field(..., description="Qualified agent ID to invite, e.g. panel.economist")
    message: str = Field(..., description="What to ask this agent")

@motet.tool(
    description="Invite another agent to respond and return what it said.",
    name="invite",
    schema=InviteParams,
)
def invite(params: dict) -> dict:
    """Ask another agent and return its reply."""
    p = InviteParams(**params)
    ctx = get_motet_context()
    result = ctx.agents.turn(p.agent_id, messages=[{"role": "user", "content": p.message}])
    return {"agent_id": p.agent_id, "response": result}
```

An agent holding this tool is a facilitator: its model reads the conversation, picks who should speak, and sees the reply come back as a tool observation. Because the facilitator's own agentic loop iterates, it can invite, read, and invite again — rounds come from the loop, bounded by `max_iterations`, not from a workflow construct.

The worked example is [`roundtable`](../../motet-sdk/examples/bundles/roundtable/): a facilitator plus three panelists, where `roster` lists who can be invited, `invite` runs the chosen agent and appends to a conversation-scoped transcript, and `transcript` feeds the closing synthesis. It is roughly 200 lines of bundle code with no runtime changes, and it is the dynamic counterpart to `expert-panel` above — same discussion, cast chosen at runtime instead of declared in YAML.

Two details in that bundle are worth copying. Panelists are configured with `tool_filter.mode: explicit` and no tools, so an invited agent answers and stops rather than convening a panel of its own. And each invite briefs its agent with the recent transcript, which is what makes a second round a response rather than a restatement.

[`plan-mode`](../../motet-sdk/examples/bundles/plan-mode/) shows the narrower form of the same call: its `start_plan` tool runs one fixed agent through `agents.turn()`. A facilitator is that call with the ID left open.

When the teammates are a fixed list, no bundle tool is needed: name them in the agent's `handoffs` and the built-in `core.handoff` tool delegates to one of them, in the same conversation ([Handoffs](./agents-reference.md#handoffs)).

## Choosing between them

| | Workflow | Facilitator tool |
|---|---|---|
| Who picks the next agent | You, at authoring time | The facilitator's model, per turn |
| Shape | DAG, no cycles | Loop, repeat until done |
| Cost | Fixed and predictable | One model call per routing decision |
| Debugging | Read the YAML | Read the transcript |

Prefer the workflow when the sequence is known — it is cheaper and you can diff it. Reach for a facilitator when relevance decides who participates.

## What a child agent gets

When an agent turn spawns another agent — through a workflow step, a bundle tool, or `core.spawn_agents` — the child gets its own loop context carrying `parent_agent_id`. A `core.spawn_agents` child runs as `core.subagent`: that agent's system prompt, rails, and hooks, plus the tools that task declared as its catalog. It does not inherit the parent transcript. Catalog search is opt-in per task (`discover: true`). Fan-in comes back as each child's full write-up. Transcript rows record which agent produced each message and whether that row is the conversation's root.

That bookkeeping is what lets a UI show a panel discussion as distinct, attributed voices instead of one interleaved blur. [Streaming Responses](./streaming-responses.md) covers the event shapes. The stream tags, the conversations a child is kept as and how a follow-up reaches it are under [Sub-agents](./agent-loop.md#sub-agents) on the Agent Loop page.

## How agents share what they found

Agents reach each other through a record the bundle keeps. There is no peer-to-peer message bus; a bundle writes what each agent contributed to its own `motet.state` and reads it back — `expert-panel`'s last workflow step, `record_discussion`, keeps each panelist's response, and `expert-panel.recall_discussion` is one agent querying what the others contributed, including from conversations that ended weeks ago. Where a message bus is ephemeral, this is durable, which is usually what you wanted.

How much of a person's memory each agent recalls is a setting of the stack, `MOTET_MEMORY_AGENT_SCOPE_MODE`: see [Agent segmentation](./memory-reference.md#agent-segmentation).

## What ships built in, and what you compose

Other multi-agent toolkits hand you a named abstraction — a group chat, a crew, a swarm. Motet ships the primitives and expects the pattern to live in a bundle. Nothing above required a runtime change:

| You want | You build it from | Shipped example |
|---|---|---|
| A facilitator that picks the speaker | An agent plus an `invite` tool over `agents.turn()` | [`roundtable`](../../motet-sdk/examples/bundles/roundtable/) |
| Rounds of agents responding to each other | The facilitator's agentic loop | [`roundtable`](../../motet-sdk/examples/bundles/roundtable/) |
| A shared record between agents | Bundle state: conversation-scoped for one discussion, user-scoped to keep it across conversations | [`roundtable`](../../motet-sdk/examples/bundles/roundtable/), [`expert-panel`](../../motet-sdk/examples/bundles/expert-panel/) |
| A fixed panel | A workflow with parallel `core.agent_turn` steps | [`expert-panel`](../../motet-sdk/examples/bundles/expert-panel/) |

The trade is real in both directions. You write more than you would with a group-chat class, and you get to decide the routing policy instead of inheriting one.

## The limits

- **The chat API binds one agent per turn.** A request selects an agent by `agent_id` and that agent owns the turn. In practice a facilitator can *be* that agent, so this constrains the entry point more than the behavior — but there is no built-in way to address several agents in one request.
- **No external agent interop.** Motet does not speak an inter-agent protocol such as A2A, so its agents cannot be discovered or called as peers by agents built on another stack. Cross-system reach is through MCP tools instead. Worth knowing if you need Motet to participate in an agent ecosystem you do not own.

## Where to go next

- [Example bundles](./example-bundles.md): `expert-panel`, `roundtable` and `plan-mode`, complete and runnable
- [Agents reference](./agents-reference.md): turn hooks and handoffs; sub-agents are on the [Agent Loop](./agent-loop.md#sub-agents) page
- [Reasoning](./reasoning.md): one agent fanning out to sub-agents with `core.spawn_agents`
- [Build a workflow](./building-workflows.md): the file a fixed panel is declared in
- [Memory](./memory-management.md): what an agent recalls
