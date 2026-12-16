# background-thinker

Autonomous background thinking bundle demonstrating scheduled commands, recurring reflection, insights kept in the bundle's own state (`motet.state`), and schedule lifecycle management.

## How to use

### 1. Deploy

With the local stack running (`motet local up`) and auth configured:

```bash
motet bundle lint motet-sdk/examples/bundles/background-thinker
motet deploy dir-deploy motet-sdk/examples/bundles/background-thinker-tools   # its commands and tools
motet deploy dir-deploy motet-sdk/examples/bundles/background-thinker         # its agents and workflows
```

Confirm the bundle is loaded:

```bash
motet deploy list
motet workflows list   # should include background-thinker.background_reflection
motet tools list       # should include background-thinker.recall_insights
```

### 2. Chat demo (recommended)

Open **http://localhost:5173/chat/** (or `/chat/` via the API), authenticate, then try these prompts.

**A. Reflect once and summarize (fastest smoke test)**

> Please run the background-thinker background_reflection workflow on topic "edge computing tradeoffs". Present the summary when done.

The agent typically discovers the workflow via `core.tools_search`, then executes it through `core.tool_call`. Watch the Steps panel for:

`reflect` → `check_insights`

**B. Recall stored insights**

After a successful reflection (workflow or scheduled):

> Use the background-thinker.recall_insights tool with topic "edge computing tradeoffs" and limit 5. Quote result_count and recall_path, then summarize the top insight.

**C. Start ongoing background thinking**

> Start background thinking on topic "distributed consensus" every 60 minutes using background-thinker.start_thinking_tool. Report the schedule_id and status.

**D. Stop background thinking**

> Cancel background thinking for topic "distributed consensus" using background-thinker.stop_thinking_tool. Quote the status.

Chat agents can only invoke tools, so use `stop_thinking_tool` here; the `stop_thinking` command is for API/CLI callers.

Shorter natural-language prompts also work once the bundle is deployed, for example:

> Think about durable workflow design and tell me what you've got  
> What have you been thinking about edge computing?

### 3. CLI — run the reflection workflow

```bash
motet command run core.workflow_execution --timeout 300 --data '{
  "workflow_id": "background-thinker.background_reflection",
  "workflow_name": "Background Reflection",
  "context": {
    "topic": "edge computing tradeoffs",
    "provider": "openai",
    "model_name": "gpt-4o-mini"
  }
}'
```

### 4. CLI — reflect once / recall / schedule

```bash
# One reflection cycle
motet command run background-thinker.reflect --timeout 120 --data '{
  "topic": "edge computing tradeoffs",
  "provider": "openai",
  "model_name": "gpt-4o-mini"
}'

# Recall insights via tool
motet command run core.tool_execution --timeout 60 --data '{
  "tool_name": "background-thinker.recall_insights",
  "parameters": {"topic": "edge computing tradeoffs", "limit": 5}
}'

# Start a recurring schedule
motet command run background-thinker.start_thinking --timeout 60 --data '{
  "topic": "distributed consensus",
  "mode": "recurring",
  "interval_seconds": 3600,
  "max_reflections": 3
}'

# Cancel it when you are done testing
motet command run background-thinker.stop_thinking --timeout 60 --data '{
  "topic": "distributed consensus",
  "action": "cancel"
}'
```

### 5. Wire / tool name (for agents)

| Kind | Internal id | Typical agent tool name |
|---|---|---|
| Workflow | `background-thinker.background_reflection` | `workflow_background-thinker__background_reflection` |
| Tool | `background-thinker.recall_insights` | `background-thinker.recall_insights` (via `core.tool_call`) |
| Tool | `background-thinker.start_thinking_tool` | `background-thinker.start_thinking_tool` (via `core.tool_call`) |
| Tool | `background-thinker.stop_thinking_tool` | `background-thinker.stop_thinking_tool` (via `core.tool_call`) |

## What it showcases

| Capability | Where demonstrated |
|---|---|
| **Scheduled commands** (`motet.schedules.create`) | `start_thinking` — creates recurring or delayed schedules |
| **Recurring schedules** (interval + cron) | `start_thinking` — both `interval_seconds` and `cron_expression` modes |
| **Delayed one-shot schedules** | `start_thinking` — `mode="delayed"` with `delay_seconds` |
| **Schedule lifecycle** (`motet.schedules.cancel` / `suspend` / `resume`) | `stop_thinking`, `stop_thinking_tool` — find the schedule by topic and change it |
| **Bundle state as a knowledge loop** (`motet.state`) | `reflect` — reads prior insights, appends a new one each cycle |
| **LLM-powered reasoning** (`motet.models.infer`) | `reflect`, `check_insights` — autonomous thinking and synthesis |
| **Schedule creation from tools** (`ctx.schedules.create`) | `start_thinking_tool` — creates schedules from `get_motet_context()` |
| **State reads from tools** (`ctx.state`, `user` scope) | `recall_insights` — retrieves insights across conversations |
| **Workflow orchestration** | `background_reflection.yaml` — reflect-then-summarize pipeline |
| **State-based schedule discovery** | `stop_thinking` — looks up the schedule ID kept for a topic |

## How it works

The bundle implements a "background subconscious" — an agent that keeps thinking about a topic between conversations, building progressively deeper understanding over time.

```mermaid
graph TD
    ST["start_thinking"] --> SC["schedule created<br/>schedule:topic-slug kept"]
    SC -->|"every N minutes / cron tick"| R["reflect"]
    R -->|"motet.state.get insights:topic-slug"| P["prior insights"]
    P --> I["motet.models.infer<br/>new insight"]
    I -->|"motet.state.set (append, user scope)"| S[("insights:topic-slug")]
    S -->|"on demand"| C["check_insights<br/>motet.models.infer synthesis"]
    S -->|"on demand"| RI["recall_insights<br/>raw insights for the LLM"]
```

