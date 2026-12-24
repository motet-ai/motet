# Commands (`motet.core.commands`)

The command framework, and the built-in command library written on top of it.

## Layout

| Path | Contents |
|------|----------|
| `base.py`, `base_command_data.py`, `response_models.py` | The vocabulary: `Command`, `BaseCommandData`, command envelopes and typed errors |
| `command_data_registry.py`, `command_type_registry.py` | Command type → payload class, and type registration |
| `decorator.py` | `@motet.command` (`resumable` opts into journaled re-entry — see `continuation.py`); re-exports `MotetContext`. Calling a decorated command inside a running one builds a child instance with the caller's ids, cancel scopes and a copy of its metadata, the same context a `(command, data)` child of `do` / `join` gets; an explicit `metadata=` replaces the caller's; `activity="..."` gives the command a row in a client's activity view |
| `activity.py` | `write_activity`: the `activity` frame the decorator writes for a labelled command (`running` on the body's first entry, then `done` or `failed`, never on a resumed slice), to the command's stream when it is a task response stream and otherwise to the task's; a failure carries the public code, a fixed message and `error_ref`, never the error's text |
| `context/` | MotetContext (`core`, `helpers`, `descriptors`, `state`, `composition`, `streaming`, `observers`). `motet.state` is the running bundle's key-value state, keyed by the command's identity and scope; values are sealed under the tenant's key, at most 256 KB, and every write is logged to the tenant's change log. `motet.commands.get` returns a `CommandHandle`, which composition accepts where it accepts a command function. `join` unwraps child envelopes on both the success path and `GatherExecutionError.partial_results`. Helpers raise on infrastructure failure; `tools.execute` returns the tool observation dict. `motet.vault` binds this command's identity — do not pass a context argument — and refuses platform credentials and tenant encryption keys (reads and writes); runtime code that reads a platform provider key uses `runtime_vault_client`. |
| `distributed.py` | `DistributedCommand` base, routing, registry, execute |
| `distributed_types.py` | `ScheduleType`, `DistributedCommandContext` |
| `distributed_serialization.py` | Redis / msgpack transport mixin |
| `distributed_streaming.py` | Task/command stream helpers mixin |
| `distributed_responses.py` | Success/error response mixin |
| `command_data_classes.py` | Payload models for the built-in commands |
| `concurrency.py` | Composition primitives: gather and map commands, and the child routing `motet.dispatch` runs in the caller (`_route_children`; dispatch has no coordinator command). Gather/map fan-in loads Motet `cmd:outcome` first and BLPOP-waits only leftovers (#242); a missed result wake cannot hide a stored envelope. An absent outcome is the normal answer to that first look, so the join reads through the manager's `find_command_wait_outcome` (None, no log line) rather than `retrieve_command_wait_outcome` (raises `CommandResultMissing`); a stored outcome that does not decrypt (`RecordUnreadable`) fails the gather or map with that error instead of waiting for a child that already ran, an outage on that read fails it as itself, and a child whose wake said finished with nothing stored warns. Join wait limits inherit remaining parent time and cover child max + 30s. EventBus events are observability. Dispatch stays fire-and-forget and raises only when no child can be routed. A child with no eligible worker fails alone and its siblings run; a product tenant's child first wakes its released seat (the parked dispatch's wake, once per tenant and bundle) and is routed again. |
| `continuation.py` | Journaled re-entry for `@motet.command(resumable=True)`: `suspend=True` waits on `do`/`join`/`apply`/`maybe` release the worker slot; a Redis continuation node (barrier + resume metadata, tenant-prefixed, clear) and a journal of composition results (a parked call's response sealed under the tenant's key, opened at replay; an awaiting entry holds child ids) let the body re-enter from the top when children complete. Resume slices reuse the first slice's transport waiter id; an epoch guard drops stale duplicates; the sweeper (run from the parent-coordinator cleanup thread) fails expired nodes closed and re-enqueues resumes lost to worker death. `dispatch` is journaled in resumable bodies so replay does not re-fire it. Children are routed before the node is written; a child with no worker wakes a released seat once, the same wake a parked dispatch runs. A resume slice is routed the same way: a resumed command whose seat is released (its tenant's, or its hosted bundle's) wakes it once and is routed again, and one still unroutable or whose wake failed fails closed; a bundle command's resume never falls back to another worker. The sweeper only requests a wake and routes on a later sweep. |
| `suspend_policy.py` | Wait policy: env flag AND an active continuation journal. `suspend_turn_waits` (`MOTET_TURN_SUSPEND_WAITS`) and `suspend_workflow_waits` (`MOTET_WORKFLOW_SUSPEND_WAITS`) flip independently. |
| `once.py` | Allocate-once string cache (`cmd:wf_run:`, isolate mint, spawn child ids) so journal re-entry reuses the same identities. |
| `builtin/` | The built-in command library: memory, model, tool, rag, artifacts, conversation, derivation, schedule, reasoning, agent, workflow, transform, worker_lifecycle, tenancy, devices, previews (`core.preview_wake`: wakes a sleeping preview's workspace for its owner) |

## Why this is one package

Reasoning, tools, memory, artifacts, and workers all *write* commands, so they
all need the `Command` base, `BaseCommandData`, and the
response models. They are peers that share a framework.

The built-in commands live here too, in `builtin/`, rather than being scattered
into the domain packages they serve. Two reasons. They reach their domains
through the injected context (`motet.memory.recall(...)`) rather than through
imports, so scattering them would collapse no dependency edge. And `MotetContext`
dispatches to them, so keeping them in the same package makes that edge internal
instead of a framework-to-library back-edge.

```mermaid
graph TD
 F["motet.core.commands<br/>framework + builtin/"]
 R[reasoning] --> F
 T[tools] --> F
 M[memory] --> F
 A[artifacts] --> F
 W[workers] --> F
 O[orchestration] --> F
 B[bundles] --> F
```

Nothing in the framework layer imports `orchestration` or `reasoning` at module
scope. **Keep it that way.**

## Registration is explicit

`@motet.command` registers a command when its module is imported, and
those modules are listed in `COMMAND_MODULES` (`command_modules.py`).
`DistributedCommand._ensure_commands_registered` imports them one at a time:
a module that fails to import is logged at error
(`command_module_import_failed`) and costs only its own commands. A worker
asked for a type it does not hold raises `UnknownCommandTypeError` with its
registry size and boot id, and the task layer answers the caller at once.

**Adding a command module means adding it to that list.** Package `__init__`
does not import every sibling as a backstop, so an unlisted module is an
unregistered command: workers reject it at runtime with "Unknown command
type", and no unit test will catch it.

## What lives elsewhere

- **`motet/core/orchestration/`** — `agent_turn.py` and `turn/`, the turn
 lifecycle. Those genuinely are orchestration.
- **`motet/core/bundles/`** — bundle deploy, hot-reload, and image build.
- **`motet/core/checkpoints/`** — the turn checkpoint store.

## Architecture Overview

```mermaid
graph LR
 C[Command Creation] --> R[Distributed Routing] --> E[Worker Pool Execution]
 E --> A[Result Aggregation] --> S[Serialization & Transport] --> H[Command History]
```

## Core Components

### Base Infrastructure

> Import `Command` / `CommandContext` / `CommandStatus`,
> `BaseCommandData`, the response models, and both registries from
> `motet.core.commands`. Prefer
> `from motet.core.commands.decorator import MotetContext`
> or `from motet.core.commands.context import MotetContext`.

#### Command Execution Engine (Distributed)
- Use `DistributedCommandInvoker` for distributed command execution with routing
- Provides tracing integration, resilience patterns, and worker coordination
- Maintains command history with configurable limits
- Supports both local and distributed execution modes

#### `distributed.py` - Distributed Command Infrastructure
- **`DistributedCommand`**: Base class for commands that can be distributed across workers (mixins for serialization, streaming, and response envelopes; types in `distributed_types.py`)
- **`DistributedCommandContext`**: Enhanced context for distributed execution
- Public import path: `from motet.core.commands.distributed import …`

**Where a command runs:** every command belongs to one component
(`motet.core.workers.components.component_of`), computed from its name and
data; the router sends it to a worker that serves that component. Commands
declare no routing requirements.

#### `utils.py` - Utility Functions
- **`format_tool_observation_text`**: Formats tool results for display
- Tool transcript persistence/reconstruction uses `tool_invocation` + renderers

#### `command_data_classes.py` - Command Payloads
The payload models for concrete commands live here; their shared base
(`BaseCommandData`, `MessageFieldMixin`) is in
[`motet.core.commands`](./README.md).

- **`BaseCommandData`**: Common fields (conversation_history, reasoning_context, metadata, execution_hints) for every command payload
- **`MessageFieldMixin`**: Automatic `Message` deserialization for a `messages` field
- **`unknown_command_data_keys(data_class, payload)`**: Single source of truth for keys a data class would silently drop (`extra="allow"` respected)
- **`validate_command_data(command_type, command_data)`**: Validates a payload against the registered data class and returns an actionable error string, or `None` when valid

```python
from motet.core.commands.command_data_classes import (validate_command_data,)

validate_command_data("core.agent_turn", {"messages": [{"role": "user", "content": "hi"}]}) # None
validate_command_data("core.agent_turn", {"message": "hi"})
# 'unknown command_data field(s) for core.agent_turn: message. Valid fields:...
# Did you mean "messages": [{"role": "user", "content": "..."}]?'
validate_command_data("core.tool_execution", {"tool": "core.web_search"})
# "unknown command_data field(s) for core.tool_execution: tool. Valid fields:..."
```

There is one canonical turn shape — `messages` as a list of `{role, content}` items.
No alias keys (`message`, `prompt`,...) and no bare-string coercion: misnamed keys
and string `messages` are rejected with actionable errors that name the correct
shape, so an LLM caller self-corrects in one retry.

Unknown keys are rejected rather than ignored. Pydantic drops extras silently, so
without this check a payload like `{"message": "hi"}` for `core.agent_turn` is
accepted, `messages` stays empty, and the turn runs with no user input — surfacing
much later as a provider error. Callers that create schedules (`core.schedule_command`
and `POST /api/v1/schedules`) validate at creation time, because a schedule is
immutable and may be recurring. A schedule's core target must also be
open to members (`open_to.schedule_target_refusal`), when the schedule is made and again
when it fires. Every other entry point gets warning-mode visibility:
`DistributedCommand._deserialize_command_data` logs `command_data_unknown_fields_dropped`
whenever a payload carries keys the data class discards.

## Who can use a core command (`open_to.py`)

A core command says who can use it, meaning who can ask for it by name outside Motet's own code.
It has one of three `open_to` levels, each wider than the one before. A decorator that states none
gives `OpenTo.INTERNAL`:

```python
@motet.command(description="...")                           # OpenTo.INTERNAL: only Motet's own code sends it
@motet.command(open_to=OpenTo.AUTHORS, description="...")   # a workflow step, a turn hook, bundle code
@motet.command(open_to=OpenTo.MEMBERS, description="...")   # the execute route, a schedule, and everywhere above
```

`open_to_refusal(registration, needs=...)` answers at each place that turns a written name into
a command. A platform admin may run any command through the execute route. A bundle's command
is registered as `OpenTo.MEMBERS` whatever it states. `GET /api/v1/commands` gives each command's
level (`members`, `authors`, `internal`), which Manage's Commands page and `motet command list` show. Motet's own code imports a command and sends it, so it never asks. A
new place that takes a name calls the same check; `tests/unit/core/commands/test_open_to.py`
fails until it is listed there.

## Command Categories

### 1. Conversation Analysis (incl. Intent) (`conversation_analysis/`)

Intent classification is handled by the conversation analysis system (`core.intent_analysis`).

#### `conversation_analysis` (decorator-based)
Orchestrates multi-dimension analysis. **No dimension runs by default**: `intent`, `context`, `complexity`, `tone`, and `user_profile` are all opt-in. They remain available for callers that want the labels for their own purposes. Use `ConversationAnalysisData` for the payload.

Routing tiers: trivial turns (closed allowlist of greetings/acks/thanks) skip analysis entirely and qualify for the direct-answer short-circuit; short/moderate turns get LLM-free lightweight analysis; complex turns get full parallel LLM analysis. An allowlisted ack answering a pending assistant proposal ("Should I send it?" → "ok") never skips — `agent_turn` reads the `pending_action` marker from the latest root assistant message in the canonical transcript and passes a routing hint (`ConversationAnalysisData.pending_action`) with the classified reply, yielding dedicated reasons (`confirm_pending_action`, `decline_pending_action`, `stale_pending_action`, `ack_to_pending_action`); stale markers still disable the skip but require re-confirmation before acting. The marker is the single source of truth for pendingness: without a fresh/stale hint the command applies no transcript reads or text heuristics of its own. On a fresh confirm the prior turn's tool shortlist is pinned into tool discovery; on an unconsumed deferral `finalize_turn` carries the marker forward (capped). Every routing decision is logged (`conversation_routing_decision`) and counted in daily Redis hashes surfaced at `GET /api/v1/debug/routing/stats`.

Lightweight analysis still emits an `intent` label, but nothing routes on it. A turn that genuinely needs parallel work calls `core.spawn_agents` mid-loop, once it knows — as an ordinary tool, keeping its history and its control of the turn.

On a turn, analysis inherits that turn's provider and model — the same pair `core.spawn_agents` sub-agents inherit — unless `MOTET_ANALYSIS_MODEL` is set. A model pin without a provider keeps the turn's vendor; set `MOTET_ANALYSIS_PROVIDER` only to send analysis elsewhere. Direct calls with both unset still let `model_inference` resolve the stack defaults. Pin `analysis_model` / `analysis_provider` on the data to override a single call. Each dimension attaches an `OutputContract` built from its `*Result` model, so adapters that can constrain generation do — JSON Schema on OpenAI and Gemini, GBNF grammar locally, a forced tool on Anthropic — and the rest degrade to the prompt plus the dimension's heuristic fallback. Because those result models are the schema source, `Complexity` from `motet.core.reasoning.constants` is literally what the model is asked to emit, and editing it changes the contract. The five dimensions share one body, `conversation_analysis/classifier.py` (`run_classifier`: messages, settings at temperature 0.1 with no provider built-in tools, the output contract, code-fence stripping, JSON parse, the heuristic fallback; `history_block`: the last 10 messages of history); each dimension module keeps its prompt, result model, token cap and fallback.

#### `intent_analysis` (decorator-based)
Focused intent-only analysis. Use `IntentAnalysisData` for the payload. Classifies user intent (greeting, question, task_request, etc.), confidence levels, and strategy hints.

**Purpose:**
- Classify user intent and recommend reasoning strategy
- Used in PREPARING phase via `conversation_analysis` or directly as `intent_analysis`

**Worker Requirements:** `REASONING`, `MODEL_INFERENCE`

### 2. Memory Commands (`memory.py`)

#### `memory_store` (decorator-based)
Stores one row in the caller's tenant and project. Use `MemoryStoreData` for the payload. A principal or global row (`long_term`, or `scope_type` `principal`) is a fact with `source`, `kind`, `subject`, `entities`, `confidence`, `pinned`, `safety_critical` and `evidence_span` (`pinned=True` is an explicit pin; `safety_critical` pins; omitted, a stated or confirmed profile fact is pinned automatically); a current fact with the same subject is superseded. Other rows are conversation episodes and turn scratch, written by the runtime. Long-term rows queue `memory_vector_index`.

#### `memory_vector_index` (decorator-based)
Embeds one stored long-term row into the tenant's vector index (embedding and retrieval fields, never text).

#### `conversation_search` (decorator-based)
Passages from the caller's own conversations in the project (`ConversationSearchData`: `query`, `limit`, `since`, `until`, `include_current`, `include_older`): exchanges and summaries by meaning, keywords and date, never injected into a turn; `include_older` (or nothing else matching) also runs the detailed search over the caller's shelved conversations on the platform (`core.conversation_older_search`). Command code calls it as `motet.conversations.search(...)`; bundle code needs `conversations: read`, also when it reaches the tool. `core.memory_index_exchange` (`builtin/memory_extraction.py`, `MemoryIndexExchangeData`) writes the exchange row a turn adds, dispatched by `after_turn`.

#### `memory_recall` & `memory_forget` (decorator-based)
Recall of the caller's and the project's facts (`MemoryRecallData`: `query`, `limit`, `include_superseded`; by meaning for a query, newest first without one) and forget of the caller's facts (`MemoryForgetData`: `memory_ids`, `description`, `subject`). `description` forgets the facts that match it by meaning, and `subject` the current facts stored under a subject; they come back under `forgotten`, or the closest current facts under `candidates` when nothing matched. A forgotten fact takes the facts it superseded with it (`cascaded`).

**Worker Requirements:** `MEMORY_OPERATIONS`, `VECTOR_OPERATIONS`, `EMBEDDINGS`

### 3. Model Commands (`model.py`)

#### `model_inference` (decorator-based)
Executes LLM inference across distributed workers. Use `ModelInferenceData` for the payload.

**Features:**
- Multi-provider support (OpenAI, Anthropic, etc.)
- Configurable temperature, max_tokens
- Automatic model selection and load balancing

#### `model_stream` (decorator-based)
Handles streaming model responses. Use `ModelStreamData` for the payload.

**Features:**
- Real-time token streaming
- SSE (Server-Sent Events) support
- Backpressure handling

#### `embedding_generation` (decorator-based)
Generates embeddings for text content. Use `EmbeddingData` for the payload.

**Worker Requirements:** `MODEL_INFERENCE`, `MODEL_STREAMING`, `EMBEDDINGS`

### 4. Orchestration Commands (`motet/core/orchestration/turn/`)

The `motet/core/orchestration/turn/` package owns the agent-turn surface:

- `turn/agent_turn.py` — `@motet.command` `agent_turn` entry (prepare → hooks → reason → complete) and turn-lifecycle helpers
- `turn/prepare.py` — message / model-policy / input / tool-schema helpers
- `turn/complete.py` — media collection + the terminal stream/return path
- `turn/outcome.py` — `TurnOutcome` / `HandedBackToolCall` classifier + suspended/auth gates (shared finalize policy)
- `turn/resume_agent_turn.py` — `@motet.command` `resume_agent_turn` (orchestration-owned resume: calls Turn Runtime `resume_turn`, then the same outcome gate + finalize + complete path)
- `turn/runtime/` — Turn Runtime: `persist.py` checkpoint writes, `resume.py` private re-entry, `start.py` / `resume_turn` / `continue_after_budget` return `TurnResult`
- `turn/phases.py` — the surrounding commands (`prepare_context`, `finalize_turn`, `page_context`)
- `turn/__init__.py` — re-exports the public API

Hooks run inline in `agent_turn`.

**Features:**
- Selective memory clearing
- Initialization phase support

#### `prepare_context` (decorator-based)
Prepares execution context for reasoning. Use `PrepareContextData` for the payload.

**Features:**
- Context gathering and preparation
- Memory retrieval and formatting
- Environment setup

#### `finalize_turn` (decorator-based)
Finalizes conversation turns and cleanup. Use `FinalizeTurnData` for the payload. When the assistant response ends with a question, a heuristic `pending_action` marker (question text + this turn's tool shortlist) is attached to the root assistant message in the canonical transcript; `FinalizeTurnData.pending_action_carry` re-attaches an unconsumed deferred proposal (capped carry-forward).

The transcript row is written inline on the worker (`motet.memory.store_row` runs `core.memory_store`'s checks without a command round trip). Then, on a completed root turn, `after_turn` (`builtin/memory_extraction.py`) dispatches one `core.memory_after_turn` (`motet.dispatch` routes and enqueues it in the caller, no wait), which applies the organization's memory policy: it indexes the exchange, dispatches `core.memory_extract` (chat agents by default; never a sub-agent turn, a "don't remember this chat" conversation or a trivial message) and reschedules the conversation's summary, dispatching the person's own due `core.memory_summarize` commands. It never fails the turn.

**Worker Requirements:** `MEMORY_OPERATIONS`, `TASK_SCHEDULING`

#### `memory_extract` and `memory_summarize` (decorator-based)
Background memory (`builtin/memory_extraction.py`). `core.memory_extract` (`MemoryExtractData`: the turn's user messages, the agent's previous message as context, tool previews as evidence, the turn id and agent) re-checks the policy, the conversation's switch and the monthly extraction budget, then makes one call to the organization's extraction model through `core.model_inference` and writes the checked ADD / UPDATE / NOOP / CONFLICT operations (`motet.core.memory.extraction`). `core.memory_summarize` (`MemorySummarizeData`) writes or refreshes a quiet conversation's summary. Both return an `outcome` and ids and counts, never fact text; a refusal or malformed answer writes nothing and is not retried. A failed model call completes the command with `outcome: "model_failed"`, the failure's `error_code`, message and `retryable`, logs `memory_extraction_failed` and counts toward the organization's extraction health (`motet.core.memory.extraction_health`); it is not retried. `extract_turn(motet, data, call_model=...)` is the extraction body with an injected model (the memory evaluation replays recorded answers through it).

**Worker Requirements:** `MEMORY_OPERATIONS`

#### Turn outcome gate + resume (issue #147)
`classify_loop_outcome` maps loop payloads to `complete` / `suspended` / `auth_required` with an explicit `should_finalize` bit. Suspended and auth_required skip the completed-turn finalize. `agent_turn` and `resume_agent_turn` branch on `TurnResult.kind`; a `suspended` kind emits a terminal `suspended` stream event (or nested `agent_turn_suspended`) carrying typed `handed_back_tool_calls` and returns `suspended: true`.

A second bit, `history_only_finalize`, distinguishes the two incomplete outcomes. Suspension writes nothing because its resume writes the single transcript for the logical turn. `auth_required` has no checkpoint and no resume handle — the user authorizes out of band and starts a new turn — so it stores conversation history with `update_memory=False`; otherwise the question and the authorization prompt would both be lost. The gate decides *when* to persist; the caller supplies a `persist_history` callback because only it has the turn's messages and transcript sequence.

An `auth_required` answer carries what the thread's card reads: the entry's `state`, the `action` that fixes it, the `entry`, its `kind` (`sign_in` or `token`), the `consumer`, a `reason` and the endpoints. `builtin/auth_handler.py` names those fields once (`AUTH_CARD_FIELDS`) and fills them with one function (`auth_card_fields`), which the tool's answer, the sign-in tools' answers, the loop's `auth_required` frame, the turn's `end` frame and result, and a paused workflow's challenge all use. The turn's stored text (`to_user_message`) names the action for the state, since a reloaded conversation shows the text and not the card.

Gate and completion responses still carry `stop_reason` / `suspended` / `outcome` on the public command dict. In-process callers and the OpenAI facade resume mapper consume `TurnResult.kind`.

Resume path: prefer `core.resume_agent_turn` (orchestration). It calls Turn Runtime `resume_turn` (checkpoint load, observation validation, loop re-entry; returns `TurnResult`; in-process, not a queued worker command), then applies the same TurnOutcome gate + `finalize_turn` + `complete_agent_turn` as a normal completed turn. The transcript it finalizes is rebuilt from the checkpoint via the shared `build_resume_history`, so the resume response does not carry every message back across the worker boundary. The OpenAI-compat facade resume (agent mode and hosted_tools mixed/client handback) dispatches `resume_agent_turn` and maps `TurnResult.kind`.

#### Prompt policy (`metadata.prompt_policy`)
By default `agent_turn` prepends the agent’s configured `system_prompt` (motet_system_primary). Agents may set `metadata.prompt_policy: client_system_primary` so inbound client `role=system` messages stay first and the agent `system_prompt` is appended as a Motet capability appendix — used by the `cursor.backend` OpenAI-compat example bundle. Protected prefix messages survive context token-budget trimming (`motet.core.agents.prompt_policy`).

### 5. Tool Commands (`tool.py`)

#### `tool_execution` (decorator-based)
**The primary command for executing any tool through distributed workers.**

**Supported Tools:**
- **Built-in tools**: `core.web_search`, `core.http_get`, `core.device_file_read`, `math_eval`
- **MCP tools**: `mcp.playwright.*`, `mcp.weather.*`
- **Memory tools**: `core.memory_store`, `core.memory_recall`, `core.memory_forget`
- **Custom tools**: Any registered tool

**Features:**
- Parameter enhancement using conversation context
- Automatic tool result formatting
- Error handling and retries
- Memory storage of observations
- Metrics collection (execution time, success/failure rates)
- Resumable: long-wait tools such as `core.spawn_agents` may `join(..., suspend=True)` so the tool slot is released while child agents run
- One outcome per call: right after the tool runs it decides `success`, `auth_required`, or `error` (the tool raised, or returned an MCP `isError` / `status: "error"` result) with `tool_failure`'s code. The invocation record, the client stream frame and the agent loop all use it: the result carries it as `tool_outcome`, and a raised exception carries it into the error envelope's `details.tool_outcome`

#### `tool_list` (decorator-based)
Lists all available tools from worker registries.

#### `tool_discovery` (decorator-based)
Discovers relevant tools based on content and context.

**Worker Requirements:** `TOOL_EXECUTION`, `MCP_INTEGRATION`, `BROWSER_OPERATIONS`, `FILE_OPERATIONS`

### 8. Conversation Commands (`conversation.py`)

Distributed commands for the Conversations API: list, get, clear, register, rename.

- **`conversations_list`** — List conversations for the principal in the tenant (from motet context); returns id, title, created_at, updated_at.
- **`conversation_get`** — Get one conversation: a page of its history (from canonical `conversation_transcript` replay; the newest `page_size` turns, 50 unless set, or with `cursor` the turns before the page that returned it, and `next_cursor` for the page before), memory/vector counts, and `summary` (the conversation's summary row for its owner: `text`, `sentences` with `fact_ids`, `summarized_at`; None until it has gone quiet). Memory count is the conversation index size (no decrypt). When the index has rows but replay is empty, `warning` explains that stored messages cannot be decrypted. Uses shared helper in `motet.core.conversations.transcript_replay`.
- **`conversation_clear`** — Remove from registry and clear memory/vector by session tag, including isolated descendants.
- **`conversation_register`** — Register or touch a conversation in the registry (ensure it exists, update updated_at).
- **`conversation_rename`** — Update a conversation's display title in the registry.

**Worker Requirements:** `MEMORY_OPERATIONS`

### 9. Workflow Commands (`workflow.py`)

#### `workflow_execution` (decorator-based)
Executes multi-step tool workflows with dependency management.
Resumable: step waits suspend when `MOTET_WORKFLOW_SUSPEND_WAITS` is on.

**Features:**
- Sequential step execution
- Dependency resolution
- Error recovery and rollback
- Progress tracking
- Suspended step waits (journaled re-entry) when the wait flag is on

**Example Workflows:**
- Navigate → Screenshot sequences
- Data extraction → Processing → Storage
- Multi-step research workflows

## Command Relationships

### Execution Flow
```
1. Intent Classification → Determines routing strategy
2. Context Preparation → Gathers relevant context
3. Reasoning/Planning → Determines execution approach
4. Tool/Workflow Execution → Performs actual work
5. Memory Storage → Stores results and observations
7. Turn Finalization → Cleanup and response formatting
```

### Dependency Graph
```
conversation_analysis (intent / context)
 ↓
prepare_context
 ↓
reasoning (agentic_loop)
 ↓
tool_execution ←→ workflow_execution
 ↓
memory_store → finalize_turn
```

### Component Mapping
The name tables in `motet/core/workers/components.py` place every command:

| Component | Commands | Served by |
|---|---|---|
| `core` | Every core command not listed below: `agent_turn`, `model_inference`, `model_stream`, `tool_execution` of core tools, memory, conversation, workflow | The tenant's Core seat |
| `core.media` | `core.derive_video_visuals`, `core.derive_video_transcript` | The tenant's media seat |
| `core.device` | `core.tool_execution` of a device tool (`core.device_file_*`, clipboard, `core.device_shell`, `core.device_process_control`) | The tenant's device broker seat, which runs each call's leaf on the person's device |
| `mcp` | `core.tool_execution` of an `mcp.<server>.<tool>` | The tenant's Core seat |
| `platform` | Seat lifecycle, `core.deploy_bundle` / `core.publish_bundle` and the rest of the deploy pipeline, schedules, `core.admin_read` (a platform admin's reads) | Platform workers |
| `bundle:<id>` | A hosted bundle's commands, tools and `core.event_handler_invoke` of its handlers | That bundle's seat |
| `runtime` | `core.gather`, `core.map` | Pinned to the calling worker |

## Usage Patterns

### Basic Command Execution
```python
from motet.core.commands.builtin.tool import tool_execution, ToolExecutionData
from motet.core.workers import global_invoker

# Create command (decorator-based API)
command = tool_execution(data=ToolExecutionData(tool_name="math_eval", parameters={"expression": "2 + 2"}),
 command_id="cmd_123",
 task_id="task_456",
 conversation_id="conv_789",)

# Execute through distributed invoker
global_invoker.initialize
result = global_invoker.execute_command(command)
```

### Distributed Execution
```python
from motet.core.commands.builtin.model import model_inference
from motet.core.commands.command_data_classes import ModelInferenceData

# Create distributed command (decorator-based API)
command = model_inference(data=ModelInferenceData(messages=[{"role": "user", "content": "Hello"}],
 model_settings={"provider": "openai", "model_name": "gpt-6-luna", "temperature": 0.7},),
 command_id="model_123",
 task_id="task_456",
 conversation_id="conv_789",)

# Command routes to a worker that serves its component (core)
global_invoker.initialize
result = global_invoker.execute_command(command)
```

### Workflow Execution
```python
from motet.core.commands.builtin.workflow import workflow_execution, WorkflowExecutionData

# Create workflow command (decorator-based API)
workflow_data = WorkflowExecutionData(workflow_id="nav_screenshot",
 workflow_name="Navigate and Screenshot",
 workflow_steps=[
 {"tool": "mcp.playwright.browser_navigate", "params": {"url": "https://example.com"}},
 {"tool": "mcp.playwright.browser_take_screenshot", "params": {}},
 ],)
command = workflow_execution(data=workflow_data,
 command_id="workflow_123",
 task_id="task_456",
 conversation_id="conv_789",)
```

### Automatic Parent Command Tracking

Commands automatically track parent-child relationships for task flow visualization and debugging. When a command creates sub-commands during execution, the parent relationship is automatically detected.

**How It Works:**
```python
# agent_turn (decorator-based) creates sub-commands during execution.
# When a command creates sub-commands (e.g. via motet.do), the parent
# relationship is automatically detected from execution context.
# Example: agent_turn runs conversation_analysis, prepare_context,
# reasoning, finalize_turn — each child gets parent_command_id from context.
```

**Key Features:**
- **Automatic Detection**: Sub-commands automatically detect their parent from execution context
- **Context Preservation**: Parent context is saved/restored across nested command execution
- **Explicit Override**: Can explicitly set `parent_command_id=None` to break the chain
- **Task Flow Visualization**: Parent relationships power the task flow diagram

**Parent Detection Logic:**
1. If `parent_command_id` is explicitly provided (and not None), use it
2. Otherwise, auto-detect from the current execution context via `get_current_command_id`
3. If no context available, `parent_command_id` remains None

**Result:**
```
agent_turn (parent)
 ├── conversation_analysis (child)
 │ └── model_inference (grandchild)
 ├── prepare_context (child)
 ├── reasoning (child)
 │ └── model_stream (grandchild)
 └── finalize_turn (child)
```

This enables powerful debugging, tracing, and visualization of complex command execution flows.

## Error Handling & Resilience

### Built-in Resilience Features
- **Circuit Breaker Integration**: Commands can specify breaker profiles
- **Retry Logic**: Configurable retry attempts with exponential backoff
- **Timeout Management**: Per-command timeout configuration
- **Graceful Degradation**: Fallback strategies for failed commands

### Errors callers see
`public_errors.py` holds the contract: `DispatchErrorCode` (why a dispatch returned no result, on executor results as `error_code`), `CommandDispatchError` (what the invoker raises, a `RuntimeError` whose text is `Command execution failed: <reason>`), and `public_error_for`, which maps any exception or message to a `PublicError` (`code`, user-safe `message`, `retryable`, `retry_after_seconds`, HTTP status). `envelope_error(result)` reads a command's error envelope, also inside the invoker's wait-outcome wrapper. `tool_failure(tool_name, error)` is the failure one tool call shows a client: `tool_failed` or a recognised cause such as `timeout`, with the fixed text "The tool '<name>' failed."

### Error Recovery
- **Compensation Actions**: Failed workflows can trigger compensation
- **State Rollback**: Memory and context can be restored on failures

## Observability

### Tracing Integration
- All commands automatically generate OpenTelemetry spans
- Command execution is traced end-to-end
- Distributed tracing across worker boundaries

### Metrics Collection
- Command execution times and success rates
- Worker utilization and the component each command ran in (`CommandMetadata.component`)
- Tool execution metrics (via ToolExecutionCommand)
- Memory operation performance

### Logging
- Structured logging with command context
- Error logging with full stack traces
- Performance logging for optimization

## Bundle Deployment

Bundle build, deploy, propagate, rollback, and hot-reload live in
**`motet/core/bundles/`** — see [that package's README](../bundles/README.md).
They are distributed commands, but nothing about them is orchestration, so they
are documented with the rest of the bundle lifecycle rather than here.

Import them from `motet.core.bundles.deploy` /
`motet.core.bundles.bundle_reload`.

## Extension Points

### Adding New Commands (Traditional)
1. Inherit from `DistributedCommand`
2. Implement serialization/deserialization
3. Add to `__init__.py` exports
4. Create corresponding service class if needed
5. If it is not `core` work (it runs `ffmpeg`, needs platform authority, or acts on a person's device), add its name to the matching table in `motet/core/workers/components.py`

### Adding New Commands via Bundles ✅ **RECOMMENDED**
1. Use the `@motet.command` decorator in a bundle’s `commands/*.py`
2. Define Pydantic data class for input; use `motet` for tools, memory, etc.
3. Deploy the bundle via **POST /api/v1/deploy** or **`motet deploy git-deploy`** / **`motet deploy dir-deploy`**
4. Commands are namespaced as `bundle_id.command_type` and available on targeted workers after reload
5. No worker image rebuild for code-only changes; validate with **POST /api/v1/deploy/validate** or **`motet bundle lint`**

### New Components
1. Add the component and its commands to the name tables in `motet/core/workers/components.py`
2. Add it to the image targets that implement it (`IMAGE_TARGETS`) and to the worker kinds that serve it (`serves`)
3. Add its build-time requirements (`REQUIRED_MODULES` / `REQUIRED_PROGRAMS`) so `python -m motet.core.workers.components check` fails an image that lacks them
4. If a seat should wake for it, add it to `WAKES`

### Integration with External Systems
- Commands can integrate with external APIs
- Support for custom transport mechanisms
- Pluggable serialization formats
- Custom result aggregation strategies

## Best Practices

### Command Design
- Keep commands focused and single-purpose
- Include comprehensive error handling
- Support serialization for distributed execution

### Performance Optimization
- Use appropriate timeout values
- Configure retry policies based on operation type
- Monitor and optimize command execution patterns

### Security Considerations
- Validate all command parameters
- Implement proper tenant isolation
- Use secure serialization methods
- Audit command execution for compliance

This command system provides the foundation for the AI stack's distributed architecture, enabling scalable, resilient, and observable execution of all system operations.
