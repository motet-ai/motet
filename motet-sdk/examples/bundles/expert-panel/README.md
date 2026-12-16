# Expert Panel Bundle

Multi-agent expert panel that analyzes topics from opposing perspectives, then synthesizes a balanced assessment. Demonstrates workflow-driven parallel execution using `core.agent_turn`, a command step that keeps each finished panel in the bundle's own state (`motet.state`), and recall of past panels across conversations.

## What It Does

Given a topic (e.g., "remote work", "AI regulation"), three specialist agents each take a full turn analyzing it:

| Agent | Role |
|-------|------|
| `expert-panel.optimist` | Finds opportunities, benefits, and positive potential |
| `expert-panel.skeptic` | Identifies risks, challenges, and failure modes |
| `expert-panel.synthesizer` | Produces a balanced, actionable assessment; recalls prior panels via the `recall_discussion` tool |

The workflow runs the optimist and skeptic as **parallel agent turns**, then feeds both responses into the synthesizer agent. A last step, `expert-panel.record_discussion`, keeps all three responses for later recall and passes the synthesis through as the workflow's result. A full run takes roughly a minute. Each `core.agent_turn` pins `openai` / `gpt-5.4-mini` and `enable_thinking: true` in each step's `overrides` so the panel uses a thinking-capable model even when the chat turn is on something else. Pass `provider` and `model_name` to change the pin.

## Quick Start

```bash
motet deploy dir-deploy motet-sdk/examples/bundles/expert-panel-tools   # its commands and tools
motet deploy dir-deploy motet-sdk/examples/bundles/expert-panel         # its agents and workflows
motet workflows list   # should include expert-panel.discuss
motet agents list      # should include the three expert-panel.* agents
```

Run the panel directly, without going through an agent:

```bash
motet command run core.tool_execution --timeout 300 --data '{
  "tool_name": "core.tool_call",
  "parameters": {
    "tool_name": "workflow_expert-panel.discuss",
    "parameters": {"topic": "four-day work week"}
  }
}'
```

Workflows are invoked through `core.tool_call`, not `core.tool_execution` — the
latter only resolves registry tool names and will report `workflow_expert-panel.discuss`
as not found.

### Chat demo

Open **http://localhost:5173/chat/** (or `/chat/` via the API), authenticate, then send:

> Call core.tool_call with tool_name "workflow_expert-panel.discuss" and parameters {"topic": "four-day work week"}. Then present the synthesizer assessment.

Naming the dispatch is what makes this reliable, and it does double duty. Shorter
asks like "run an expert panel on X" read to the model as something it can answer
unaided, so it writes its own pros-and-cons essay instead of convening the panel.
A named tool or workflow also pins the turn to the tool-calling path: analytical
wording alone ("assess", "evaluate") hints chain-of-thought reasoning, which answers
from its own data gathering and never dispatches.

If you use `motet chat` rather than the browser demo, pass `--stream`: a panel
run outlasts the CLI's 60s non-streaming read timeout.

What comes back is the synthesizer's markdown verbatim, with no agent commentary
around it. `discuss.yaml` declares `presentation: {user_facing: true, requires_llm:
false}`, so the loop streams the final step and skips the post-workflow LLM pass.
Without it the calling agent receives all three turns in full — around 170k
characters, large enough to be offloaded to an artifact — and then has to page that
artifact back in to find the synthesis, which costs minutes and often surfaces the
wrong section.

Then, in the same conversation:

> Call expert-panel.recall_discussion with topic "four-day work week" and tell me what each perspective said.

## How It Works

Each workflow step invokes `core.agent_turn`, which gives every agent the full lifecycle:

1. **System prompt** applied from `agents.yaml` (persona, instructions)
2. **Turn hooks** (`prepare_context`) prepare the turn; each panel step puts the topic (and the two analyses, for the synthesizer) on a user message so the turn has text to work with
3. **LLM inference** with tool access (the synthesizer can use `recall_discussion`)
4. **`finalize_turn`** completes the turn

The panel's record is the bundle's own: `record_discussion` writes it to `motet.state`
in the `user` scope (one person in one project), and `recall_discussion` reads that
same state. Neither depends on what the agent turns store elsewhere.

### State layout

| Key | Value |
|---|---|
| `panel:<topic-slug>` | `{topic, discussions: [{held_at, conversation_id, contributions: {optimist, skeptic, synthesizer}}]}` — the topic's latest 3 panels, each contribution cut to 20,000 characters |

`<topic-slug>` is the topic lowercased with each run of other characters turned into
`-` (`"Four-day work week"` → `four-day-work-week`). Running a panel again on the same
topic adds to the list. The helpers live in `commands/_panels.py`.

## Bundle Structure

