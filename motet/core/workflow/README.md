## Package: workflow

Workflow runtime package for. This package exposes a stable public API at
`motet.core.workflow` while keeping internals split across focused modules.

### Purpose
- Define workflow data models (`Workflow`, `WorkflowStep`, status enums). Optional `keywords` plus tokens from the workflow id, name, and step `tool_name`s are indexed for `core.tools_search` (`workflow_discovery_keywords`).
- Execute workflow DAGs with retries, fallbacks, sequential `foreach`, repeat-`until`, and step-level events
- Register/discover workflows with scoped visibility metadata
- Export canonical workflow schemas for LLM tool surfaces
- Register built-in workflow templates at package import

### Module Layout
- `__init__.py`: public facade + model definitions + package-level exports
- `builder.py`: author → validate → register/share/unregister/export pipeline
 (`run_workflow_builder`; shared by `core.workflow_builder` and HTTP).
 The tool description points at `core.docs_read` (`workflow-system`
 YAML structure) rather than embedding the full YAML manual.
- `user_catalog.py`: the tenant catalog of `user.*` workflows
 (`{tid}:user_wf:{id}`, `{tid}:user_wf:index`), their only copy, and who sees
 one: its author in any project, and everyone in its project once shared
 (`user_workflow_visible` over a `WorkflowCaller`). `find_visible_workflow`
 is the one lookup (a `user.*` id from the caller's catalog, any other from
 the registry); list / invoke / export filter fail-closed through it,
 `list_visible_workflows` and `assert_user_workflow_invokable`;
 `find_user_workflow` is the tenant-level lookup register, unregister and
 share decide on. Function-discovery docs are
 `workflow:{tid}:{id}`, scoped to the author and the shared project.
- `executor.py`: `WorkflowExecutor` facade (`execute_workflow`; composes mixins)
- `executor_suspend.py`: enter-pause mixin (checkpoint, operator control, nested/OAuth)
- `executor_resume.py`: leave-pause mixin (tagged resume, parent–child continue)
- `executor_steps.py`: level / step / foreach-until / events / conditions mixin. Independent levels use `portal_run_many`.
- `checkpoint.py`: `WorkflowCheckpoint` Redis store for mid-graph suspension (a sealed hash under the tenant's key, change-logged as stored; a run needs a tenant; it keeps the schedule's fire the run belongs to and the agent whose oversight settings its steps are held to, and `resume_workflow` puts both back on the resuming command)
- `registry.py`: `WorkflowRegistry` scoped registry of core and bundle
 workflows (it refuses a `user.*` id) and schema export
- `utils.py`: command lookup, validation, and parameter substitution helpers
- `builtins.py`: built-in workflow definitions and registration

Import only `WorkflowExecutor` from the package — the mixins are implementation
detail and keep a single `self` surface.

### Step ownership and suspension (issue #149)

Workflows may pause mid-graph without holding a worker slot. Resume uses a
claim (`resume_epoch`) so replayed payloads cannot re-run Motet side effects.
A resume whose step waits suspend it re-enters from the steps it started from
(`start_step_ids` on the run's record), so the calls it replays line up with
the ones it recorded. A question's `prompt` takes the run's values
(`{{topic}}`); a later step reads the answer as `{{<step>.answers.<field>}}`.
A handed-back tool is the client's and need not be registered on the server.

| Mechanism | How to author | Resume | Agent / OpenAI facade |
|-----------|---------------|--------|------------------------|
| Client handback | `ownership: handback` on a tool step | `resume_workflow` / `POST.../runs/{id}/resume` with `kind=handback_tools` + observations | Supported (surfaces as turn `tool_calls`) |
| Elicitation | `type: elicitation` + `schema` / `prompt` | `kind=elicitation` + `answers` | Not agent-path; use `resume_workflow` or HTTP |
| Confirmation | `requires_confirmation: true` (ownership stays `motet`) | `kind=confirmation` + `decision=approve\|reject` | Not agent-path; use `resume_workflow` or HTTP |
| OAuth | Motet MCP step returns `auth_required` | `kind=oauth` + `auth_status=completed\|failed` | Not agent-path; use `resume_workflow` or HTTP |

Default `ownership` is `motet`. Nested under an agent turn, **only handback** is
consumable; other suspend reasons fail fast with `WorkflowSuspendNotConsumable`
and stay resumable via the command/HTTP surface. List paused runs with
`GET /api/v1/workflows/runs?status=paused` or `workflow_runs_list`: the caller's
own runs (`list_paused_workflow_runs(principal_id=...)`). For the
organization's admin the API sends `workflow_runs_list_all` (every person's
runs in the project) and `workflow_run_control_any` (pause or cancel any of
them); both are internal commands. Only a run's own person resumes it.

