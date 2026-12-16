# deep-research

Multi-step research bundle demonstrating LLM-powered planning, parallel execution, content analysis, and reports kept in the bundle's own state (`motet.state`).

## How to use

### 1. Deploy

With the local stack running (`motet local up`) and auth configured:

```bash
motet bundle lint motet-sdk/examples/bundles/deep-research
motet deploy dir-deploy motet-sdk/examples/bundles/deep-research-tools   # its commands and tools
motet deploy dir-deploy motet-sdk/examples/bundles/deep-research         # its agents and workflows
```

Confirm the bundle is loaded:

```bash
motet deploy list
motet workflows list   # should include deep-research.research
```

### 2. Chat demo (recommended)

Open **http://localhost:5173/chat/** (or `/chat/` via the API), authenticate, then send:

**Run the research workflow:**

> Please run the deep-research research workflow on topic "Python programming language history and current status" with num_queries=2, max_results_per_query=3, max_pages=2. Present the final report when done.

The agent typically discovers the workflow via `core.tools_search`, then executes it through `core.tool_call`. Watch the Steps panel for:

`plan_queries` → `gather_sources` (`core.web_search`) → `analyze_sources` (`core.http_get_browser`) → `synthesize`

**Recall a stored report** (after a successful run with `store_report=true`, the default):

> Use the deep-research.recall_research tool to recall any previously stored deep research reports about Python programming. Summarize what you find.

Shorter natural-language prompts also work, for example:

> Research quantum computing breakthroughs in 2026

Use smaller `num_queries` / `max_pages` for faster smoke tests; defaults are larger (see Configuration).

### 3. CLI — run the workflow

```bash
motet command run core.workflow_execution --timeout 600 --data '{
  "workflow_id": "deep-research.research",
  "workflow_name": "Deep Research",
  "context": {
    "topic": "Python programming language history and current status",
    "num_queries": 2,
    "max_results_per_query": 3,
    "max_pages": 2,
    "provider": "openai",
    "model_name": "gpt-4o-mini",
    "store_report": true
  }
}'
```

### 4. CLI — run a single command

```bash
motet command run deep-research.plan_queries --data '{
  "topic": "Python programming language",
  "num_queries": 2,
  "provider": "openai",
  "model_name": "gpt-4o-mini"
}'
```

Recall a stored report and check how it was found:

```bash
motet command run core.tool_execution --timeout 60 --data '{
  "tool_name": "deep-research.recall_research",
  "parameters": {"topic": "Python programming language", "limit": 3}
}'
```

`recall_path` is `exact` when the topic's own key held a report, `topic_match` when the report came from another topic whose words cover the query, and `none` when nothing matched.

### 5. Wire / tool name (for agents)

| Kind | Internal id | Typical agent tool name |
|---|---|---|
| Workflow | `deep-research.research` | `workflow_deep-research__research` |
| Tool | `deep-research.recall_research` | `deep-research.recall_research` (via `core.tool_call`) |

## What it showcases

| Capability | Where demonstrated |
|---|---|
| **LLM planning** (`motet.models.infer`) | `plan_queries` — decomposes a topic into search queries |
| **Parallel fan-out** (`motet.apply`) | `gather_sources` — searches all queries concurrently |
| **Tool + LLM composition** | `extract_findings` — browser fetch + LLM extraction in one command |
| **Nested parallelism** | `analyze_sources` — applies `extract_findings` across pages in parallel |
| **Bundle state** (`motet.state`, `user` scope) | `synthesize` — keeps the final report for later recall |
| **Custom tool** (`@motet.tool`) | `recall_research` — retrieve past reports from the bundle's state |
| **Workflow orchestration** | `research.yaml` — 4-step pipeline with data flow between steps |
| **Reading tool output** | `search_source` — normalizes context-processed keys and scalars |
| **Testing bundles** (`MockMotetContext`) | [`tests/unit/bundles/test_deep_research_bundle.py`](../../../../tests/unit/bundles/test_deep_research_bundle.py) |

## Pipeline

```mermaid
graph LR
    P["plan_queries<br/>(LLM)"] --> G["gather_sources<br/>(parallel search)"]
    G --> A["analyze_sources<br/>(parallel fetch + LLM extract)"]
    A --> S["synthesize<br/>(LLM synthesis + report kept in state)"]
```

## Commands

### plan_queries
Calls `motet.models.infer()` to generate 3–10 diverse search queries from a broad topic. Returns `planning_status`: `planned`, or `fallback_topic_only` when the model's JSON can't be parsed and the bare topic is searched instead — so a thin run is distinguishable from a topic that genuinely produced one query.

### search_source
Executes a single `core.web_search` query. Used as the worker-level command fanned out by `gather_sources`.

