# When a workflow pauses

For the builder whose workflow has to stop and wait: for a person's answer, for an approval, for a tool only the client can run. A paused run holds no worker. This page says what pauses a run, how it continues, and what happens when the workflow that paused was called by another.

```mermaid
sequenceDiagram
  participant Client
  participant Parent as Parent run
  participant Child as Child run

  Parent->>Child: a step runs another workflow
  Child-->>Parent: paused
  Parent-->>Client: paused, with what the child is waiting for

  Client->>Parent: resume
  Note over Parent,Child: The child is resumed first
  Parent->>Child: resume, with the client's answer
  alt the child finishes
    Child-->>Parent: completed
    Parent->>Parent: carry on from the waiting step
  else the child pauses again
    Child-->>Parent: paused again
    Parent-->>Client: still paused on the child
  end
```

The picture is the nested case, the one with the most to follow. A workflow with no child pauses and resumes the same way, without the middle column.

## What a run is

A workflow is the template: steps and their dependencies. A run is one execution of it, with an id of its own, `workflow_run_id`. A run can pause partway through its steps and continue later.

## What pauses a run

| What | How the step asks for it | Resume with |
|---|---|---|
| A tool the client runs | `ownership: handback`, naming the client's tool | `kind=handback_tools` and the tool's results |
| A question for a person | `type: elicitation`, with a `prompt` and a JSON `schema` for the answer | `kind=elicitation` and `answers` |
| An approval before Motet runs a tool | `requires_confirmation: true` | `kind=confirmation` and a `decision` |
| A sign-in a tool needs (OAuth) | No step field | `kind=oauth` |
| An operator | `POST /api/v1/workflows/runs/{workflow_run_id}/pause`, or `motet workflows runs pause <id>` | `kind=operator` |

A question's `prompt` may name the run's values (`"Which colour for {{topic}}?"`). A later step reads the answer under the question step's id and `answers`:

```yaml
ask:
  type: elicitation
  prompt: "Which colour for {{topic}}?"
  schema:
    type: object
    properties:
      colour: {type: string}
    required: [colour]
shout:
  command_type: core.transform
  dependencies: [ask]
  command_data:
    input: "{{ask.answers.colour}}"
    operations:
      - type: upper
        output_key: colour
```

An operator's pause freezes the run at the next boundary between steps. Steps already running finish first. Pausing a run that is already paused succeeds and changes nothing.

## How a run continues

Resume it with `POST /api/v1/workflows/runs/{workflow_run_id}/resume`, or from a terminal:

```bash
motet workflows runs list                                   # your paused runs
motet workflows runs get <workflow_run_id>                  # what one is waiting for
motet workflows runs resume <workflow_run_id> --kind operator
```

When the workflow was called by an agent's turn, a handed-back tool reaches the client as an ordinary tool call, and the turn continues when the client answers it.

## A workflow that calls another

A step whose command is `core.workflow_execution` starts a child run. Nested runs are a stack, each with its own place in its own steps. A workflow may call itself: the same workflow, a new run.

When the child pauses, the parent pauses too. The parent records which child it waits on and which of its steps is waiting, and passes up what the child is waiting for so a client can see it. The child still owns the question.

| You resume | What happens |
|---|---|
| The parent, while it waits on a child | The child is resumed first, then the parent continues in the same command |
| The child | That run continues. When it completes, a parent waiting on it continues by itself |

## Cancelling

`POST /api/v1/workflows/runs/{workflow_run_id}/cancel`, or `motet workflows runs cancel <id>`, abandons a run. A paused run is cancelled at once, and a running one stops at the next boundary between steps. You cancel your own runs; an organization's admin can cancel or pause anyone's, and cannot resume one that is not theirs. Cancelling a parent cancels its child, and cancelling a child cancels a parent that waits on it.

## The limits

- A question for a person and an approval are not shown in a chat or through the OpenAI-compatible API. A run that pauses for one is resumed through the runs API or the CLI.
- Pause and cancel wait for running steps to finish. Neither interrupts a step.
- Workflows nest five deep unless the workflow sets `max_nesting_depth`.
- A step that runs another workflow cannot also loop with `foreach` or `until`.

## Where to go next

- [Build a workflow](./building-workflows.md): write the steps and run them.
- [Workflows reference](./workflow-system.md#steps-that-pause): the step fields that pause, and the table of run routes and commands.
- [What a turn can ask the person](./conversations-agents-and-asks.md#what-a-turn-can-ask-the-person): what an agent's own turn can ask a person in your app.