**Operator control:** `POST.../runs/{id}/pause` and `.../cancel` (or
`workflow_run_control`) write a Redis sticky control signal for running runs
and LPUSH-wake registered waiters (same `{tenant}:wake:{waiter}:cancel` lists as
 task cancel). Cancel also writes the shared
`task:control:{workflow_run_id}` scope key so communicator / dispatch honor
via inherited `cancel_scopes`. The executor still honors at level boundaries.
Task cancel bridges to durable workflow cancel via
`{tenant}:workflow_runs:by_task:{task_id}`. Paused runs cancel immediately to terminal
`cancelled`. Operator pause uses `suspend_reason=operator` and resumes with
`kind=operator`.

### Bounded nesting (issue #189)

A step with `command_type: workflow_execution` (or `core.workflow_execution`) may
invoke another registered workflow — including itself — as a new DAG frame with
its own `workflow_run_id`. Depth is capped by `MOTET_WORKFLOW_MAX_NESTING_DEPTH`
(default 5) or per-workflow `max_nesting_depth`. Child suspend pauses the parent
with `child_workflow_run_id` / `blocked_step_id`; completing the leaf auto-continues
parents. `foreach` / `until` + nested `workflow_execution` remains banned.

### Public API
Import from the package:

```python
from motet.core.workflow import (Workflow,
 WorkflowStep,
 WorkflowExecutor,
 WorkflowRegistry,
 StepExecutionContext,
 step_command,
 validate_workflow,
 substitute_parameters,)
```

### Execution Flow
```mermaid
graph TD
 A["find_visible_workflow(workflow_id, caller)"] --> B["WorkflowExecutor.execute_workflow"]
 B --> C["Resolve execution levels from dependencies"]
 C --> D["Execute step command via CommandTypeRegistry + motet.do"]
 D --> E["Store step output into workflow.context"]
 E --> F["Substitute parameters for downstream steps"]
 F --> G["Emit workflow_step events (stream + event bus)"]
```

### Failed steps
A step fails when its command raises after retries or when its result has `stop_reason: "error"` (a `core.agent_turn` whose model call failed). Its dependents are skipped with `cause: dependency`, and that skip carries to theirs; a step skipped by its own `skip_condition` has `cause: condition` and its dependents run. A fallback runs in the failed step's place even when it depends on that step. After the last level, a run with a failed step that is not `continue_on_failure`, or a step skipped for one, raises `WorkflowStepsFailed` with the step results attached.

### Sequential foreach
Optional fields on `WorkflowStep` run a command once per item in a context list:

| Field | Default | Meaning |
|-------|---------|---------|
| `foreach` | `None` | Context path to a list (e.g. `parse_plan.chunks`) |
| `loop_var` | `item` | Name bound to the current item in templates |
| `max_loop_iterations` | `20` | Hard cap; exceeding it fails the step |
| `until` | `None` | Break condition checked after each iteration |

Iterations run **sequentially**. Each iteration substitutes `command_data` against an overlay that adds `{{<loop_var>}}`, `{{loop.index}}`, `{{loop.previous.*}}` (prior iteration’s unwrapped data; first iteration uses `final_response: ""`), `{{loop.previous_summaries}}` (prompt-ready joined text of **all** prior iterations’ `final_response`/`message`, tagged `[iteration N]`), and `{{loop.all_previous}}` (the raw list of prior unwrapped results). Step result stored in context is `{"results": [...], "count": n, "stopped_reason":...}`. Fail-fast on a failed iteration; `continue_on_failure` / `fallback_step_id` apply to the whole foreach step. Nested foreach via `core.workflow_execution` is rejected by `validate_workflow`.

### Repeat-until (`until`)

`until` is a break condition using the same operators as `skip_condition`, evaluated **after** each iteration against the iteration's unwrapped result bound to the reserved name `result` (e.g. `if_equals:result.passed:True`). It is repeat-until, not while: the body always runs at least once. An unknown operator is rejected by `validate_workflow` rather than silently never breaking.

Set `until` **without** `foreach` to get a counted repeat: the step runs up to `max_loop_iterations` times until the condition holds, with `loop_var` bound to the 0-based attempt number. This is how a step retries until a gate passes.

