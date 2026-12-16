# Build a workflow

For the builder with a job of several steps that should run the same way every time: review a draft four ways, combine the notes, revise. This page shows how to write the steps as a file in your bundle, run it from a command, let an agent call it, and register one without a bundle. Every field is in the [Workflows reference](./workflow-system.md).

Use a workflow when the steps are fixed and you want them declared, found by agents and reused. When the next step depends on logic you would rather write in code, [compose commands](./command-composition-patterns.md) instead.

## Write the steps

A workflow is one YAML file in the `workflows/` directory of an `app` bundle. An `app` bundle has no code, so the commands its steps run are core commands or those of a `tools` bundle with the same namespace. This one is cut down from `content_review.yaml` in the `content-review` example:

```yaml
# workflows/content_review.yaml
workflow_id: content_review
name: Content Review
description: >
  Review content for grammar and tone, then combine the feedback
  into one report. Use for "review this draft" or "proofread this".
required_inputs: [content]
input_parameters:
  content:
    type: string
    description: The content to review.
  audience:
    type: string
    description: Who the content is for.
    default: general

steps:
  review_grammar:
    name: Check grammar and spelling
    command_type: content-review.review_grammar
    command_data:
      content: "{{content}}"

  review_tone:
    name: Check tone for the audience
    command_type: content-review.review_tone
    command_data:
      content: "{{content}}"
      audience: "{{audience}}"

  synthesize_feedback:
    name: Combine the reviews
    command_type: content-review.synthesize_feedback
    command_data:
      content: "{{content}}"
      grammar: "{{review_grammar}}"
      tone: "{{review_tone}}"
    dependencies: [review_grammar, review_tone]
```

What to notice:

- **Each step is a command**: one of your `tools` bundle's, as here, or a core one such as `core.tool_execution` or `core.agent_turn`.
- **`dependencies` sets the order.** The two reviews depend on nothing, so they run at the same time. `synthesize_feedback` waits for both.
- **`{{content}}` is an input** and `{{review_grammar}}` is that step's result. `{{step.field}}` takes one field of it. A placeholder has no spaces inside its braces: `{{ content }}` is left as written.
- **The id gains the bundle's namespace** when the bundle is deployed: `content-review.content_review`.

## Run it

From a command in the product's `tools` bundle, which names the `app` bundle in `depends_on`:

```python
from motet_sdk import BaseCommandData, MotetContext, motet

class ReviewDraftData(BaseCommandData):
    content: str
    audience: str = "general"

@motet.command()
def review_draft(data: ReviewDraftData, motet: MotetContext) -> dict:
    """Run the review workflow on one draft."""
    return motet.workflows.run(
        "content-review.content_review",
        context={"content": data.content, "audience": data.audience},
    )
```

`motet.workflows.start` starts a run without waiting, and `status` and `cancel` take the run id it returns. To run a workflow of another product, name its id under `workflows` in your manifest's [permissions](./sdk-permissions-and-credentials.md).

An agent can run it too. A workflow is offered to the model as a tool named `workflow_<id>`, with `required_inputs` and `input_parameters` as its arguments, so write the `description` for the model: say when to use it.

## Skip a step, or fall back

```yaml
  revise_content:
    name: Revise the draft
    command_type: content-review.revise_content
    command_data:
      original_content: "{{content}}"
      feedback_report: "{{synthesize_feedback.report}}"
    dependencies: [synthesize_feedback]
    skip_condition: "if_empty:synthesize_feedback.report"
    step_retry_attempts: 2
    fallback_step_id: keep_original
```

`skip_condition` skips the step when it holds. `step_retry_attempts` tries a failed step again, and `fallback_step_id` names the step to run if it still fails. `continue_on_failure: true` lets the rest of the workflow go on without it; without it, a failed step skips the steps that need it and fails the run ([When a step fails](./workflow-system.md#when-a-step-fails)). The reference lists the [conditions](./workflow-system.md#conditions).

## Repeat a step

`foreach` runs a step once for each item of a list an earlier step produced. `until` repeats a step until a condition holds: fix the tests, run them, stop when they pass or after three attempts. Both are in the reference under [Loops](./workflow-system.md#loops).

## Pause for a person

A step can stop the run until a person answers a question or approves a tool call, or until the client runs a tool of its own. The run gives up its worker while it waits. [When a workflow pauses](./when-a-workflow-pauses.md) explains how it continues.

## Runtime register via API or CLI

You can register a workflow without a bundle: a YAML file, yours alone until you share it. Its steps are limited to tool executions, transforms and other workflows, so a file whose steps call a bundle's commands is refused (`command_not_allowed`). This one reads a web page and returns its text:

```yaml
# my_workflow.yaml
workflow_id: my_workflow
name: Read a page
description: Fetch a web page and return its text
required_inputs: ["url"]
input_parameters:
  url:
    type: string
    description: The page to read
steps:
  fetch:
    command_type: core.tool_execution
    command_data:
      tool_name: core.http_get
      parameters:
        url: "{{url}}"
  text:
    command_type: core.transform
    dependencies: ["fetch"]
    command_data:
      input: "{{fetch.result}}"
      operations:
        - type: mcp_text
          output_key: text
```

```bash
motet workflows validate --yaml-file my_workflow.yaml      # checks it; changes nothing
motet workflows register --yaml-file my_workflow.yaml      # becomes user.<handle>.my_workflow
motet workflows share user.k3x9q2a1.my_workflow            # everyone in the project can run it
motet workflows export user.k3x9q2a1.my_workflow           # bundle-shaped YAML, to move it into a bundle
motet workflows unregister user.k3x9q2a1.my_workflow
```

The handle in the id is yours, and `register` prints it. Call the workflow like any other: in a chat, or with `motet.workflows.run` and the full `user.*` id. From a terminal, run it as the workflow command, with its inputs in `context`:

```bash
motet command run core.workflow_execution --json \
  --data '{"workflow_id": "user.k3x9q2a1.my_workflow", "context": {"url": "https://example.com"}}'
```

`motet workflows share <id> --stop` stops sharing, and the project's Workflow sharing setting decides who may share.

The same steps over the API are `POST /api/v1/workflows/validate` and `/register`. An agent can do them for a person with the `core.workflow_builder` tool; registering and sharing wait for the person's yes. The rules are in the reference under [Runtime-authored workflows](./workflow-system.md#runtime-authored-workflows-user).

## The limits

- Bundle code cannot build a workflow in Python. Workflows are YAML files in an `app` bundle, and a `tools` bundle's code runs them.
- A workflow registered without a bundle has at most 50 steps, and no step of it can be an agent turn or a bundle's command.
- A loop stops after 20 iterations unless the step sets `max_loop_iterations`.
- Workflows nest five deep unless the workflow sets `max_nesting_depth`, and a nested workflow cannot be the body of a loop.
- A step's result from an MCP tool is an envelope, not the tool's JSON. Unwrap it with a [`core.transform` step](./workflow-system.md#mcp-tool-results-and-coretransform).

## Where to go next

- [Workflows reference](./workflow-system.md): every field, placeholder, condition and call.
- [When a workflow pauses](./when-a-workflow-pauses.md): questions, approvals, and workflows that call workflows.
- [Run work on a schedule](./scheduled-commands.md): run a workflow at a time, as `core.workflow_execution`.
- [Example bundles](./example-bundles.md#content-review--multi-perspective-review-command-composition): `content-review`, with this workflow in full beside the same job written as commands.
