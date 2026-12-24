# Agents reference

An agent's configuration in a bundle, the hooks around a chat turn, structured output, handoffs, and the input and registration of the `core.agent_loop` command. How the loop runs is in [Agent Loop](./agent-loop.md).

## Configuring agents in a bundle (YAML)

You can define agents for a bundle using a single **YAML file** that lists agent configurations. Each entry is merged into the agent config registry and namespaced as `{bundle_id}.{agent_id}` when the bundle is loaded.

### File location

Place the file in the bundle at:

- `agents/agents.yaml` or `agents/agents.yml`

Only one agents file is loaded per bundle.

### YAML structure

Top-level key **`agents`** must be a **list** of objects. Each object is an agent configuration. The deploy pipeline sets `bundle_id` automatically; you only define the per-agent fields.

| Field | Required | Description |
|-------|----------|-------------|
| `agent_id` | Yes | Bare agent name (e.g. `support`, `research_agent`). At runtime the agent is registered as `{bundle_id}.{agent_id}`. Prefer that qualified ID when calling the agent. |
| `system_prompt` | Yes | System prompt defining the agent's identity, behavior, and constraints. Name tools canonically (`plan-mode.write_plan`, `core.tools_search`); Motet shows the model each known tool name the way its tool list does. `{{model}}` reads as the model the turn runs on, such as `openai/gpt-5.4-mini`: a model cannot otherwise tell which one it is. |
| `display_name` | No | Human-readable name for the UI. Default `""`. |
| `description` | No | Short description of what the agent does. Default `""`. |
| `allowed_roles` | No | Roles allowed to invoke this agent. Default `["*"]` (any authenticated principal). |
| `selectable` | No | When true (default), chat UIs offer this agent as a new-conversation picker option. `core.subagent` is `false`: callable for spawn follow-up, not a start-a-chat choice. |
| `tool_filter` | No | How tools are selected for this agent. Default `{ mode: "discovery" }`. See below. |
| `turn_hooks` | No | Command names for orchestration phases (e.g. conversation_analysis, context_prepare, finalize, after_finalize). Optional; omit or leave null to skip a phase. See [Turn hooks](#turn-hooks) for order, purpose, and usage. |
| `output_contract` | No | Structured-output contract for this agent's turns. Constrains one finalize model call after the loop stops. A per-call `output_contract` on `AgentTurnData` wins when set. |
| `handoffs` | No | Qualified agent ids this agent may delegate to. `core.handoff` is in the tool catalog; this list is the grant (and the schema is pinned when the list is non-empty). Depth is capped at 2; an agent already on the path is not offered again. |
| `model_provider` | No | LLM provider override. Default null (stack default: `anthropic`). |
| `model_name` | No | Model name override. Default null (stack default: `claude-haiku-5-5`). |
| `model_profile_name` | No | Model profile for routing. Default null. |
| `temperature` | No | Sampling temperature (0–2). Default `0.2`. |
| `max_iterations` | No | Maximum tool rounds in a turn. Default `100`. The turn's cost, prompt-token and tool-time limits and the stall check usually stop a long turn first. |
| `max_model_calls` | No | Hard cap on model calls in a turn. Default null: three times `max_iterations`, and at least 30. |
| `max_cost_usd` | No | Stop the turn when its model cost reaches this many USD. Default null: `MOTET_AGENT_MAX_COST_USD` (2.50). `0` disables the limit. |
| `max_prompt_tokens` | No | Stop the turn when its prompt tokens not read from the provider's cache reach this count. Default null: `MOTET_AGENT_MAX_PROMPT_TOKENS` (500,000). `0` disables the limit. |
| `max_tools` | No | How many tool schemas the conversation keeps from turn to turn. The permanent shortlist members and a turn's keyword pins are always sent. Default `20`. |
| `history_tokens` | No | How much of the conversation's history the model sees, in tokens (at least 1000). Default null: `MOTET_HISTORY_TOKENS` (100,000). A turn sends less when half the model's context window, 80% of its first price step, half the turn's prompt-token limit or what half its cost limit buys is smaller. Older turns are dropped whole, about 20 at a time; the agent's prompt, memory facts and Files section are always sent. |
| `enable_thinking` | No | Enable extended thinking for capable models. Default `false`. |
| `reasoning_effort` | No | `"none"`, `"low"`, `"medium"`, `"high"`, `"xhigh"`, or `"max"`. Default `"medium"`. How deeply a reasoning model thinks; it applies with thinking on or off, and thinking on adds visible reasoning summaries. `"none"` asks for no reasoning where the model allows it. Providers support different subsets and the value is clamped to the closest supported level, so no request fails because a model lacks the level you asked for. |
| `skill_ids` | No | The skills this agent is offered, by canonical id (`my-bundle.my_skill`). Default null. See [Write a skill](./write-a-skill.md). |
| `skill_mode` | No | `"allowlist"` (default) offers only `skill_ids`; `"discovery"` offers every skill the agent can see, for the model to activate. |
| `skill_max_per_turn` | No | How many skills a person can ask for by name in one turn. Default `3`. |
| `memory_extraction` | No | Extract facts from this agent's turns in the background. Default null: on for a chat agent (`selectable: true`), off otherwise. The organization's memory policy can turn it off. |
| `allowed_surface_ids` | No | The surfaces this agent may be used on. Default null: every surface in the catalog. An admin's choice in Manage takes precedence. |
| `conversation_id_prefix` | No | Prefix for auto-generated conversation IDs. Default null. |
| `aliases` | No | Optional **global** bare shortcuts (e.g. `["helpdesk"]`) that resolve to this agent's qualified ID. Bare `agent_id` is **not** claimed automatically — two bundles may both use `agent_id: planner` as long as they do not both list the same bare alias. First deployer wins on collision. |
| `metadata` | No | Opaque metadata passed through to the agent context. |

**tool_filter** (optional) controls which tools the agent can use:

- **`mode`**: `"discovery"` (semantic discovery), `"explicit"` (fixed list), `"prefix"` (tool name prefix), or `"category"` (registry category).
- **`required_tools`** / **`required_workflows`**: In `mode: "explicit"`, the complete tool and workflow set (either may be empty). In other modes they are added to the selection.
- **`prefix`**: Tool name prefix when `mode: "prefix"` (e.g. `"admin."`).
- **`category`**: Registry category when `mode: "category"`.
- **`exclude_tools`**: Tool names to leave out, as the model sees them (a workflow is `workflow_<id>`).
- **`exclude_workflows`**: Workflow ids to leave out (`expert-panel.discuss`).
- **`no_workflows`**: When `true`, the agent gets no workflows. Default `false`.

**turn_hooks** (optional): each key is a phase name, each value is a command name (or for `context_inject` and `after_finalize`, a list of command names). See [Turn hooks](#turn-hooks) for what each phase does, execution order, and examples.

### Example

```yaml
# agents/agents.yaml
agents:
  - agent_id: "support"
    aliases: ["helpdesk"]
    display_name: "Support Agent"
    description: "Example support-oriented bundle agent."
    allowed_roles: ["*"]
    system_prompt: "You are a support specialist. Be concise and solution-oriented."
    tool_filter:
      mode: "discovery"
    turn_hooks:
      conversation_analysis: "core.conversation_analysis"
      context_prepare: "core.prepare_context"
      finalize: "core.finalize_turn"
```

After deploy, this agent is available as `my-bundle.support` (assuming the bundle name is `my-bundle`) and can be used with `motet.agents.turn("my-bundle.support", messages=[...])` or via the chat API with `agent_id: "my-bundle.support"`. The optional alias `helpdesk` also resolves to that qualified ID in chat. Prefer qualified IDs in code and APIs; use `aliases` only when you want a short global chat name.

### References

- For bundle layout and deploy, see [Your first bundle](./your-first-bundle.md) and [Publish and install a bundle](./bundle-scoping-and-visibility.md).
- The full config model is `AgentConfig` in the agent registry (same fields as above).

## Turn hooks

**Turn hooks** are optional orchestration phases that run around each chat turn. They are configured per agent (e.g. in `agents/agents.yaml` under `turn_hooks`). Each hook is a **registered command name**; when set, that command is looked up and run at a specific point in the turn. When a hook is omitted or null, that phase is skipped. An unknown name is rejected when the agent is loaded, and at turn time it warns and skips — except `finalize`, which falls back to `core.finalize_turn` so a typo cannot drop the transcript. A core command that only Motet sends (`open_to` is null on `GET /api/v1/commands/{command_type}`) is refused in any slot.

### Execution order

For each incoming turn, hooks run in this order:

1. **conversation_analysis** — Analyze the conversation (e.g. intent, complexity). Off by default; no dimension runs unless you ask for one. The result is attached to the turn for your own commands to read.
2. **context_inject** — Run one or more commands (in order) that can add system messages and merge context into the turn. Used to inject dynamic context (e.g. user preferences, retrieved docs) before reasoning.
3. **context_prepare** — Recall and prepare context (e.g. relevant memory, conversation summary). The returned “prepared messages” replace the conversation history passed into the core reasoning step.
4. **Core reasoning** — `agent_turn` calls `run_agent` on this worker (not `motet.do(agent_loop)` — that hop would park a second slot for the whole turn). Same loop engine as `core.agent_loop`. Nothing inspects the message beforehand to pick a different executor. If the work splits into independent lines of inquiry, the loop fans them out with `core.spawn_agents` — those children *do* use `core.agent_loop` on other workers — and synthesizes the results.
5. **finalize** — After the response is produced, persist the turn (store the transcript) and dispatch background fact extraction for it.
6. **after_finalize** — Run one or more commands (in order) after the turn is finalized, for optional export and observability (e.g. push the turn's usage and cost to an external system). These run only on completed turns, and they are **fail-soft**: a failure is logged and the turn still succeeds.

There is no hook for choosing a reasoning strategy, and that is deliberate. Predicting how a request should be executed from its first sentence means deciding before the evidence arrives — the tool results, the file contents, the search hits. Every chat turn starts the loop and decides for itself once it knows something — including whether to fan out. If you need to override that from the outside, set `context["mode"]` on the request — `auto`, `no_tools`, or `agentic` — rather than configuring the agent. See [Reasoning](reasoning.md).

### Hook reference

| Hook | Type | Purpose | Typical command |
|------|------|---------|------------------|
| **conversation_analysis** | single command | Intent/complexity analysis before reasoning. All dimensions are opt-in; the output is informational and does not steer execution. | `core.conversation_analysis` |
| **context_inject** | **list** of commands | Run in order; each may add system messages and/or a context patch. Commands receive messages and context; return `system_messages` (or `system_prompt`) and/or `context_patch`. | Custom or bundle commands |
| **context_prepare** | single command | Recall memory and return prepared messages used as the conversation history for reasoning. | `core.prepare_context` |
| **finalize** | single command | After the assistant response, store the turn and update memory. | `core.finalize_turn` |
| **after_finalize** | **list** of commands | Run in order after the turn is finalized, for optional export/observability. Commands receive the messages, assistant response, agent id, token usage, cost, model, and turn context. Return values are ignored. Fail-soft. | Custom or bundle commands |

- **context_inject** and **after_finalize** are the two hooks that take a **list**. Each entry is a command name, invoked in order.
  - For **context_inject**, returned `system_messages` are inserted into the conversation history and `context_patch` is merged into the turn context. Use this to add per-turn context (e.g. from a RAG or user-settings command) without replacing the main agent logic.
  - For **after_finalize**, output is discarded — the hook exists for side effects. It never replaces `finalize`: persisting the turn is still that hook's job.
- All other hooks take a **single** command name string. Use the core commands above for default behavior, or point to your own command if you need custom logic (e.g. a different memory backend).

Every `turn_hooks` slot resolves through the command registry. `context_inject` is additive — it may append system messages and merge a context patch, but it cannot replace history. Set a slot to a registered command name, or omit it to skip that phase. `finalize` is the turn's commit step: an unknown name falls back to `core.finalize_turn` so a typo cannot drop the transcript.

**after_finalize is fail-soft, on purpose.** An export that is down, misconfigured, or missing credentials must not cost the user their answer, so failures are logged and swallowed. The flip side is that a broken export is quiet — check worker logs if data stops arriving, rather than expecting a failed turn.

Your command only needs the fields it uses; declare them on its data class and omit the rest. A usage exporter might take just `messages`, `assistant_response`, `usage`, `cost_usd`, and `model`. Note that `cost_usd` is absent (not `0.0`) when a turn's model calls are unpriced, so treat a missing cost as "unknown" rather than free.

### Using turn hooks in agent YAML

In `agents/agents.yaml`, set `turn_hooks` on an agent to enable the phases you need. Omit a key to leave that phase as default or skipped:

```yaml
agents:
  - agent_id: "support"
    system_prompt: "You are a support specialist."
    turn_hooks:
      conversation_analysis: "core.conversation_analysis"
      context_prepare: "core.prepare_context"
      finalize: "core.finalize_turn"
    # context_inject not set = no extra context injection
```

To add custom context (e.g. from a bundle command) before reasoning:

```yaml
turn_hooks:
  context_inject: ["my-bundle.inject_user_prefs", "my-bundle.inject_retrieved_docs"]
  context_prepare: "core.prepare_context"
  # ... other hooks
```

To export each turn's usage and cost after the turn completes:

```yaml
turn_hooks:
  finalize: "core.finalize_turn"
  after_finalize: ["my-bundle.record_turn_usage"]
```

Your context-inject commands should accept the turn’s messages and context and return `system_messages` (list of system message contents or dicts with `content`) and/or `context_patch` (dict merged into the turn context). The same payload includes a read-only `analysis` field when conversation analysis ran, so a context-inject command can act on that verdict without classifying the turn a second time.

## Structured output

When an agent should return JSON (or any schema-constrained shape) instead of free prose, set `output_contract` on the agent. After the loop stops, Motet makes **one** constrained model call against that contract. A per-call `output_contract` on `AgentTurnData` wins if you pass one. A turn with no contract makes no extra call.

A contract with a `json_schema` asks for JSON in that shape. `format: json` alone asks for JSON of any shape. `format: text` asks for free text, and a schema beside it is not used.

If the result does not validate, the turn **errors** — it does not silently fall back to prose. One retry is allowed, with the validation error in context. A `no_tools` turn attaches the contract to its single model call so it does not pay a second hop.

Put the contract on the agent when that agent always returns that shape. Put it on the call when a workflow step or test needs a one-off override without editing YAML.

```yaml
output_contract:
  json_schema:
    type: object
    required: [priority, summary]
    properties:
      priority: { type: string, enum: [low, medium, high] }
      summary: { type: string }
```

## Handoffs

`handoffs` is a list of **qualified teammate ids** this agent may delegate to (`my-bundle.reviewer`). That list is the **grant**. The tool is `core.handoff`, and it lives in the catalog the same way `core.spawn_agents` does — a discovery agent can find it. The schema is also **pinned** when the list is non-empty and depth is under 2, so a declared facilitator does not need a search hop first. It is not always-sticky: agents without teammates do not carry the schema. A teammate answers on the conversation's surface, so one that may not be used there (its `allowed_surface_ids`, or the organization's override) is not offered on that surface.

The handler fail-closes if this agent declared no teammates, the target is not on the list, depth has hit 2, or the target is already on the path (no A→B→A). The child turn shares principal, tenant, and conversation; the result comes back as one observation with usage rolled into the parent. This is not impersonation, and it is not `core.spawn_agents` — spawn is a task list on parallel workers; a handoff is a named peer, sequential, same conversation.

```yaml
handoffs:
  - my-bundle.reviewer
  - my-bundle.researcher
```

The model calls `core.handoff(agent_id="my-bundle.reviewer", message="...")`.

## AgentData (input model)

Defined in `motet/core/reasoning/react/agent_data.py`. Key fields:

| Field | Type | Default | Description |
|-------|------|--------|-------------|
| `agent_id` | str | `"agent"` | Loop label (`loop_id`), not a registry lookup. Default `"agent"`. Spawn children use `{parent}.spawn-N`. Passing `core.default` does not load that agent's config. |
| `use_task_stream` | bool | `False` | When `True`, write events to the task-level stream instead of a scoped per-agent key. Set by `agent_turn` and `core.spawn_agents`. |
| `input` | str | required | The input to the agent: user message, sub-task prompt, or instruction. |
| `conversation_history` | list | `[]` | Conversation history; copied into the loop context for isolation. |
| `parent_agent_id` | str \| None | None | Parent agent for nested sub-agents (same field on LoopContext and the loop). |
| `base_stream_key` | str \| None | None | Base stream key; when None, derived from `motet.task_id`. |
| `metadata` | dict \| None | None | Opaque metadata passed into LoopContext. |
| `tools` | list \| None | None | When provided: passed to AgenticLoopData, **skip registry discovery**. When None: discovery runs in agentic_loop. |
| `max_iterations` | int | 100 | Max tool rounds for the agentic loop. |
| `max_tools` | int | 20 | How many tool schemas the conversation keeps from turn to turn. The permanent shortlist members and the turn's keyword pins are always sent. |
| `model_provider` | str | `"anthropic"` | Provider for discovery/inference (stack default). |
| `model_name` | str | `"claude-haiku-5-5"` | Model name for discovery/inference (stack default). |
| `model_profile_name` | str \| None | None | Optional model profile for routing. See [Canonical LLM Protocol](./canonical-llm-protocol.md). |
| `temperature` | float | 0.2 | Sampling temperature. |

## Command configuration

`core.agent_loop` is registered as a distributed command with:

- **Timeout**: 300 seconds
- **Component**: `core`
- **Streaming**: Enabled (`streaming_enabled=True`)

So it runs on the tenant's Core seat (never on a device, platform worker or bundle seat), and supports task-level streaming for the UI.