`stopped_reason` tells dependents how the loop ended — `until_met`, `items_exhausted` (foreach list ran out), `max_iterations` (counted repeat ran out), or `failed`. Gate on it to detect a loop that gave up:

```yaml
fix:
 command_type: core.agent_turn
 until: "if_equals:result.tests_passed:True"
 max_loop_iterations: 3
 loop_var: attempt
 command_data:
 agent_id: "app-builder.engineer"
 messages:
 - role: user
 content: "Attempt {{attempt}}: fix failing tests, then re-run them."

ship:
 command_type: app-builder.open_pr
 skip_condition: "if_equals:fix.stopped_reason:max_iterations"
 dependencies: [fix]
```

When `MOTET_WORKFLOW_SUSPEND_WAITS` is on, each foreach / until iteration
is a `suspend=True` child wait — the parent releases its slot between
iterations. The command timeout (`7200s`) is still the wall-clock deadline
for the whole run, not a per-iteration budget. Domain `PAUSED` (handback /
elicitation / operator) is a different wait: the command completes and
`resume_workflow` continues from the checkpoint.

### Template substitution semantics

`substitute_parameters` resolves `{{path}}` placeholders against the workflow context (dot paths + array indexing):

- **Canonical `{{path}}` placeholders resolve strictly.** A missing or `None` path becomes `None` when the placeholder occupies a whole value position (`"{{x}}"`) and empty text when embedded inside a larger string. Consumers see missing data as `None`/`""`, never the literal `{{...}}` template.
- **Single-brace `{path}` placeholders leave the literal text** on a miss, so prose that legitimately contains `{word}` is never deleted.
- Whole-value placeholders keep the value’s native type (bool stays bool, list stays list); embedded non-string values render as escaped JSON text.

`skip_condition` `if_equals` compares typed values: booleans match `True`/`true`/`1` and `False`/`false`/`0` case-insensitively, `None` matches `None`/`null`/`~`, and numbers compare numerically. Strings keep exact comparison.

### Optional dependencies (`continue_on_failure`)

A step declared with `continue_on_failure: true` is treated as an **optional dependency**: dependents run even when the step failed or is missing from context entirely (e.g. dispatch-level errors). Required dependencies keep the strict behavior — a failed or missing required dependency skips the dependent step. Canonical `{{...}}` templates that reference an optional step's missing output (e.g. `{{ingest_refs.attachments}}`) resolve to `None`/empty text per the substitution semantics above.

```yaml
implement:
 command_type: core.agent_turn
 foreach: parse_plan.chunks
 loop_var: chunk
 max_loop_iterations: 8
 command_data:
 agent_id: "app-builder.engineer"
 messages:
 - role: user
 content: |
 Chunk: {{chunk}}
 All previous chunk summaries: {{loop.previous_summaries}}
 dependencies: [parse_plan]
```

### Notes
- Core command names are canonical (`core.tool_execution`, `core.transform`, etc.).
- MCP tool steps store an envelope at `{{step.result}}`. Unwrap with `core.transform` `mcp_text`; Playwright `browser_evaluate` reports also need `playwright_result` before `json_parse`. See `docs/developer_onboarding/workflow-system.md` (YAML structure).
- Utility lookup also accepts unprefixed names where possible.
- Core registers no workflows of its own: every workflow is an `app` bundle's, and one that calls an MCP server names it in `depends_on`.
- A workflow declares discovery keywords (`browser`, `playwright`, `url`, …) so `core.tools_search` can surface the composed workflow instead of only the raw tools it calls. A browser workflow sets `conversation_scope: run` so each run gets its own browser; two parallel captures do not share the parent chat tab.
- `conversation_scope` on a workflow is `inherit` (caller) or `run` (one child for the execution; all steps share it). On a step it is `inherit` or `step` (a child per invocation).
- Workflow YAML may declare `presentation` metadata for agentic-loop fast-path:
 - `user_facing: true` and `requires_llm: false` allow streaming workflow output directly to the user.
 - `passthrough_field` names the final-step field to stream (defaults to `output_field`).
 - `response_wrap: json_fence` wraps string/JSON output in markdown fences when needed.
 - Applies whether the model calls `workflow_<id>` directly or dispatches it through
 `core.tool_call` after `core.tools_search`. Without the passthrough the whole result
 (every step's full output) goes back to the model, which for large workflows means an
 artifact the model then has to page back in to find the part worth showing.