- `manifest.yaml` — bundle metadata and load order
- `agents/agents.yaml` — the 3 agents: optimist, skeptic, synthesizer
- `commands/_panels.py` — the panel store in `motet.state` (keys, topic matching)
- `commands/record_discussion.py` — workflow step: keep the panel, pass the synthesis through
- `tools/recall_discussion.py` — recall past panel discussions by topic
- `workflows/discuss.yaml` — parallel agent turns → synthesis → record

The panel steps call `core.agent_turn` directly with each agent's ID; the only bundle
command is the final `record_discussion` step.

## Workflow

```mermaid
graph LR
    T["Topic"] --> O["core.agent_turn<br/>optimist"]
    T --> S["core.agent_turn<br/>skeptic"]
    O --> SY["core.agent_turn<br/>synthesizer"]
    S --> SY
    SY --> RD["expert-panel.record_discussion<br/>panel kept in motet.state"]
    RD --> R["Balanced Assessment"]
```

`analyze_optimist` and `analyze_skeptic` run in **parallel** (no dependencies on each other). `synthesize` waits for both to complete, receiving their `final_response` outputs in its user message. `record` waits for `synthesize`, stores the three responses, and returns the synthesizer's `final_response` as the workflow's output.

## Features Demonstrated

- **Parallel agent turns**: two full `core.agent_turn` steps run side by side, then feed a third
- **Bundle state from a workflow step**: `record_discussion` keeps each panel in `motet.state` (`user` scope) without changing the workflow's output
- **Tool-based recall**: the synthesizer explicitly uses `recall_discussion` to look up past panels by topic
- **Cross-conversation recall**: `recall_discussion` finds panels held in earlier conversations, so repeated runs build on prior assessments
- **Topic matching in the bundle**: `recall_discussion` reads the topic's own key first, then topics whose slug covers at least 80% of the query's words, so unrelated panels stay out

## Usage

### Recalling Past Discussions

The `recall_discussion` tool lets agents query past panel discussions:

```
"What did the panel say about remote work?"
→ expert-panel.recall_discussion(topic="remote work")

"What risks did we identify around AI regulation?"
→ expert-panel.recall_discussion(topic="AI regulation", perspective="skeptic")
```

`perspective` accepts `optimist`, `skeptic`, `synthesizer` (or `all`, the default);
`synthesis`, `moderator`, and `critic` are accepted as aliases. Directly:

```bash
motet command run core.tool_execution --timeout 90 --data '{
  "tool_name": "expert-panel.recall_discussion",
  "parameters": {"topic": "remote work", "limit": 6}
}'
```

Each result has `content`, `perspective`, `topic`, `created_at`, `conversation_id`
and `state_key`; `recall_path` says how the topic was found (`exact`, `topic_match`
or `none`). Results come back context-processed, so keys are namespaced
(`recall_discussion.result_count`) rather than flat.

## Testing

The bundle's Python surface is the record step and the recall tool, and recall is
exactly where a bundle can look healthy while returning nothing.
`tests/unit/bundles/test_expert_panel_bundle.py` runs `record_discussion` and
`recall_discussion` against the SDK's in-memory state, with no stack or LLM involved:

```bash
pytest tests/unit/bundles/test_expert_panel_bundle.py -q
```

## Troubleshooting

**The agent answers the question itself instead of running the panel.** Use the
explicit `core.tool_call` prompt above. Model routing decides between answering
directly and dispatching a tool, and a request for a balanced assessment looks
answerable without help. Naming the workflow also keeps intent detection from
hinting a chain-of-thought strategy, which cannot dispatch.

**`recall_discussion` returns 0 results.** Run a panel first — it recalls what
`record_discussion` stored, so there is nothing to find before the first run. Check
that the workflow's `record` step returned `store_status: stored` and a `state_key`.
Panels are per user, so ask as the same user, and use words from the original topic.

**A bundle tool outranks its own workflow in discovery.** Agents reach uncatalogued
capabilities through `core.tools_search`, which ranks tools and workflows together.
Generic keywords on a recall tool (`panel`, `discussion`, `debate`) beat the workflow
for "run a panel on X", so the agent searched for a way to recall a discussion that
had never been held. Keep recall-tool keywords past-tense; check with:

```bash
motet command run core.tool_execution --timeout 60 --data '{
  "tool_name": "core.tools_search",
  "parameters": {"query": "run an expert panel discussion on a topic", "limit": 3}
}'
```

## Extending

Ideas for extending this bundle:

- **Add more perspectives**: Add a `pragmatist` agent that focuses on implementation feasibility
- **Scheduled re-evaluation**: Use the scheduler to re-run panels periodically and track how assessments evolve
- **Debate mode**: Have agents respond to each other's analyses in a second round before synthesis
- **Domain specialization**: Create topic-specific agents (e.g., `economist`, `ethicist`) for deeper analysis
