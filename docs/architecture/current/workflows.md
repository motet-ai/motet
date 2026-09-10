# Workflows

A workflow is a **declared DAG** of commands: steps, dependencies, skip/retry. Use it when the shape of the work is known in advance. When the next step depends on what the model just learned, use the agent loop instead.

Every step is a distributed command (`core.tool_execution`, `core.agent_loop`, `core.agent_turn`, another `workflow_execution`, …). There is no separate “tool step” vs “module step.”

```python
workflow = Workflow(
    workflow_id="lead_qualification",
    steps={
        "analyze_email": WorkflowStep(...),
        "check_crm": WorkflowStep(
            command_type="core.tool_execution",
            command_data={"tool_name": "my_crm.crm_query", ...},
            dependencies=["analyze_email"],
        ),
        "score_lead": WorkflowStep(
            command_type="core.agent_loop",
            command_data={"input": "Score this lead", ...},
            dependencies=["check_crm"],
        ),
    },
)
```

Independent steps run in parallel via `portal_run_many` when step waits park (nested portals on a command portal so step I/O awaits the Taskiq loop). `workflow_execution` and `resume_workflow` are `resumable=True`. Local compose and EC2 default `MOTET_WORKFLOW_SUSPEND_WAITS` on, so step `do` and parallel-level `join` run `suspend=True` — the worker slot is released for the child instead of parking. Set `0` or `off` to park. Domain suspend (`PAUSED` for handback, elicitation, confirmation, OAuth, operator) is unchanged and still completes the command; the continuation journal is cleared on that return. Context flows between steps. Workflows can nest. Isolated step conversations are allocated once so journal re-entry reuses the same ids.

`skip_condition` is `operator:path:literal` only — no numeric comparison. Emit a boolean on the previous step and branch on that.

## Runs

A **template** is the workflow. A **run** (`workflow_run_id`) is one execution. Runs may pause, resume, or cancel. Checkpoints persist mid-graph (`PAUSED`). A child that suspends (handback / wait) can return `status=suspended` without failing the parent.

From a command: `motet.workflows.list()`, `get(id)`, `run(id, context=...)`. Those delegate to `workflow_execution`.

A workflow step that needs a loop over a prompt uses `command_type="core.agent_loop"` (no registry agent, no turn hooks). Use `core.agent_turn` on a step only for a full chat turn. `conversation_scope` chooses the conversation commands run under: workflow `run` mints one child for the execution (every step shares it — `navigate_screenshot` so two parallel captures get two Playwright browsers while navigate then screenshot still share a tab); step `step` mints a child per invocation (or foreach item). Default `inherit` is the caller. A run payload that omits `conversation_scope` (`motet.workflows.run`, HTTP run) uses the registered workflow's value; `inherit` or `run` on the payload overrides. Parent/root pointers and cost rollup apply to those children. Deleting the parent conversation deletes them. A step with `conversation_scope: step` still mints its own child when the run is `run`.

## Model-visible name

The LLM sees `workflow_<id>` (underscore, no dots, no wire-format transform). `core.tool_call` can invoke that name. Internally the system strips the `workflow_` prefix to get the `workflow_id`.

Users can also author workflows into a durable catalog (builder + API). Tenant-scoped catalog rows are the live store.

## Paths

- Package: `motet/core/workflow/`
- Command: `core.workflow_execution`
- Helpers: `motet.workflows`
- Onboarding: `docs/developer_onboarding/11-workflow-system.md`, `17-building-workflows.md`
