# See what your agent did

Every turn leaves its steps, its timing and its cost behind. This is where to find them, from the quickest look to the closest.

![Chat Explorer, with a turn's steps in the Activity panel on the right and the turn's cost under the reply](../images/chat-explorer.png)

*Chat Explorer: the turn's steps on the right, its cost under the reply.*

## In the chat

Open the **Activity** panel on the right of Chat Explorer. It lists the turn's steps as they happen: each model call, each tool the agent called, each agent it started, under the agent that did it. The turn's cost is under the reply.

This is the place to start. Most "why did it do that?" questions are answered by the order of the steps.

## From the terminal

```bash
motet audit tasks --started-by core.agent_turn    # recent turns, one row each
motet audit task task-123                         # one turn's steps, in order
motet cost conversation conv-abc                  # what a conversation has cost
```

A task is one turn and everything it started. `audit task` lists each step with what it acted on by name (the tool, the workflow, the model and provider actually used), how long it took, and whether it failed. It shows names and timing, never what was sent or returned.

## In Manage

**Activity › Runs** lists the same turns for the whole organization, and **Task Flow** draws one as a graph: each step with its timing and its error if it had one. A turn still running can be cancelled from here.

You see your own turns. An admin of your organization sees the organization's.

## What your own code printed

When a step is a tool or command you wrote, what it printed is kept with the step that was running:

```bash
motet logs --since 30m --source bundle
motet logs --command 5f0c1a2b-... --follow
```

The same lines are in Manage under **Activity › Logs**. They cover your bundle's output and tracebacks, an MCP server's errors, the commands a workspace ran, and any connection the platform refused. Lines arrive within about a minute and are kept for 14 days, unless Motet has set another period for your organization.

## What was said, not only what ran

The record above holds what ran, not the words. What an agent sent and received is kept only if your organization turns that on, and reading another person's is an admin's action that leaves a record ([What agents did](./what-agents-did.md#what-was-said-the-action-record-and-its-reviewers)).

## When a turn goes wrong

| What you see | Look at |
|---|---|
| The agent picked the wrong tool, or none | The Activity panel: which tools it found and called. Then the tool's description, which is what the model chose from |
| A tool failed | `motet audit task` for the step's error, then `motet logs --command` for what your code printed |
| The turn stopped early | The turn's last step: a turn ends when its budget of rounds, model calls or cost is spent ([Agent Loop](./agent-loop.md#turn-budgets-and-continue)) |
| It was slow | Task Flow: the step that took the time |
| It cost too much | `motet cost conversation`, then the model in the agent's settings and the number of rounds it took |

[Observability & Debugging](./observability-debugging.md) has every command and API route.

## The limits

- **Nothing tells you a turn failed.** The record is there when you look.
- **The words of a turn are not kept** unless your organization turned the action record on, and turning it on does not bring back earlier turns.
- **Logs are kept for 14 days by default.** Copy out what you need to keep longer.