Each reflection cycle reads what the thinker previously concluded, then uses the LLM to go deeper — identifying contradictions, forming hypotheses, or exploring new angles. Insights are stored in the **`user`** state scope (one person in one project) so they can be recalled in later chat sessions.

### State layout

Everything lives in the `user` scope of `motet.state`, so each person sees only their own thinking:

| Key | Value |
|---|---|
| `insights:<topic-slug>` | `{topic, insights: [{iteration, content, created_at}], updated_at}` — the newest 20 insights, each cut to 8,000 characters |
| `schedule:<topic-slug>` | `{topic, schedule_id, mode, created_at}` — written by `start_thinking` / `start_thinking_tool` |

`<topic-slug>` is the topic lowercased, with each run of other characters turned into `-` (`"Edge computing tradeoffs"` → `edge-computing-tradeoffs`). The helpers live in `commands/_insights.py`.

## Commands

### start_thinking

Creates a recurring or delayed schedule targeting the `reflect` command.

**Scheduling patterns demonstrated:**

```python
# Recurring with interval (reflect every 30 minutes)
background-thinker.start_thinking(
    topic="quantum computing",
    interval_seconds=1800
)

# Recurring with cron (reflect at 9 AM on weekdays)
background-thinker.start_thinking(
    topic="market trends",
    cron_expression="0 9 * * MON-FRI"
)

# Delayed one-shot (reflect once in 2 hours)
background-thinker.start_thinking(
    topic="project retrospective",
    mode="delayed",
    delay_seconds=7200
)
```

Keeps the schedule ID under `schedule:<topic-slug>` (user scope) so `stop_thinking` can find the schedule by topic. The result's `state_key` names that key.

### reflect

The core scheduled command. Each time the schedule fires:

1. **Reads** the topic's insights from `insights:<topic-slug>` and gives the newest 5 to the prompt
2. **Generates** a new, deeper insight via `motet.models.infer()` with a reflection prompt
3. **Appends** the new insight, with its iteration number, to the same key via `motet.state.set(..., scope="user")`

The result carries `state_key` (the key the insight went to) and `store_status` (`stored`, or `error: ...`).

The reflection prompt specifically instructs the LLM to build on prior thinking rather than repeat it — identifying patterns, contradictions, gaps, and non-obvious connections.

### check_insights

Retrieves all accumulated insights for a topic and synthesizes them with an LLM into a structured summary covering key conclusions, evolving themes, open questions, and connections.

Set `summarize=False` to get raw insights without LLM synthesis.

### stop_thinking

Manages schedule lifecycle by topic or schedule ID:

- **Cancel** — stop the schedule for good (it never fires again)
- **Suspend** — pause (can be resumed later)
- **Resume** — reactivate a suspended schedule

When given a topic instead of a schedule ID, reads the schedule ID kept by `start_thinking` and changes the schedule through `motet.schedules`, which acts only on the schedules this bundle created. A change the runtime refuses fails the command and keeps the topic's record; a successful cancel drops it.

## Tools

### recall_insights

LLM-callable tool for retrieving background insights during conversation. Reads the topic's own key first (`recall_path: "exact"`), then every topic whose words cover the query (`recall_path: "topic_match"`). Returns the stored insights (content, iteration, topic, timestamp, `state_key`), newest first, without LLM synthesis. Use when the user asks "what have you been thinking about X?"

### start_thinking_tool

LLM-callable tool for creating a recurring thinking schedule directly from conversation. Demonstrates `get_motet_context().schedules.create()` for scheduling from a tool context. Use when the agent decides a topic deserves ongoing autonomous reflection.

### stop_thinking_tool

LLM-callable counterpart for cancelling, suspending, or resuming a schedule from conversation. Resolves the `schedule_id` kept for the topic, then changes it through `get_motet_context().schedules`. Needed because chat agents can only call tools, not commands.

## Workflow

### background_reflection

Two-step pipeline for on-demand "reflect and report":

```yaml
reflect → check_insights
```

1. Generate a new insight (building on prior thinking)
2. Synthesize all accumulated insights into a structured summary

See [How to use](#how-to-use) for chat and CLI examples. Wire name for agents:

```
workflow_background-thinker__background_reflection(topic="distributed systems")
```

## Configuration

| Parameter | Default | Description |
|---|---|---|
| `topic` | *(required)* | Topic to think about |
| `mode` | `recurring` | Schedule mode: `recurring` or `delayed` |
| `interval_seconds` | 1800 | Seconds between reflections (recurring) |
| `cron_expression` | None | Cron schedule (overrides interval if set) |
| `delay_seconds` | 3600 | Seconds before one-shot reflection (delayed) |
| `max_reflections` | None | Max reflection cycles (None = unlimited) |
| `provider` | openai | LLM provider |
| `model_name` | gpt-4o-mini | LLM model |

## What this teaches that other bundles don't

This is the only example bundle that demonstrates:

- **`motet.schedules.create()`** — creating schedules from commands and tools
- **Recurring and delayed schedule types** — cron, interval, and one-shot patterns
- **Schedule lifecycle management** — `motet.schedules.cancel()`, `suspend()`, `resume()`
- **State-based schedule discovery** — keeping and reading a schedule ID by topic
- **Persistent knowledge loops** — write → schedule tick → read → think → write
- **Autonomous agent behavior** — proactive work without user prompting