Also the reference for **reading tool output**: results come back context-processed, which namespaces a tool's keys and label-prefixes its scalars, so `core.web_search` returns its items under `web_search.results` and its backend as `"web_search_path: ddgs"`. The `_search_items` / `_search_path` helpers show that normalization; copy them when your bundle reads any tool's output.

### gather_sources
Uses `motet.apply(search_source, ...)` to run all search queries in parallel, then deduplicates by URL while keeping each query's search order (`analyze_sources` applies the `max_pages` cap that bounds fetch cost). Forwards `provider` / `model_name` so `core.web_search` can try native LLM search; URL-bearing `ddgs` results remain the reliable fallback for long research queries.

### extract_findings
Fetches one page with `core.http_get_browser` (page text arrives as `main_content`), then uses `motet.models.infer()` to extract structured findings (facts, relevance rating, summary). A page with no extractable text is reported as low relevance instead of being sent to the LLM.

### analyze_sources
Uses `motet.apply(extract_findings, ...)` to fetch and analyze up to `max_pages` sources in parallel. Results are sorted by relevance.

### synthesize
Calls `motet.models.infer()` to synthesize all findings into a markdown research report, then keeps it under `report:<topic-slug>` in the **`user`** state scope (one person in one project) via `motet.state.set(..., scope="user")`, with the source URLs and counts. Running the research again on the same topic replaces the report. The command returns `state_key`, `store_status` (`stored`, `stored_truncated` when the report was cut to fit the 256 KB value limit, `error`, `not_requested`, or `skipped_no_findings`) and `store_error`, so callers can verify persistence (not just trust narrative text). `<topic-slug>` is the topic lowercased with each run of other characters turned into `-`; the helpers live in `commands/_reports.py`.

## Tools

### recall_research
Custom bundle tool (`@motet.tool`) that retrieves previously completed research reports from the same `user` state scope `synthesize` writes. It reads the topic's own key first; failing that, it scores every `report:` key by how many of the query's words its slug holds and returns topics covering at least 80% of them. Each result has the report (`content`), `topic`, `source_urls`, counts, `created_at` and `state_key`. Completes the research lifecycle — the workflow writes the report, this tool reads it across conversations.

## Workflow

The `research` workflow chains all four top-level steps:

```yaml
plan_queries → gather_sources → analyze_sources → synthesize
```

Registered as `deep-research.research` after deploy. See [How to use](#how-to-use) for chat and CLI examples.

## Testing

The bundle's commands are unit-tested without a running Motet stack, using the SDK's `MockMotetContext` to inject mocked LLM and tool resources; its `state` is an in-memory store, so report storage and recall run for real:

```bash
pytest tests/unit/bundles/test_deep_research_bundle.py -q
```

```python
from unittest.mock import Mock
from motet_sdk.testing import MockMotetContext

models = Mock(infer=Mock(return_value={"content": '["query one", "query two"]'}))
result = plan_queries(PlanQueriesData(topic="rust async", num_queries=2), MockMotetContext(models=models))

assert result["queries"] == ["query one", "query two"]
assert result["planning_status"] == "planned"
```

Bundle modules aren't on the default `PYTHONPATH`, so the tests load them by file path under their canonical package names (`bundle.deep-research.commands.*`) via `tests/unit/bundles/_deep_research_test_loader.py` — the same package layout the worker's bundle loader builds, which keeps relative imports like `from .search_source import search_source` working. Copy that loader when testing your own bundle.

## Troubleshooting

| Symptom | Where to look |
|---|---|
| Report says "No verified findings were extracted" | `synthesize` returns `store_status: skipped_no_findings`. Check `analyze_sources.analyzed` — pages fetched but empty means the sites blocked the browser; raise `num_queries` / `max_results_per_query` or pick a narrower topic. |
| Only one query was searched | `plan_queries` returned `planning_status: fallback_topic_only`, meaning the model didn't emit a JSON array. Retry, or use a model that follows JSON instructions. |
| `recall_research` finds nothing after a successful run | Confirm `synthesize` returned `store_status: stored` with a `state_key`. Recall is per user and topic-filtered, so ask as the same user and use words from the original topic. |
| Sources list is empty | `search_source` returns `web_search_path` (`ddgs` or the native provider path) and `error` on failure — run it standalone to see which backend answered. |

## Configuration

| Parameter | Default | Description |
|---|---|---|
| `topic` | *(required)* | Research topic |
| `num_queries` | 5 | Search queries to generate |
| `max_results_per_query` | 5 | Results per search query |
| `max_pages` | 8 | Pages to fetch and analyze |
| `max_chars` | 4000 | Content chars per page for LLM |
| `fetch_timeout` | 30 | Browser timeout per page (seconds) |
| `provider` | openai | LLM provider |
| `model_name` | gpt-4o-mini | LLM model |
| `store_report` | true | Keep the report in the bundle's state for `recall_research` |
