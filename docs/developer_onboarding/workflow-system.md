# Workflows reference

Every field of a workflow file, the placeholders, loops and conditions, the `motet.workflows` calls, and the rules for workflows registered without a bundle. It does not teach: [Build a workflow](./building-workflows.md) does, and [When a workflow pauses](./when-a-workflow-pauses.md) explains runs that stop and continue.

A workflow is a set of steps with dependencies. Every step is a command, and a step may be another workflow. Steps with no dependency between them run at the same time; a step runs once every step it depends on has finished.

## Workflow ids, and who can run one

| Id | Where it comes from |
|---|---|
| A bare or `core.` id | Built in |
| `{namespace}.{workflow_id}` | A file in the `workflows/` directory of an `app` bundle with that namespace |
| `user.<handle>.<local_id>` | Registered without a bundle: see [Runtime-authored workflows](#runtime-authored-workflows-user) |

What a caller can find and run depends on who is asking: their organization, project, roles and identity. Discovery (`motet.workflows.list()`, `GET /api/v1/workflows`) is the source of truth for what a caller can use. Asking for a workflow by id does not get around it: a run of one the caller cannot see fails.

Keep a workflow's id stable once others use it: agents, schedules and other workflows name it.

## The file

A bundle's workflows are YAML files in `workflows/` at the root of an `app` bundle. An `app` bundle holds agents and workflows and no code, and `motet bundle lint` refuses a bundle that mixes workflows with commands. The commands a workflow's steps run are core commands, or those of a `tools` bundle with the same namespace.

- Every `*.yaml` file whose name does not start with `_` is loaded when the bundle is deployed.
- One workflow a file. The file's name without `.yaml` is the local id when `workflow_id` is omitted.
- Use a local id in the file (`multi_step_calc`). It is registered under the bundle's namespace, as `{namespace}.{workflow_id}`: `my-bundle.multi_step_calc`.

## YAML structure

### Top-level fields

| Field | Required | Description |
|-------|----------|-------------|
| `workflow_id` | Recommended | Local workflow id; becomes `{namespace}.{workflow_id}` when loaded. Defaults to the filename stem if omitted. |
| `name` | Recommended | Human-readable name. |
| `description` | Recommended | Description used for discovery and for the tool the model sees. |
| `required_inputs` | No | List of parameter names the model must provide (e.g. `["url", "query"]`). |
| `input_parameters` | No | Map of parameter name to JSON Schema (type, description, examples, default). |
| `use_for` | No | List of use cases: `tool` (discoverable as a tool, indexed for search), `facilitation` (for facilitator-only orchestration). Default when omitted or empty is `["tool"]`. Use `["facilitation"]` for workflows that should not appear in the tool list or search index. |
| `keywords` | No | Extra discovery terms (e.g. `browser`, `playwright`, `url`). Combined with tokens from the workflow id, name, and step tool names when agents search the catalog. Use this when the workflow should rank for words that live on the nested tools. |
| `output_field` | No | Name of the field in the final step's output that contains the primary presentable content (e.g. `digest_markdown`, `summary`, `report`). When set, the agent is given this field in full so it can present it directly. Omit if the final step's `result` key is the intended output. |
| `conversation_scope` | No | `inherit` (default) uses the caller's conversation. `run` makes one child conversation for the whole execution so every step shares it: use this when a conversation-scoped MCP server (Playwright) must not share the parent chat's browser. Parallel runs get different children. |
| `max_nesting_depth` | No | How deep this workflow may nest other workflows (default 5). |
| `steps` | Yes | Map of step id to step definition. The map key is the step's id in `dependencies` and in `{{step_id.field}}`. |

### Step fields

| Field | Required | Description |
|-------|----------|-------------|
| `step_id` | No | Same id as the map key. Omit it in YAML; the loader copies the key. |
| `name` or `description` | Recommended | Step name, shown in run views and logs. |
| `command_type` | Yes | The command to run: `core.tool_execution`, `core.agent_turn` for a full chat turn, `core.agent_loop` for a loop step (see [Agent Loop](./agent-loop.md)), `core.workflow_execution` for another workflow, or a bundle command like `my-bundle.calculate`. Motet's internal commands (seats, deployment, `core.gather`, `core.map`) are refused; `GET /api/v1/commands/{command_type}` answers `open_to`: `members` and `authors` are the ones a step may name. |
| `command_data` | Yes | The command's data. `parameters` is a synonym, used when `command_data` is omitted. |
| `dependencies` | No | List of step ids that must complete before this step runs. |
| `execution_context` | No | `timeout_seconds`, the longest the step's command may take. It is the only key; any other is an error. Where the step runs follows from its command: a bundle's command runs where the bundle runs, an MCP tool call on the organization's workers. |
| `continue_on_failure` | No | If true, this step's failure does not fail the run, and the steps that depend on it still run. |
| `fallback_step_id` | No | Step to run if this step fails. |
| `skip_condition` | No | A [condition](#conditions) that skips this step when it holds. |
| `step_retry_attempts` | No | Number of retries for this step. |
| `step_retry_delay_seconds` | No | Delay between retries (exponential backoff). |
| `foreach` | No | Context path to a list; the step runs once for each item, in order. See [Loops](#loops). |
| `loop_var` | No | Name bound to the current foreach item in templates (default `item`). |
| `max_loop_iterations` | No | Hard cap on loop iterations (default `20`); a longer `foreach` list fails the step. |
| `until` | No | Break condition checked after each iteration. Without `foreach`, the step repeats until it holds. |
| `conversation_scope` | No | `inherit` (default) uses the caller, or the run's child when the workflow is `run`. `step` makes a child conversation for each invocation (or foreach item), and wins over a workflow's `run` child. |
| `ownership`, `type`, `schema`, `requires_confirmation` | No | Make the step pause for the client or a person. See [Steps that pause](#steps-that-pause). |

### When a step fails

A step fails when its command raises after its retries, or when it is a `core.agent_turn` whose turn ended in a model error (`stop_reason: "error"`); the error is the step's `error`, never an answer a later step reads. A step with a `fallback_step_id` runs the fallback in its place, even when the fallback lists the step as a dependency.

The steps that depend on a failed step are skipped, and so are the steps that depend on those. A step skipped by its own `skip_condition` is a branch not taken: the steps after it still run.

Every step that can still run does, then the run fails if any step failed without `continue_on_failure` or was skipped because of one. Its error names each of those steps, and the run's record keeps every step's result.

### Placeholders

Placeholders in `command_data` (or `parameters`):

- **Workflow inputs:** `{param_name}` or `{{param_name}}` (e.g. `{url}`, `{{query}}`). Filled from the context passed when the workflow is run.
- **Step results:** `{{step_id.field}}`, or array indexing like `{{step_id.results[0].final_response}}`.
- **Foreach overlays:** `{{chunk}}` (or your `loop_var`), `{{loop.index}}`, `{{loop.previous.final_response}}`.
- **No spaces inside the braces:** `{{ query }}` is not a placeholder and reaches the step as written.

### MCP tool results and `core.transform`

`core.tool_execution` stores MCP payloads as an envelope. `{{step_id.result}}` is that envelope (`content[]` / `structuredContent`), not the inner JSON. Do not `json_parse` the envelope.

Use named `core.transform` ops:

| Op | What it does |
|----|----------------|
| `mcp_text` | Unwrap MCP `content[]` / `structuredContent` (and `tool_execution` wrappers) to text |
| `playwright_result` | Take the `### Result` body from a Playwright MCP markdown report; no-op if that heading is absent |
| `json_parse` | Parse a JSON **string** (not a dict). Use after the unwrap ops. |

GitHub-style MCP (JSON already in `content[0].text`):

```yaml
command_type: core.transform
command_data:
  input: "{{search.result}}"
  operations:
    - type: mcp_text
      output_key: raw
    - type: json_parse
      output_key: parsed
```

Playwright `browser_evaluate` (markdown report). Return the JS value; do not `JSON.stringify` it in page code:

```yaml
command_type: core.transform
command_data:
  input: "{{extract_links.result}}"
  operations:
    - type: mcp_text
      output_key: raw
    - type: playwright_result
      output_key: result_body
    - type: json_parse
      output_key: result_links
```

## Conditions

`skip_condition` and `until` take the same operators. An unrecognized operator is rejected when the workflow loads.

| Operator | Holds when |
|---|---|
| `if_empty:<path>` | The value at the path is empty |
| `if_not_empty:<path>` | It is not |
| `if_equals:<path>:<value>` | It equals the value |
| `if_contains:<path>:<value>` | It contains the value |
| `if_failed:<step_id>` | That step failed |

There is no numeric comparison: you cannot write "skip when the score is under 70". Have the step before emit a boolean, such as `qualified`, and branch on that.

## Loops

### `foreach`: once for each item of a list

Use `foreach` when a step should run once for each item in a previous step's list. Iterations run in order, so a later one can read `{{loop.previous}}`. The step's result is `{"results": [...], "count": n, "stopped_reason": ...}`. A failed iteration fails the whole step. A `foreach` over `core.workflow_execution` is not supported.

```yaml
implement:
  command_type: core.agent_turn
  foreach: parse_plan.chunks
  loop_var: chunk
  max_loop_iterations: 8
  conversation_scope: step  # child conversation per chunk
  command_data:
    agent_id: "my-bundle.engineer"
    messages:
      - role: user
        content: |
          Execute this chunk only.
          Chunk: {{chunk}}
          Previous summary: {{loop.previous.final_response}}
  dependencies: [parse_plan]
```

### `until`: repeat until a condition holds

`until` stops a loop early. It is checked after each iteration against that iteration's result, bound to the reserved name `result`: `if_equals:result.passed:True` means "stop once the step reports `passed: true`". The body always runs at least once.

Set `until` without `foreach` to retry a step until it succeeds. It runs up to `max_loop_iterations` times, with `loop_var` bound to the attempt number, counted from 0.

The loop reports how it ended in `stopped_reason`: `until_met`, `items_exhausted` (a `foreach` list ran out), `max_iterations` (a counted repeat ran out), or `failed`. Check it in a later step to handle a loop that gave up:

```yaml
fix:
  command_type: core.agent_turn
  until: "if_equals:result.tests_passed:True"
  max_loop_iterations: 3
  loop_var: attempt
  command_data:
    agent_id: "my-bundle.engineer"
    messages:
      - role: user
        content: |
          Attempt {{attempt}}: fix the failing tests, then re-run them.
          Report tests_passed in your result.

ship:
  command_type: my-bundle.open_pr
  skip_condition: "if_equals:fix.stopped_reason:max_iterations"
  dependencies: [fix]
```

When `MOTET_WORKFLOW_SUSPEND_WAITS` is on (the default on a local stack and on hosted stacks), the workflow gives up its worker slot between iterations. The workflow command's timeout is still the deadline for the whole run.

## Steps that pause

| Step field | The run pauses until |
|---|---|
| `ownership: handback` | The client runs the named tool and returns its result. A tool step without it is run by Motet |
| `type: elicitation`, with a JSON `schema` | A person answers |
| `requires_confirmation: true` | A person approves or rejects, before Motet runs the tool |

```yaml
read_local:
  command_type: core.tool_execution
  ownership: handback
  command_data:
    tool_name: ReadFile
    parameters:
      target_file: "{{path}}"
```

How a paused run is resumed, and by whom: [When a workflow pauses](./when-a-workflow-pauses.md).

## A workflow as a step

A step with `command_type: core.workflow_execution` and `command_data: {workflow_id: ...}` starts a child run. A workflow may call itself: the same `workflow_id`, a new run. Depth is capped at 5 unless the workflow sets `max_nesting_depth`. Do not combine a nested workflow with `foreach` or `until` on the same step.

## Examples

A workflow agents can find and call:

```yaml
# workflows/navigate_and_capture.yaml
workflow_id: navigate_and_capture
name: Navigate and Capture
description: Navigate to a URL and take a screenshot.
keywords: [browser, playwright, url, screenshot]
conversation_scope: run  # own browser; two parallel captures do not share a tab
output_field: screenshot_url  # The final step returns { screenshot_url: "...", ... }

required_inputs:
  - url

input_parameters:
  url:
    type: string
    description: URL to open and capture.
  screenshot_name:
    type: string
    description: Name for the screenshot file.
    default: page_screenshot

steps:
  navigate:
    name: Navigate to URL
    command_type: core.tool_execution
    command_data:
      tool_name: mcp.playwright.browser_navigate
      parameters:
        url: "{url}"
    execution_context:
      timeout_seconds: 30
    dependencies: []

  screenshot:
    name: Take Screenshot
    command_type: core.tool_execution
    command_data:
      tool_name: mcp.playwright.browser_take_screenshot
      parameters:
        name: "{screenshot_name}"
    dependencies: [navigate]
```

Deployed in a bundle named `my-bundle`, its id is `my-bundle.navigate_and_capture`.

A workflow used only by a facilitator agent sets `use_for`, so it is not indexed or offered as a tool:

```yaml
# workflows/parallel_briefing.yaml
workflow_id: parallel_briefing
name: Parallel briefing
description: Internal workflow for facilitator; fans out to participants.
use_for: [facilitation]

steps:
  fan_out:
    name: Fan out to participants
    command_type: core.agent_turn
    command_data:
      # ... participant selection and turn data
    dependencies: []
```

## How a model calls a workflow

A workflow whose `use_for` includes `tool` is offered to the model as a tool named `workflow_<id>`. The model's arguments are the workflow's inputs.

## `motet.workflows`

Bundle code runs a workflow from inside a command. Each call runs the `core.workflow_execution` command. A bundle runs the workflows of its own namespace; another product's needs that bundle in `depends_on` and the workflow's id under `workflows` in the manifest's [permissions](./sdk-permissions-and-credentials.md).

| Call | What it does |
|---|---|
| `motet.workflows.list()` | The ids of the workflows the caller can run |
| `motet.workflows.get(workflow_id)` | The workflow's descriptor, a dict of JSON values, or `None` if not found |
| `motet.workflows.run(workflow_id, context={...})` | Runs the workflow with those inputs and returns its result |
| `motet.workflows.start(workflow_id, context={...})` | Starts it without waiting; returns a run id |
| `motet.workflows.status(run_id)` | `status` (queued, executing, completed, failed, cancelled, …) and, when the run is done, `result` or `error` |
| `motet.workflows.cancel(run_id)` | Stops the run: every step stops at its next cancel check |

`status` and `cancel` act only on runs the caller started (the same user and, for bundle code, the same bundle); any other run id raises `LookupError`:

```python
run_id = motet.workflows.start("calculator.multi_step_calc", context={"expression": "2 + 2"})
# ... later, in this command or another one
state = motet.workflows.status(run_id)
if state["status"] not in ("completed", "failed", "cancelled"):
    motet.workflows.cancel(run_id)
```

To compose a workflow run with other commands in `join` or `dispatch`, get its handle: `motet.commands.get("core.workflow_execution")`, with `{"workflow_id": ..., "context": {...}}` as the data. See [Resource helpers versus command composition](./distributed-command-system.md#resource-helpers-versus-command-composition).

## Runs

A run is one execution of a workflow, identified by `workflow_run_id`.

| Action | Endpoint | CLI |
|--------|----------|-----|
| List your paused runs | `GET /api/v1/workflows/runs?status=paused` | `motet workflows runs list` |
| Get run summary | `GET /api/v1/workflows/runs/{workflow_run_id}` | `motet workflows runs get <id>` |
| Resume | `POST /api/v1/workflows/runs/{workflow_run_id}/resume` | `motet workflows runs resume <id> --kind …` |
| Operator pause | `POST /api/v1/workflows/runs/{workflow_run_id}/pause` | `motet workflows runs pause <id>` |
| Cancel | `POST /api/v1/workflows/runs/{workflow_run_id}/cancel` | `motet workflows runs cancel <id>` |

`--kind` is one of `handback_tools`, `elicitation`, `confirmation`, `oauth` or `operator`. The other workflow routes are in the [API reference](./api-reference.md#workflows-http).

These act on your own runs: the list holds the runs you started, and another person's run is refused with 403. An organization's admin lists every person's paused runs in the project and can read, watch, pause and cancel any of them. Only the person a run belongs to resumes it, because a resume answers for them and the run goes on as them.

## Runtime-authored workflows (`user.*`)

Motet can validate and register a workflow definition from YAML or JSON without a bundle. A registered definition becomes a callable tool named `workflow_<workflow_id>`, like any other workflow.

**Id namespace**

- Runtime registrations are stored as `user.<handle>.<local_id>` (for example `user.k3x9q2a1.competitor_brief`); the handle is yours, 8 characters derived from your principal id
- The local id in the YAML may be bare (`competitor_brief`); Motet prefixes `user.<handle>.` on register. A local id is at most 39 characters, so the tool name fits a model provider's 64
- An id that names another person's handle is refused, and you cannot unregister or overwrite core or bundle workflows through this path

**Who can run it**

- A registered workflow is yours: only you list, find and run it, in any project of your organization
- Share it with the project you registered it in (`POST /api/v1/workflows/{workflow_id}/share` with `{"shared": true}`, or Share with project in Chat Explorer's Automations view) and everyone working in that project can find and run it, as themselves; its description says who shared it. `{"shared": false}` stops
- The project's **Workflow sharing** setting (Manage, Projects) decides who may share: any member (the default), only admins, or nobody. Changing it unshares nothing. Each share and unshare is in the audit log
- An organization's admin can stop sharing or delete anyone's workflow
- A workflow for the whole organization belongs in an app bundle an admin installs

**Surfaces (same pipeline)**

- **HTTP**: `POST /api/v1/workflows/validate`, `POST /api/v1/workflows/register`, `POST /api/v1/workflows/{workflow_id}/share`, `DELETE /api/v1/workflows/{workflow_id}`, `GET /api/v1/workflows/{workflow_id}/export`
- **CLI**: `motet workflows validate|register|share|unregister|export`
- **Manage**: the Workflows page downloads bundle-shaped YAML for loaded definitions. Catalog-only stubs cannot export. Unregister is for `user.*` only.
- **Agent tool**: `core.workflow_builder` with modes `validate`, `execute`, `register`, `share`, `unregister`, `export`. Register and share wait for the person's yes. For the YAML contract and placeholders, call `core.docs_read` with `doc_id=workflow-system` and `section` `YAML structure` (do not treat the tool description as the full manual).

**Durability**

- Register stores the full definition in the organization's workflow catalog, the only copy: every worker reads it from there when the workflow is called, so the new `workflow_*` tool runs on any of the organization's workers at once
- Share and unregister change that stored definition, so every worker sees the change on the next call (unregister is subject to ownership checks)

**Constraints**

- A step is a tool execution (`core.tool_execution`), a transform (`core.transform`) or another workflow (`core.workflow_execution`). Any other command is refused
- At most 50 steps, and a definition of at most 64,000 bytes
- Register stamps the caller's principal, organization and project as the workflow's owner and project, so it needs a principal and an organization. Replace and export of an existing `user.*` workflow require its author; unregister its author or an organization's admin. A shared workflow is unshared before it is replaced
- Prefer bundle YAML for workflows a product ships and versions; use `user.*` for experiments and for workflows an agent writes, then `export` to move one into a bundle

## Events

Each step publishes a `workflow_step` event when it starts and when it ends:

```python
{
    "kind": "workflow_step",
    "source": "workflow",
    "workflow_id": "my_workflow",
    "workflow_name": "My Workflow",
    "step_id": "step1",
    "step_name": "Step 1",
    "command_type": "core.tool_execution",
    "status": "started"  # or "completed", "failed"
}
```

A failed step's event also carries `error`, `code`, `retryable` and `error_ref`. The same events reach a chat client as [`workflow_step` frames](./chat-stream-reference.md#workflow_step).
