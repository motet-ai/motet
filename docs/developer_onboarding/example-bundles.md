# Example bundles

For the developer about to write a bundle: fourteen complete, runnable bundles to read, publish and change, in order from one command to a multi-agent discussion. Each entry says what the example shows and where its code is.

## The bundles

The example bundles live in `motet-sdk/examples/bundles/`. Each is a deployable bundle with a manifest, commands, and (where applicable) workflows and tools. A tenant's admin can publish any of them for their own tenant (`acme-admin` on the local stack), and the platform can publish them for any tenant or for all of them (`motet-admin`). An example with command or tool code is a `tools` package and is hosted: its code runs in a bundle process on its own bundle seat. `celebs`, `cursor`, `openai-gateway`, `skills-demo` and the app half of each split example have no code (agents, skills, workflows and config only) and load on the tenant's standard workers. An example with both is two folders: `<name>-tools/` holds the commands and tools, `<name>/` holds the agents and workflows and depends on it, so publish `<name>-tools` first. `skills-demo/` holds the skills and `skills-demo-app/` the agent that uses them. A stack whose standard workers serve several tenants' bundles takes those from the platform only.

| Bundle | Focus | Key patterns |
|---|---|---|
| [hello-world](#hello-world--minimal-command--tool) | Smoke test | `@motet.command`, `@motet.tool`, `BaseCommandData` |
| [celebs](#celebs--config-only-persona-agents) | Config-only | Agent personas via YAML, turn hooks, tool filters |
| [get-news](#get-news--multi-step-news-aggregation) | Workflows | `motet.apply`, YAML workflows, browser tools |
| [deep-research](#deep-research--full-featured-research-pipeline) | Full pipeline | `motet.models.infer`, reports kept in `motet.state`, nested parallelism |
| [content-review](#content-review--multi-perspective-review-command-composition) | Composition | `motet.join`, `motet.maybe`, `motet.do` |
| [expert-panel](#expert-panel--declared-multi-agent-discussion) | Multi-agent (declared) | Parallel `core.agent_turn` steps in a workflow, a command step that keeps each panel in `motet.state`, recall of past panels |
| [roundtable](#roundtable--a-facilitator-that-picks-who-speaks) | Multi-agent (dynamic) | `motet.agents.turn` from a tool, rounds through the agentic loop, a shared transcript in `motet.state` |
| [plan-mode](#plan-mode--plan-approve-then-build) | Approval gate | Plan as structured state, tool-enforced approval, markdown artifacts, a planner other agents can call |
| [background-thinker](#background-thinker--scheduled-commands-for-autonomous-reflection) | Scheduling | `motet.schedules`, recurring/delayed, schedule lifecycle, a knowledge loop in `motet.state` |
| [agent-watch](#agent-watch--event-handlers-that-raise-incidents) | Event handlers | `@motet.on`, declared events, webhooks, `run_as`, `LocalRuntime.emit` |
| [openai-gateway](#openai-gateway--passthrough-openai-compatible-gateway) | OpenAI-compat facade | Passthrough multi-provider drop-in; no Motet agent |
| [cursor](#cursor--openai-compatible-ide-backend) | OpenAI-compat facade | IDE harness primary, Motet tools additive, client tool handback |
| [langfuse-cms](#langfuse-cms--external-prompt-cms-via-langfuse-cloud) | External prompt CMS | `context_inject` / `after_finalize` hooks, bundle secrets, Cloud fallback |
| [skills-demo](#skills-demo--agent-skills) | Agent Skills | Skill catalog, `core.activate_skill`, a script skill run with `core.skill_shell`, optional local fetch |

### Run one

From the repository root, publish the `-tools` half first, then the app half. Each bundle's own `README.md` has its inputs and a prompt to try:

```bash
motet deploy dir-deploy motet-sdk/examples/bundles/get-news-tools
motet deploy dir-deploy motet-sdk/examples/bundles/get-news
motet workflows list                                       # get-news.news_aggregation is listed
```

Run a bundle's workflow as the workflow command, with the workflow's inputs in `context`:

```bash
motet command run core.workflow_execution --json \
  --data '{"workflow_id": "get-news.news_aggregation", "context": {"topic": "AI regulation", "max_sources": 2}}'
```

Talk to a bundle's agent with `motet chat --agent <bundle>.<agent> --message "..."` (`motet agents list` names them), or pick it in Chat Explorer. Remove the pair together when you are done:

```bash
motet deploy undeploy get-news --with-dependents --yes     # removes get-news-tools too
```

### hello-world — Minimal command + tool

The simplest possible bundle. Verifies that bundle fetch, lint, publish, and worker reload all work end-to-end.

**What it demonstrates**: `@motet.command`, `@motet.tool`, `BaseCommandData`, SDK imports, manifest structure.

```python
from motet_sdk import BaseCommandData, MotetContext, motet

class HelloWorldData(BaseCommandData):
    name: str = Field(default="World", description="Name to greet")
    shout: bool = Field(default=False, description="Uppercase the greeting if true")

@motet.command(timeout_seconds=30)
def hello_world(data: HelloWorldData, motet: MotetContext) -> Dict[str, Any]:
    """Greet someone by name."""
    message = f"Hello, {data.name}!"
    if data.shout:
        message = message.upper()
    return {"message": message, "bundle": "hello-world", "task_id": motet.task_id}
```

> **Source**: [`motet-sdk/examples/bundles/hello-world/`](../../motet-sdk/examples/bundles/hello-world/)

### celebs — Config-only persona agents

A bundle with no commands or tools — just agent configuration via YAML. Defines celebrity-style persona agents for demos.

**What it demonstrates**: Config-only bundles, agent persona configuration via `agents/agents.yaml`, aliases, system prompts, tool filters, turn hooks.

**Agent definition** (`agents/agents.yaml`):

```yaml
agents:
  - agent_id: "arnold"
    aliases: ["arnold", "governator", "austrian_oak"]
    display_name: "Arnold Persona Agent"
    description: "A playful demo agent that responds in an Arnold Schwarzenegger-inspired action-movie style."
    allowed_roles: ["*"]
    system_prompt: >
      You are a playful parody persona inspired by Arnold Schwarzenegger's
      action-movie style. Keep responses short, confident, and dramatic.
      Use occasional one-liners and motivational tone, but avoid claiming
      to be the real person.
    tool_filter:
      mode: "discovery"
    turn_hooks:
      conversation_analysis: "core.conversation_analysis"
      context_prepare: "core.prepare_context"
      finalize: "core.finalize_turn"
```

**Key fields**:

| Field | Purpose |
|---|---|
| `agent_id` | Unique identifier used to select the agent |
| `aliases` | Alternative names that also route to this agent |
| `system_prompt` | Personality and behavior instructions for the LLM |
| `allowed_roles` | Which user roles can access this agent (`["*"]` = all) |
| `tool_filter.mode` | How tools are surfaced (`"discovery"` = agent discovers available tools) |
| `turn_hooks` | Core lifecycle hooks for conversation analysis, memory, and strategy |

The bundle defines five persona agents (Arnold, Elvis, Mr. T, Dolly, Trump) — no Python code needed, just YAML configuration.

> **Source**: [`motet-sdk/examples/bundles/celebs/`](../../motet-sdk/examples/bundles/celebs/)

### get-news — Multi-step news aggregation

Browser-assisted news aggregation with parallel fan-out fetch stages and structured output.

**What it demonstrates**: Multi-step YAML workflows, parallel command composition (`motet.apply`), browser-capable tool execution, graceful fallback on fetch failures.

**Pipeline**:

```mermaid
graph LR
    A[discover_sources] --> B[fetch_articles]
    B --> C[cluster_articles]
    C --> D[build_digest]
```

**Workflow definition** (`workflows/news_aggregation.yaml`):

```yaml
workflow_id: news_aggregation
name: News Aggregation
output_field: digest_markdown
steps:
  discover_sources:
    command_type: get-news.discover_sources
    parameters:
      topic: "{{topic}}"
      max_sources: "{{max_sources}}"
    dependencies: []

  fetch_articles:
    command_type: get-news.fetch_articles
    parameters:
      topic: "{{topic}}"
      sources: "{{discover_sources.sources}}"
    dependencies: [discover_sources]

  cluster_articles:
    command_type: get-news.cluster_articles
    parameters:
      articles: "{{fetch_articles.articles}}"
    dependencies: [fetch_articles]

  build_digest:
    command_type: get-news.build_digest
    parameters:
      clusters: "{{cluster_articles.clusters}}"
    dependencies: [cluster_articles]
```

> **Source**: [`motet-sdk/examples/bundles/get-news/`](../../motet-sdk/examples/bundles/get-news/) and [`get-news-tools/`](../../motet-sdk/examples/bundles/get-news-tools/)

### deep-research — Full-featured research pipeline

The most comprehensive example. Multi-step research with LLM planning, parallel web search, parallel page extraction, LLM synthesis, a report kept in the bundle's own state, and a custom recall tool.

**What it demonstrates**:

| Capability | Where |
|---|---|
| LLM planning (`motet.models.infer`) | `plan_queries` |
| Parallel fan-out (`motet.apply`) | `gather_sources` |
| Tool + LLM composition | `extract_findings` |
| Nested parallelism | `analyze_sources` |
| Bundle state (`motet.state`, `user` scope) | `synthesize` — keeps the report under `report:<topic-slug>` |
| Custom tool (`@motet.tool`) | `recall_research` — reads reports back by topic |
| Workflow orchestration | `research.yaml` |
| Reading tool output | `search_source` — normalizes context-processed keys/scalars |
| Testing bundles (`MockMotetContext`) | `tests/unit/bundles/test_deep_research_bundle.py` |

**Pipeline**:

```mermaid
graph LR
    A["plan_queries<br/>(LLM)"] --> B["gather_sources<br/>(parallel search)"]
    B --> C["analyze_sources<br/>(parallel fetch + LLM)"]
    C --> D["synthesize<br/>(LLM + motet.state)"]
```

**Example command** — LLM-powered query planning:

```python
from motet_sdk import BaseCommandData, MotetContext, motet

class PlanQueriesData(BaseCommandData):
    topic: str = Field(..., description="Research topic to investigate")
    num_queries: int = Field(default=5, ge=2, le=10)
    provider: str = Field(default="openai")
    model_name: str = Field(default="gpt-4o-mini")

@motet.command(
    timeout_seconds=60,
)
def plan_queries(data: PlanQueriesData, motet: MotetContext) -> Dict[str, Any]:
    """Plan search queries for a topic."""
    prompt = f"Generate {data.num_queries} diverse search queries for: {data.topic}"
    result = motet.models.infer(
        provider=data.provider,
        model_name=data.model_name,
        messages=[{"role": "user", "content": prompt}],
        temperature=0.4,
        max_tokens=800,
    )
    queries = parse_queries(result.get("content", ""), data.topic, data.num_queries)
    return {"topic": data.topic, "queries": queries, "query_count": len(queries)}
```

**Example command** — keeping the report in bundle state:

```python
@motet.command(
    timeout_seconds=120,
)
def synthesize(data: SynthesizeData, motet: MotetContext) -> Dict[str, Any]:
    """Write a report from the research findings."""
    result = motet.models.infer(
        provider=data.provider,
        model_name=data.model_name,
        messages=[{"role": "user", "content": synthesis_prompt}],
    )
    report = result.get("content", "")

    state_key = None
    if data.store_report and report:
        # One person's reports, across conversations: the "user" scope.
        state_key = f"report:{topic_slug(data.topic)}"
        motet.state.set(
            state_key,
            {"topic": data.topic, "report": report, "source_urls": source_urls},
            scope="user",
        )

    return {"topic": data.topic, "report": report, "state_key": state_key}
```

`recall_research` lists `motet.state.keys(prefix="report:", scope="user")` and scores each slug against the query's words, so topic matching stays inside the bundle. A state value holds at most 256 KB, so the bundle cuts an oversized report to fit.

> **Source**: [`motet-sdk/examples/bundles/deep-research/`](../../motet-sdk/examples/bundles/deep-research/) and [`deep-research-tools/`](../../motet-sdk/examples/bundles/deep-research-tools/)

### content-review — Multi-perspective review (command composition)

Multi-agent coordination pattern: four review perspectives analyze the same content in parallel, then feedback is synthesized and the content is revised.

**What it demonstrates**:

| Capability | Where |
|---|---|
| `motet.join()` with different commands | `coordinate_reviews` — grammar, tone, accuracy in parallel |
| `motet.maybe()` for optional steps | `coordinate_reviews` — SEO review gracefully skipped on failure |
| Sequential `motet.do()` chains | `coordinate_reviews` — synthesis then revision |
| Multiple LLM perspectives | Four review commands with distinct prompts |
| Declarative vs programmatic | `content_review.yaml` workflow achieves the same pipeline |

**Pipeline**:

```mermaid
graph LR
    A["review_grammar"] --> E["synthesize_feedback"]
    B["review_tone"] --> E
    C["review_accuracy"] --> E
    D["review_seo<br/>(optional)"] -.-> E
    E --> F["revise_content"]
```

**Showcase command** — `coordinate_reviews` (the key patterns):

```python
from motet_sdk import BaseCommandData, MotetContext, motet

@motet.command(timeout_seconds=300)
def coordinate_reviews(data: CoordinateReviewsData, motet: MotetContext) -> Dict[str, Any]:
    """Review content for grammar, tone and accuracy in parallel, then combine the reviews."""
    # Step 1: Three DIFFERENT commands in parallel (motet.join)
    grammar, tone, accuracy = motet.join([
        (review_grammar, ReviewGrammarData(content=data.content)),
        (review_tone, ReviewToneData(content=data.content, audience=data.audience)),
        (review_accuracy, ReviewAccuracyData(content=data.content)),
    ])

    # Step 2: Optional SEO review — pipeline continues on failure (motet.maybe)
    seo, seo_error = motet.maybe(
        review_seo, data=ReviewSeoData(content=data.content, content_type=data.content_type),
    )

    # Step 3: Synthesize all feedback (sequential motet.do)
    feedback = motet.do(synthesize_feedback, data=SynthesizeFeedbackData(
        content=data.content, grammar=grammar, tone=tone, accuracy=accuracy, seo=seo,
    ))

    # Step 4: Revise the content (sequential motet.do)
    revised = motet.do(revise_content, data=ReviseContentData(
        original_content=data.content, feedback_report=feedback.get("report", ""),
    ))

    return {"feedback_report": feedback.get("report"), "revised_content": revised.get("revised_content")}
```

> **Source**: [`motet-sdk/examples/bundles/content-review/`](../../motet-sdk/examples/bundles/content-review/) and [`content-review-tools/`](../../motet-sdk/examples/bundles/content-review-tools/)

The two halves name each other in `depends_on`. Publish both; the first publish warns that the organization does not run the other half until the second is in. Remove them together:

```bash
motet deploy dir-deploy motet-sdk/examples/bundles/content-review-tools
motet deploy dir-deploy motet-sdk/examples/bundles/content-review
motet deploy undeploy content-review --with-dependents --yes   # removes content-review-tools too
```

### expert-panel — Declared multi-agent discussion

Three agents analyze a topic: an optimist and a skeptic in parallel, then a synthesizer that weighs both and recalls earlier panels. The discussion's shape is declared in a workflow, so every run asks the same agents in the same order. Each panel step is `core.agent_turn` with an agent from the bundle's `agents.yaml`; a last step, the bundle's `record_discussion` command, keeps the three responses in `motet.state` and passes the synthesis through.

**What it demonstrates**:

| Capability | Where |
|---|---|
| Parallel agent turns as workflow steps (`core.agent_turn`) | `workflows/discuss.yaml`: `analyze_optimist`, `analyze_skeptic` |
| One step's output feeding another (`{{step.final_response}}`) | `workflows/discuss.yaml`: `synthesize` |
| Agent personas with turn hooks and tool filters | `agents/agents.yaml` |
| A command step that persists earlier steps' output (`motet.state`, `user` scope) | `commands/record_discussion.py` |
| Cross-conversation recall from a tool, by topic | `tools/recall_discussion.py` |
| A workflow result streamed to the user as is (`presentation.user_facing`) | `workflows/discuss.yaml` |
| Pinning the model for each turn (`overrides.model_provider`, `enable_thinking`) | `workflows/discuss.yaml` |

**Pipeline**:

```mermaid
graph LR
    T["topic"] --> O["core.agent_turn<br/>optimist"]
    T --> S["core.agent_turn<br/>skeptic"]
    O --> SY["core.agent_turn<br/>synthesizer"]
    S --> SY
    SY -.->|"tool call"| R["recall_discussion<br/>(prior panels)"]
    SY --> RD["record_discussion<br/>(motet.state)"]
    RD --> A["balanced assessment"]
```

**Showcase workflow** — two agents in parallel, then a synthesis (excerpt):

```yaml
workflow_id: discuss
output_field: final_response
presentation:
  user_facing: true
  requires_llm: false
  passthrough_field: final_response
steps:
  analyze_optimist:
    command_type: core.agent_turn
    command_data:
      agent_id: "expert-panel.optimist"
      messages:
        - role: user
          content: "Analyze the following topic from your perspective: {{topic}}"
    dependencies: []
  analyze_skeptic:
    command_type: core.agent_turn
    command_data:
      agent_id: "expert-panel.skeptic"
      messages:
        - role: user
          content: "Analyze the following topic from your perspective: {{topic}}"
    dependencies: []
  synthesize:
    command_type: core.agent_turn
    command_data:
      agent_id: "expert-panel.synthesizer"
      messages:
        - role: user
          content: >
            Synthesize the following analyses on the topic "{{topic}}".
            OPTIMIST: {{analyze_optimist.final_response}}
            SKEPTIC: {{analyze_skeptic.final_response}}
    dependencies: [analyze_optimist, analyze_skeptic]
  record:
    command_type: expert-panel.record_discussion
    parameters:
      topic: "{{topic}}"
      optimist: "{{analyze_optimist.final_response}}"
      skeptic: "{{analyze_skeptic.final_response}}"
      synthesizer: "{{synthesize.final_response}}"
    dependencies: [synthesize]
```

`record` is the last step, so its `final_response` (the synthesis, passed through) is what streams to the user.

Run it with `core.tool_call` and `tool_name: "workflow_expert-panel.discuss"`; its README has the commands, a chat prompt that reliably runs the panel, and the `recall_discussion` call that shows what each perspective said.

> **Source**: [`motet-sdk/examples/bundles/expert-panel/`](../../motet-sdk/examples/bundles/expert-panel/) and [`expert-panel-tools/`](../../motet-sdk/examples/bundles/expert-panel-tools/)

### roundtable — A facilitator that picks who speaks

The dynamic counterpart to `expert-panel`. You chat with a facilitator agent, and its model decides which panelists to ask and how many rounds to run, then writes a synthesis from what was actually said. Speaker selection is one tool call, `invite`, which runs the chosen agent's turn with `motet.agents.turn`. A second `invite` for an agent that already spoke is round two, because the agentic loop may call a tool more than once in a turn. Use a workflow when the discussion's shape is known in advance; use a facilitator when the question should decide who is worth asking.

**What it demonstrates**:

| Capability | Where |
|---|---|
| Running another agent's turn from a tool (`motet.agents.turn`) | `tools/invite.py` |
| Listing the agents a caller can see (`motet.agents.list`) | `tools/roster.py` |
| Rounds through the agentic loop, with no workflow | the facilitator's repeated `invite` calls |
| A shared transcript in conversation-scoped state (`motet.state`, 24-hour TTL) | `tools/_transcript.py` |
| Panelists with no tools, so an invited agent answers and stops | `agents/agents.yaml` (`tool_filter.mode: explicit`) |
| Naming another tool in a result the model reads (`model_tool_name`) | `tools/invite.py` |

**Pipeline**:

```mermaid
sequenceDiagram
    participant U as User
    participant F as facilitator
    participant T as invite tool
    participant P as chosen panelist
    U->>F: question
    F->>T: roster()
    F->>T: invite(agent_id, question)
    T->>P: motet.agents.turn(agent_id, ...)
    P-->>T: response
    T-->>F: response (appended to the transcript)
    Note over F: invite again for another speaker or another round
    F->>T: transcript()
    F-->>U: synthesis
```

**Showcase tool** — the whole speaker-selection mechanism (excerpt):

```python
from typing import Any, Dict

from motet_sdk import get_motet_context, model_tool_name, motet

@motet.tool(description=INVITE_DESCRIPTION, name="invite", schema=InviteParams)
def invite(params: Dict[str, Any]) -> Dict[str, Any]:
    """Ask another agent to respond and return what it said."""
    ctx = get_motet_context()
    agent_id = params["agent_id"].strip()
    if ctx.agents.get(agent_id) is None:
        return {"status": "error",
                "error": f"Unknown agent {agent_id!r}. Call {model_tool_name('roundtable.roster')} for valid ids."}

    prior = render_transcript(load_transcript(ctx), limit=4)  # brief the speaker on what was said
    prompt = f"So far in this discussion:\n\n{prior}\n\n{params['question']}" if prior else params["question"]
    result = ctx.agents.turn(agent_id, messages=[{"role": "user", "content": prompt}])

    response = extract_response_text(result)
    transcript = append_turn(ctx, agent_id=agent_id, question=params["question"], response=response)
    return {"status": "ok", "agent_id": agent_id, "round": transcript.turns[-1].round, "response": response}
```

Chat with `roundtable.facilitator` (`motet chat --message "..." --agent roundtable.facilitator --stream`); streaming matters, since several agent turns run inside one facilitator turn. Each panelist's answer prints as one block, headed with its agent id, when that panelist finishes. The facilitator invites this bundle's panelists and the platform's own agents; to seat another bundle's agents, such as `expert-panel`'s, add that bundle to `roundtable-tools`' `depends_on` (the bundle's README has the steps).

> **Source**: [`motet-sdk/examples/bundles/roundtable/`](../../motet-sdk/examples/bundles/roundtable/) and [`roundtable-tools/`](../../motet-sdk/examples/bundles/roundtable-tools/)

### plan-mode — Plan, approve, then build

One agent, `plan-mode.plan-manager`, writes a structured plan, waits for you to approve it, and then implements it while updating each todo's status. The approval is enforced by the tools, not the prompt: `update_todo` refuses to run until `approve_plan` has recorded an approval, and any edit to the plan's content puts it back to draft. Another agent can ask for a plan with `plan-mode.start_plan`, which runs the planner for one plan-only turn.

**What it demonstrates**:

| Capability | Where |
|---|---|
| A structured plan in conversation-scoped state (`motet.state`, 7-day TTL) | `tools/_plan_store.py` |
| A lock so parallel tool calls change the plan one at a time (`motet.state.set(..., if_absent=True)`) | `tools/_plan_store.py` |
| An approval gate enforced in tool code | `tools/update_todo.py`, `tools/approve_plan.py` |
| Content edits returning the plan to draft | `tools/write_plan.py`, `tools/update_plan.py` |
| A markdown snapshot of each plan as an artifact (`core.create_artifact`) | `tools/_plan_store.py` |
| Running one agent as a tool for another (`motet.agents.turn`) | `tools/start_plan.py` |
| An agent's phases (plan, approve, build) in its system prompt | `agents/agents.yaml` |

**Pipeline**:

```mermaid
flowchart TD
    U["user or another agent"] -->|"chat, or start_plan"| A["plan-mode.plan-manager"]
    A -->|"write_plan"| D["plan: draft"]
    D -->|"snapshot"| M1["markdown artifact"]
    D --> R["you review the markdown"]
    R -->|"changes"| A
    R -->|"approve"| P["approve_plan"]
    P --> B["plan: approved"]
    B -->|"update_todo per step"| B
    P -->|"snapshot"| M2["markdown artifact"]
```

**Showcase tool** — the gate on build progress (excerpt):

```python
from typing import Any, Dict

from motet_sdk import get_motet_context, motet

@motet.tool(description=UPDATE_TODO_DESCRIPTION, name="update_todo", schema=UpdateTodoParams)
def update_todo(params: Dict[str, Any]) -> Dict[str, Any]:
    """Mark a step of this conversation's plan done or not."""
    ctx = get_motet_context()
    plan = load_plan(ctx)  # this conversation's plan, from motet.state
    if plan is None:
        return {"status": "error", "error": "No plan stored for this conversation"}
    gate_error = require_approved_for_build(plan)  # refuses a draft or rejected plan
    if gate_error:
        return {"status": "error", "error": gate_error, "approval_status": plan.approval_status}
    updated = apply_update_todo(plan, params["todo_id"], status=params.get("status"), notes=params.get("notes"))
    save_plan(ctx, updated)
    return plan_response(updated, status="updated", todo_id=params["todo_id"])
```

In Chat Explorer, select **Plan Mode** and describe the goal; say "approve" or "go ahead" when the plan is right.

> **Source**: [`motet-sdk/examples/bundles/plan-mode/`](../../motet-sdk/examples/bundles/plan-mode/) and [`plan-mode-tools/`](../../motet-sdk/examples/bundles/plan-mode-tools/)

### background-thinker — Scheduled commands for autonomous reflection

The only bundle that demonstrates the scheduling API. An agent that proactively thinks about a topic in the background, building progressively deeper understanding over time through a persistent knowledge loop.

**What it demonstrates**:

| Capability | Where |
|---|---|
| Scheduled commands (`motet.schedules.create`) | `start_thinking` — recurring and delayed schedules |
| Recurring schedules (interval + cron) | `start_thinking` — both `interval_seconds` and `cron_expression` |
| Delayed one-shot schedules | `start_thinking` — `mode="delayed"` with `delay_seconds` |
| Schedule lifecycle (`motet.schedules.cancel` / `suspend` / `resume`) | `stop_thinking`, `stop_thinking_tool` — find the schedule kept for a topic in `motet.state` and change it |
| Bundle state as a knowledge loop (`motet.state`, `user` scope) | `reflect` — reads prior insights, appends a new one each cycle |
| Schedule creation from tools (`ctx.schedules.create`) | `start_thinking_tool` — scheduling from `get_motet_context()` |

**Pipeline**:

```mermaid
graph LR
    A["start_thinking<br/>(create schedule)"] --> B["reflect<br/>(scheduled)"]
    B --> C["motet.state.get<br/>(prior insights)"]
    C --> D["motet.models.infer<br/>(generate insight)"]
    D --> E["motet.state.set<br/>(append insight)"]
    E -->|"schedule tick"| B
    F["check_insights"] --> G["synthesize summary"]
```

**Showcase command** — creating a recurring schedule:

```python
from motet_sdk import BaseCommandData, MotetContext, motet

@motet.command(timeout_seconds=30)
def start_thinking(data: StartThinkingData, motet: MotetContext) -> Dict[str, Any]:
    """Start reflecting on a topic on a schedule."""
    # Create a recurring schedule targeting the reflect command
    result = motet.schedules.create(
        target_command_type="background-thinker.reflect",
        target_command_data={"topic": data.topic, "provider": data.provider},
        schedule_type="recurring",
        interval_seconds=data.interval_seconds,
        name=f"Background Thinking: {data.topic}",
    )

    # Keep the schedule id so stop_thinking can find it by topic
    motet.state.set(
        f"schedule:{topic_slug(data.topic)}",
        {"topic": data.topic, "schedule_id": result.get("schedule_id")},
        scope="user",
    )

    return {"schedule_id": result.get("schedule_id"), "topic": data.topic, "status": "created"}
```

**Showcase command** — the scheduled reflection cycle:

```python
@motet.command(
    timeout_seconds=120,
)
def reflect(data: ReflectData, motet: MotetContext) -> Dict[str, Any]:
    """Add an insight on the topic to what was thought before."""
    # Read the topic's prior insights from the bundle's state
    key = f"insights:{topic_slug(data.topic)}"
    record = motet.state.get(key, scope="user") or {"topic": data.topic, "insights": []}
    prior = record["insights"][-5:]

    # Generate deeper insight via LLM, building on prior thinking
    result = motet.models.infer(
        provider=data.provider,
        model_name=data.model_name,
        messages=[
            {"role": "system", "content": REFLECTION_PROMPT},
            {"role": "user", "content": f"Topic: {data.topic}\nPrior thinking:\n{format(prior)}"},
        ],
    )

    # Append the new insight to the same key — completing the knowledge loop
    iteration = next_iteration(record["insights"])
    record["insights"] = (record["insights"] + [
        {"iteration": iteration, "content": result.get("content", "")}
    ])[-20:]  # a bounded list keeps the value under 256 KB
    motet.state.set(key, record, scope="user")

    return {"topic": data.topic, "insight": result.get("content"), "iteration": iteration, "state_key": key}
```

> **Source**: [`motet-sdk/examples/bundles/background-thinker/`](../../motet-sdk/examples/bundles/background-thinker/) and [`background-thinker-tools/`](../../motet-sdk/examples/bundles/background-thinker-tools/)

### agent-watch — Event handlers that raise incidents

The bundle that demonstrates event handlers. It watches what a tenant's agents do: it counts failed tool runs per tool, opens an incident when a tool keeps failing, asks a model for a short diagnosis, and takes alerts from outside monitoring through a webhook. Any agent can then answer "what is broken right now?" with its `incidents` tool. Nothing polls and no command has to be running: the platform matches each event to a handler before anything wakes. It is hosted, so it runs on the tenant's bundle seat.

**What it demonstrates**:

| Capability | Where |
|---|---|
| A handler on a platform event, batched (`@motet.on`, `batch`, `window_seconds`) | `tally_failures` on `core.tool_execution_failed` |
| Every user's tool runs, not only the bundle's own (`observe_scope: tenant`) | `manifest.yaml` |
| At-least-once delivery handled with an atomic claim (`state.set(..., if_absent=True)`) | `commands/_incidents.py`, `claim` |
| A declared event with a JSON Schema that other bundles can subscribe to | `schemas/tool_degraded.json`, `schemas/incident_resolved.json` |
| Handlers chained through the bundle's own event, as a service principal (`run_as`) | `diagnose` on `agent-watch.tool_degraded` |
| Model inference and an artifact from a handler (`motet.models.infer`, `motet.artifact_store`) | `diagnose` |
| A webhook handler with a `where` filter | `take_alert` on `webhook.alerts.*` |
| A tool reading the state the handlers keep | `tools/incidents.py` |
| Handlers, commands and the tool tested with no stack (`LocalRuntime.emit`) | `tests/test_agent_watch.py` |

**Pipeline**:

```mermaid
graph LR
    A["core.tool_execution_failed"] --> B["tally_failures<br/>(batch, window)"]
    W["webhook.alerts.*"] --> C["take_alert<br/>(where severity)"]
    B -->|"threshold crossed"| D["agent-watch.tool_degraded"]
    C -->|"critical alert names a tool"| D
    D --> E["diagnose<br/>(as agent-watch/bot)"]
    E --> F["motet.models.infer"]
    E --> G["incident note<br/>(artifact)"]
    H["incidents tool"] --> S["bundle state"]
    B --> S
    C --> S
    E --> S
```

**Showcase handler** — counting failures and publishing a declared event:

```python
from motet_sdk import MotetContext, motet
from motet_sdk.events import CommandFailed, EventBatch

@motet.on("core.tool_execution_failed", batch=50, window_seconds=30)
def tally_failures(events: EventBatch[CommandFailed], motet: MotetContext) -> None:
    conf = settings(motet.state)
    for event in events:
        if not claim(motet.state, event.event_id):
            continue  # delivery is at least once: a redelivered event counts once
        tool_name = event.data.tool_name or event.data.command_type
        failures = record_failure(motet.state, tool_name, event_time(event.timestamp),
                                  event.data.error.type or "unknown", event.data.command_id,
                                  int(conf["window_seconds"]))
        incident = get_incident(motet.state, tool_name)
        if incident and incident.get("status") == "open":
            incident["failures"] = int(incident.get("failures") or 0) + 1
            put_incident(motet.state, incident)
        elif len(failures) >= int(conf["threshold"]):
            incident = open_incident(motet.state, tool_name, cause="failures", failures=failures,
                                     window_seconds=int(conf["window_seconds"]))
            motet.publish_event(degraded_event(incident))  # goes out as agent-watch.tool_degraded
```

**Showcase handler** — reacting to the bundle's own event as a service principal:

```python
from motet_sdk import MotetContext, motet
from motet_sdk.events import EventBatch

@motet.on("agent-watch.tool_degraded", run_as="agent-watch/bot")
def diagnose(events: EventBatch[ToolDegraded], motet: MotetContext) -> None:
    conf = settings(motet.state)
    for event in events:
        incident = get_incident(motet.state, event.data.tool_name)
        if not incident or incident.get("diagnosis_artifact_id"):
            continue  # already diagnosed on an earlier delivery
        reply = motet.models.infer(
            provider=conf["provider"],
            model_name=conf["model_name"],
            messages=[{"role": "user", "content": diagnosis_prompt(incident)}],
            max_tokens=400,
        )
        incident["diagnosis_artifact_id"] = motet.artifact_store.put(
            incident_note(incident, reply.get("content", "")),
            content_type="text/markdown",
            kind="incident_note",
        )
        put_incident(motet.state, incident)
```

The manifest grants what the handlers need and declares the events:

```yaml
run_as: ["agent-watch/bot"]
permissions:
  models: infer
  artifacts: own
  events:
    publish: true
    observe: ["core.tool_execution_failed", "agent-watch.tool_degraded", "webhook.alerts.*"]
    observe_scope: tenant
    publishes:
      - kind: tool_degraded
        schema: schemas/tool_degraded.json
      - kind: incident_resolved
        schema: schemas/incident_resolved.json
```

Run its tests with `pytest motet-sdk/examples/bundles/agent-watch/tests -q`; the bundle's README covers publishing it, the `alerts` webhook source and a bundle that follows its events. See [Event handlers](./sdk-events.md#event-handlers) in the SDK reference.

> **Source**: [`motet-sdk/examples/bundles/agent-watch/`](../../motet-sdk/examples/bundles/agent-watch/)

### openai-gateway — Passthrough OpenAI-compatible gateway

Run Motet as a multi-provider drop-in for anything that speaks OpenAI
(`OPENAI_BASE_URL` + API key): SDKs, Open WebUI, LibreChat, LangChain, CLIs.
One `/v1` URL, many `provider/model` ids, with Motet registry routing, vault
credentials, tenancy, allowlists, and budgets — without a Motet agent in the
path.

**What it demonstrates**: OpenAI-compatible `/v1` facade in `passthrough` mode,
deny-by-default `--allowed-models`, correlation headers, and the upgrade path
to `hosted_tools` / `agent` (see [cursor](#cursor--openai-compatible-ide-backend)).

Setup summary: enable the facade (`MOTET_OPENAI_COMPAT_ENABLED=true`), create a
service account with `--scope api`, `--facade-mode passthrough` and an `--allowed-models`
allowlist (without `--scope api` the token may call only the deploy routes), point the client at Motet `/v1` with the `sa_*` token as the API
key. No bundle deploy is required for the gateway itself.

> **Source**: [`motet-sdk/examples/bundles/openai-gateway/`](../../motet-sdk/examples/bundles/openai-gateway/)

### cursor — OpenAI-compatible IDE backend

Deploy Motet as an invisible model backend for Cursor (or any OpenAI Chat
Completions / Responses client). Two questions that are easy to conflate:

| Question | Answer for this agent |
|---|---|
| **Who owns the tool loop?** | Motet (`agent` mode + client-tool handback) |
| **Whose system prompt is primary?** | The client’s inbound harness (same contract as GPT/Claude) |

Motet tools, workflows, and skills are additive. IDE tools (Read, Shell,
ApplyPatch, …) run on the client via handback. When asked who it is, the agent
identifies as the selected model, not as Motet: its prompt names `{{model}}`,
which Motet fills in with the model the request chose.

**What it demonstrates**:

| Capability | Where |
|---|---|
| OpenAI-compat `/v1` in **agent** mode | Facade + service account `--facade-mode agent` |
| Client harness as primary system prompt | `metadata.prompt_policy: client_system_primary` |
| Motet appendix (tools / workflows / skills) | Agent `system_prompt` — do not paste the client harness |
| Conversation surface `cursor.cursor_ide` (in each installing organization's catalog) | `config/surfaces.yaml` (`id: cursor_ide`) + `allowed_surface_ids` |
| Frozen meta-tool bag | `tool_filter.required_tools`: `core.help`, `core.tools_search`, `core.tool_call` |
| Client-tool handback | Motet suspends; the IDE executes and resumes |
| Binding for clients that cannot send Motet extensions | Service-account `--agent-id cursor.backend` |

**Pipeline**:

```mermaid
flowchart TB
    subgraph cursor [Cursor IDE]
        Harness[Harness system prompt]
        ClientTools[Client tools Read / Shell / ApplyPatch]
        UserMsg[User + IDE context]
    end
    subgraph motet [Motet facade — agent mode]
        BundleAgent["cursor.backend"]
        Loop[Agent loop]
        MotetTools[Motet tools / workflows / skills]
        Handback[Turn suspension handback]
    end
    Harness -->|primary system| Loop
    BundleAgent -->|additive Motet appendix| Loop
    UserMsg --> Loop
    Loop --> MotetTools
    Loop --> Handback
    Handback --> ClientTools
```

1. The client sends its full harness system prompt plus user/IDE context — what
   it would send to GPT or Claude.
2. Motet runs `cursor.backend`: harness stays first; this bundle’s appendix is
   appended.
3. Client tools → Motet suspends and returns OpenAI `tool_calls`; the IDE
   executes them and resumes.
4. Motet tools / workflows → Motet runs them server-side.

Cursor `GetMcpTools` lists IDE MCP only. Motet-hosted tools use
`core.tools_search` / `core.help` / `core.tool_call`.

**Agent definition** (`agents/agents.yaml`):

```yaml
agents:
  - agent_id: backend
    aliases: ["cursor"]
    display_name: Cursor Backend
    description: >
      Invisible model backend for Cursor / OpenAI-compat IDE clients.
    allowed_roles: ["*"]
    allowed_surface_ids:
      - cursor_ide
    metadata:
      prompt_policy: client_system_primary
    system_prompt: |
      Additional capabilities from this backend (Motet):

      You have Motet server tools, workflows, and skills in addition to any
      client-provided tools. Prefer:

      - Client-provided tools for the user's local workspace (files, shell, edits,
        IDE context). Those run in the client's environment via tool handback.
      - Motet tools for server-side work the client cannot do: scheduling, Motet
        admin/history, Motet workflows, memory store/recall, Motet tool discovery,
        web fetch/search when appropriate, vault, long-running distributed commands.

      This request runs on {{model}}. When asked who you are or which model
      you are, answer with that model, not as Motet or another product.
    tool_filter:
      mode: discovery
      required_tools:
        - core.help
        - core.tools_search
        - core.tool_call
    skill_mode: discovery
    skill_max_per_turn: 3
    max_iterations: 60
    max_model_calls: 180
    max_tools: 12
```

The committed file has a longer appendix (two tool catalogs, memory pins). The
live inbound system message is the source of truth for the harness — do not
copy Cursor’s prompt into `agents.yaml`; Cursor updates it often.

**Key fields**:

| Field | Purpose |
|---|---|
| `agent_id` | `backend` (qualified `cursor.backend`, alias `cursor`). Motet is the backend, not the IDE |
| `metadata.prompt_policy` | `client_system_primary` — inbound `role=system` stays first; Motet branding is not used |
| `allowed_surface_ids` | Channel this agent may use: the bundle's own `cursor_ide` (from `config/surfaces.yaml`), which the organization's catalog holds as `cursor.cursor_ide` |
| `system_prompt` | Motet appendix only |
| `tool_filter.required_tools` | Frozen shortlist so the tools-prefix cache stays stable; catalog tools via `tools_search` → `tool_call` |
| `max_iterations` | Motet-tool recursion budget (60). Client handbacks do not burn it |
| `max_model_calls` | Cap on handback↔model loops per turn (180) |
| `max_tools` | How many tool schemas the conversation keeps from turn to turn (12: the permanent shortlist members plus the largest pinned group) |

**Surface** (`config/surfaces.yaml`):

```yaml
surfaces:
  - id: cursor_ide
    display_name: Cursor IDE
    description: Cursor / OpenAI-compat IDE client traffic for cursor.backend
```

Each organization that installs the bundle gets `cursor.cursor_ide` in its surfaces catalog; the facade stamps it on cursor.backend's conversations.

**Deploy and bind**:

```bash
motet deploy dir-deploy motet-sdk/examples/bundles/cursor
```

The stack's operator turns the endpoint on: `MOTET_OPENAI_COMPAT_ENABLED=true` in the stack's `.env`, then `motet local recreate` on a local stack. Handing the IDE's own tools back to it (`MOTET_OPENAI_COMPAT_AGENT_CLIENT_TOOLS`) is on unless the operator turns it off.

Then bind the mode, the agent and the models on a service account in your organization (`acme` on the local stack). Cursor can only send a base URL, an API key and a model id:

```bash
motet service-account create \
  --name cursor-facade \
  --scope api \
  --tenant acme \
  --project default \
  --facade-mode agent \
  --allowed-models 'openai/*,deepseek/*,moonshot/*' \
  --agent-id cursor.backend \
  --force-thinking \
  --force-thinking-effort medium
```

`--force-thinking` turns thinking on for Chat Completions clients that omit
`reasoning_effort`. Point Cursor’s custom OpenAI base URL at Motet `/v1` and
use the returned `sa_*` token as the API key.

Operator flags, mode ceilings, and thinking UI notes live in
[OpenAI-compatible API](./openai-compatible-endpoint.md) and the
bundle README. The passthrough sibling (no Motet agent) is
[openai-gateway](#openai-gateway--passthrough-openai-compatible-gateway).

> **Source**: [`motet-sdk/examples/bundles/cursor/`](../../motet-sdk/examples/bundles/cursor/)

### langfuse-cms — External prompt CMS via Langfuse Cloud

Opt-in demo that manages **one agent’s** system prompt in **Langfuse Cloud**
and optionally records that agent’s turn usage/cost there. Motet does **not**
ship Langfuse as platform infrastructure — this bundle talks to your Cloud
project over HTTPS with keys a tenant admin sets as the bundle's secrets.
Platform cost tracking stays in Motet.

**What it demonstrates**: `turn_hooks.context_inject` to fetch a live system
prompt each turn, fail-soft fallback when Cloud/credentials fail,
`after_finalize` to push generation usage, bundle secrets (`secrets:` in the
manifest), and prompt management tools (`get_prompt` / `list_prompts` / `update_prompt`).

```yaml
# agents/agents.yaml (excerpt)
agents:
  - agent_id: "prompt-manager"
    display_name: "Langfuse CMS"
    system_prompt: ""   # empty on purpose — inject supplies the sole system prompt
    turn_hooks:
      context_inject:
        - "langfuse-cms.inject_langfuse_prompt"
      after_finalize:
        - "langfuse-cms.record_turn_to_langfuse"
```

```yaml
# langfuse-cms-tools/manifest.yaml (excerpt): set on that bundle, read with motet.vault.get_credential(name)
secrets:
  - name: public_key
    description: Langfuse Cloud public key (pk-lf-…)
    required: true
  - name: secret_key
    description: Langfuse Cloud secret key (sk-lf-…)
    required: true
  - name: host
    description: Langfuse Cloud host, e.g. https://cloud.langfuse.com or https://us.cloud.langfuse.com
    required: true
```

```python
@motet.command(timeout_seconds=30)
def inject_langfuse_prompt(
    data: InjectLangfusePromptData,
    motet: MotetContext,
) -> Dict[str, Any]:
    """context_inject hook: Cloud prompt or static fallback; never aborts the turn."""
    resolved = lf.resolve_turn_system_prompt(motet, ...)
    return {
        "system_messages": [resolved["system_prompt"]],
        "context_patch": {"langfuse_prompt_source": resolved["prompt_source"], ...},
    }
```

Setup summary: create a Langfuse Cloud project and text prompt named
`langfuse_cms.prompt_manager` (label `production`), deploy the bundle, set its
three secrets on `langfuse-cms-tools`, which holds the code that reads them (Manage's bundle drawer, or `motet bundle secrets set
langfuse-cms-tools public_key …` and the same for `secret_key` and `host`), then chat
as agent `langfuse-cms.prompt-manager`. Edit the Cloud
prompt → next message uses it (no redeploy).

> **Source**: [`motet-sdk/examples/bundles/langfuse-cms/`](../../motet-sdk/examples/bundles/langfuse-cms/) and [`langfuse-cms-tools/`](../../motet-sdk/examples/bundles/langfuse-cms-tools/)

### skills-demo — Agent Skills

Deployable demo of Motet Agent Skills. The model sees a compact catalog of names
and descriptions until it calls `core.activate_skill`, which loads the full
`SKILL.md` into the turn. A Motet-authored script skill's `SKILL.md` names the
command the model runs with `core.skill_shell` in the skill's workspace.

Anthropic’s Apache-2.0 reference skills are committed in the bundle. Proprietary
document skills (`pdf` / `docx` / `pptx` / `xlsx`) are not — fetch them locally
when you want them. No vault secrets are required for the committed example.

**What it demonstrates**:

| Capability | Where |
|---|---|
| Bundle skill trees (`skills/<name>/SKILL.md`) | `skills/` — cataloged on deploy |
| Agent allowlist + discovery | `skills-demo-app/agents/agents.yaml` — `skill_ids`, `skill_mode` |
| Progressive disclosure | `core.activate_skill` — full instructions only when needed |
| A script skill | `basic-script-skill`: `SKILL.md` names `python3 scripts/echo_payload.py`, run with `core.skill_shell` |
| The image the scripts run on | `config/exec.yaml` — `base_image_stack: python-minimal` |
| Apache reference skills | `brand-guidelines`, `frontend-design`, `theme-factory`, `algorithmic-art` |
| Optional local document skills | `scripts/fetch-skills.sh` — gitignored; not redistributed by Motet |

**Pipeline**:

```mermaid
graph LR
    A["skill catalog<br/>(name + description)"] --> B["core.activate_skill"]
    B --> C["full SKILL.md<br/>in the turn"]
    C --> D["core.skill_shell<br/>in the skill workspace"]
    D --> E["echo_payload.py"]
    E --> F["JSON envelope"]
```

**Agent definition** (`skills-demo-app/agents/agents.yaml`):

```yaml
agents:
  - agent_id: "skills"
    aliases: ["skills-demo"]
    display_name: "Skills Demo"
    description: >
      Agent Skills demo: Apache Anthropic reference skills plus a Motet
      script skill. Optional document skills can be fetched locally (gitignored).
    allowed_roles: ["*"]
    system_prompt: >-
      You are a helpful assistant with Motet Agent Skills. The model sees a
      compact catalog until you call core.activate_skill with the skill's name
      (for example brand-guidelines) and then follow those
      instructions. For a quick execution smoke test, activate
      basic-script-skill, run its script with core.skill_shell as its
      instructions say, and report the JSON result. Prefer activated skill
      guidance over inventing workflows.
    tool_filter:
      mode: "discovery"
      required_tools:
        - "core.activate_skill"
    skill_ids:
      - "skills-demo.algorithmic-art"
      - "skills-demo.basic-script-skill"
      - "skills-demo.brand-guidelines"
      - "skills-demo.frontend-design"
      - "skills-demo.theme-factory"
    skill_mode: "discovery"
    skill_max_per_turn: 3
    turn_hooks:
      conversation_analysis: "core.conversation_analysis"
      context_prepare: "core.prepare_context"
      finalize: "core.finalize_turn"
```

**Key fields**:

| Field | Purpose |
|---|---|
| `agent_id` | `skills` (qualified `skills-demo.skills`). Avoid `main` — that short id collides with other example bundles in the global alias map |
| `skill_ids` | Canonical skill ids this agent may use (`{bundle_id}.{name}`). Required in `allowlist` mode; optional prefilter in `discovery` mode (this example uses both) |
| `skill_mode` | `allowlist` discloses only `skill_ids`; `discovery` discloses visible skill metadata for model-driven activation. A discovery-mode agent without `skill_ids` lists up to `MOTET_SKILL_CATALOG_MAX_LISTED` skills in its prompt; past that it finds them with `core.tools_search` |
| `skill_max_per_turn` | Cap on skills the user's message activates in one turn (`/name` or `$name`) |
| `tool_filter.required_tools` | Always expose `core.activate_skill`; `core.skill_shell` arrives when a script skill is activated |
| `turn_hooks` | Core lifecycle hooks for conversation analysis, memory, and finalize |

**A script skill** (`skills/basic-script-skill/`):

The Motet-authored skill is a `SKILL.md` and a script, in the public Agent
Skills format; the bundle's `config/exec.yaml` names the image it runs on.
`SKILL.md` is the only place a skill describes its commands. The committed
`SKILL.md` also has how-to and expected-behavior sections (omitted here — they
contain nested fences).

```markdown
---
name: basic-script-skill
description: >
  Motet demo skill that runs a bundled Python script and returns a JSON
  envelope. Use to verify skill deployment and script execution.
---

# Basic Script Skill

Run the script from the skill's folder with `core.skill_shell`:
`python3 scripts/echo_payload.py --text "bundle-skill-smoke"`.
```

```python
# skills/basic-script-skill/scripts/echo_payload.py
from __future__ import annotations

import argparse
import json

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Emit a small JSON payload for bundle skill smoke tests."
    )
    parser.add_argument("--text", default="hello", help="Message text to include in payload.")
    args = parser.parse_args()

    payload = {
        "ok": True,
        "message": args.text,
        "source": "skills-demo.basic-script-skill",
    }
    print(json.dumps(payload))

if __name__ == "__main__":
    main()
```

The committed Apache skills (`brand-guidelines`, `frontend-design`,
`theme-factory`, `algorithmic-art`) are instruction catalogs — activate them
with `core.activate_skill` and follow the body.

**Deploy and try**:

```bash
motet bundle lint motet-sdk/examples/bundles/skills-demo
motet deploy dir-deploy motet-sdk/examples/bundles/skills-demo       # the skills
motet deploy dir-deploy motet-sdk/examples/bundles/skills-demo-app   # the agent that uses them
```

After reload you should see agent `skills-demo.skills` (alias `skills-demo`)
and the five committed skill ids. Open Chat Explorer and select **Skills Demo**:

1. Smoke-test the script skill: *Use the basic-script-skill to echo the text
   "sticky".* The agent activates the skill and runs
   `python3 scripts/echo_payload.py --text "sticky"` with `core.skill_shell`.
   Expect a JSON envelope with `ok: true`, `message: "sticky"`, and
   `source: "skills-demo.basic-script-skill"`.
2. Activate an instruction skill: *Activate the brand-guidelines skill and
   summarize how Motet should present primary vs secondary colors using that
   skill’s guidance.* The agent should call `core.activate_skill` for
   `skills-demo.brand-guidelines` before answering from the skill body.

**Optional — document skills (local only)**:

```bash
./motet-sdk/examples/bundles/skills-demo/scripts/fetch-skills.sh
# or a subset:
./motet-sdk/examples/bundles/skills-demo/scripts/fetch-skills.sh pdf
```

Then deploy both folders again. The fetch script sets `skill_ids` in
`skills-demo-app/agents/agents.yaml` to every `skills/*/SKILL.md` present. Those folders are gitignored — do not commit them.
Catalog + `core.activate_skill` runs on the committed `python-minimal` stack.
Full LibreOffice / poppler / office script pipelines need an operator-pinned
`python-office` image ([`docker/images/python-office/`](../../docker/images/python-office/README.md)) and
`base_image_stack: python-office` in this bundle’s `config/exec.yaml`.

> **Source**: [`motet-sdk/examples/bundles/skills-demo/`](../../motet-sdk/examples/bundles/skills-demo/) and [`skills-demo-app/`](../../motet-sdk/examples/bundles/skills-demo-app/)

## Patterns in short

Three common patterns in condensed form. The bundles in the first section are the complete, runnable versions.

### Data processing pipeline (ETL)

Extract, transform, load with parallel fan-out at each stage.

```python
from motet_sdk import BaseCommandData, MotetContext, motet

@motet.command()
def data_processing_pipeline(data: PipelineData, motet: MotetContext) -> Dict[str, Any]:
    """Process data through extract, transform, load pipeline."""
    extracted = motet.join([
        (extract_from_source, SourceData(source="source1")),
        (extract_from_source, SourceData(source="source2")),
        (extract_from_source, SourceData(source="source3"))
    ])

    transformed = motet.do(
        transform_data,
        data=TransformData(sources=extracted, transformation_rules=data.rules)
    )

    loaded = motet.join([
        (load_to_destination, LoadData(destination="db1", data=transformed)),
        (load_to_destination, LoadData(destination="db2", data=transformed)),
        (load_to_destination, LoadData(destination="cache", data=transformed))
    ])

    return {
        "status": "complete",
        "extracted_count": len(extracted),
        "transformed": transformed,
        "loaded_count": len(loaded)
    }
```

### Lead qualification workflow

Business process automation as a YAML workflow with conditional execution.

```yaml
workflow_id: lead_qualification
name: Lead Qualification
description: "Qualify leads through multi-step analysis"
input_parameters:
  lead_email:
    type: string
    required: true

steps:
  analyze_email:
    command_type: my_bundle.analyze_email
    parameters:
      email: "{{lead_email}}"
    dependencies: []

  check_crm:
    command_type: my_bundle.check_crm
    parameters:
      email: "{{lead_email}}"
    dependencies: [analyze_email]

  score_lead:
    command_type: my_bundle.score_lead
    parameters:
      analysis: "{{analyze_email.result}}"
      crm_data: "{{check_crm.result}}"
    dependencies: [analyze_email, check_crm]

  update_crm:
    command_type: my_bundle.update_crm
    parameters:
      email: "{{lead_email}}"
      score: "{{score_lead.score}}"
    dependencies: [score_lead]
    skip_condition: "if_equals:score_lead.qualified:False"

  send_notification:
    command_type: my_bundle.send_notification
    parameters:
      to: "sales@example.com"
      subject: "New Qualified Lead"
      body: "Lead {{lead_email}} scored {{score_lead.score}}"
    dependencies: [score_lead]
    skip_condition: "if_equals:score_lead.high_priority:False"
```

`skip_condition` is a string using a fixed operator set — `if_empty`, `if_not_empty`, `if_equals`, `if_contains`, and `if_failed`. There is no numeric comparison, so `score_lead` returns the `qualified` and `high_priority` booleans alongside the raw score and the workflow branches on those. Putting the threshold in the command rather than the condition also keeps the cutoff in one place. See [Workflows reference](./workflow-system.md) for the full vocabulary.

### Conditional workflow with fallbacks

Workflow with primary/fallback execution paths.

```yaml
workflow_id: conditional_workflow
name: Conditional Workflow
description: "Workflow with conditional execution and fallbacks"

steps:
  primary:
    command_type: my_bundle.primary_operation
    parameters:
      input: "{{input}}"
    dependencies: []

  fallback:
    command_type: my_bundle.fallback_operation
    parameters:
      input: "{{input}}"
    dependencies: [primary]
    skip_condition: "if_not_empty:primary.result"

  final:
    command_type: my_bundle.final_operation
    parameters:
      result: "{{primary.result}}"
      fallback_used: "{{primary.status}}"
    dependencies: [primary]
```

## Where to go next

- [Your first bundle](./your-first-bundle.md): build one of your own, start to finish
- [SDK reference](./sdk-reference.md): every `motet.*` call the examples use
- [Building workflows](./building-workflows.md): the YAML the workflow examples are written in
- [Best Practices](./best-practices.md): what to carry from the examples into your own bundle
- [Troubleshooting Guide](./troubleshooting-guide.md): when an example does not publish or run
