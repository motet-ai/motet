# Draw a turn

A reply is more than text. While it streams, the message also says what the agent is doing, which tools it has called, which other agents it started, and whether it failed. This page maps each of those to where it is on the message `useChat` and `ChatSession` give you.

```mermaid
graph LR
    M[message]
    M --> C[content: the reply's text]
    M --> S[status: loading, updating, success, error]
    M --> X[meta]
    X --> A[agentStreams: one entry per agent<br/>its steps, tools and cost]
    X --> P[spawn_children: agents it started]
    X --> Q[what it needs from the person]
    X --> E[error: why it failed]
```

You never read the stream yourself. The client folds every event into the last message, and your component draws that message again each time it changes.

## The message

| Field | What it is | Draw it as |
|---|---|---|
| `content` | The reply's text so far, complete at the end | The reply |
| `status` | `loading` before the first event, `updating` while it streams, `success` or `error` at the end | A spinner, a caret, nothing, a notice |
| `meta.agentStreams` | One entry per agent that took part, keyed by the agent's id | "What it is doing", under each agent |
| `meta.spawn_children` | The agents this one started, each with a title, a preview and a cost | A card per child, which opens that child's conversation |
| `meta.error` | Why the turn failed; read it with `turnErrorOf(message)` | A notice, not part of the reply |
| `media` | Images the agent made | Images under the reply |
| `citations` | The places in the person's files the agent read | Links under the reply |

## What the agent is doing

Each entry of `meta.agentStreams` is that agent's part of the turn:

| On the entry | What it is |
|---|---|
| `activities` | Rows for steps that are not tool calls, such as a model call. Each has a `label` in plain words, a `status` (`running`, `done`, `failed`), and when known a `detail`, the `model` and a `durationMs`. A row is replaced in place as it moves from running to done |
| `toolExecutions` | One row per tool call: its `label` in plain words, `status`, `durationMs`, a `preview` of the result, the `error` if it failed, and `output` as it prints for a command that runs for a while |
| `thinkingText` | The model's reasoning summary, when thinking is on |
| `costUsd` | What this agent's part has cost so far; absent when a model has no price |

You do not have to format these yourself. `formatActivityLine` words one activity row, and `stepsFromAgentStreamSlice` groups an agent's tool calls into numbered steps, each a list of lines ready to print:

```tsx
import { formatActivityLine, formatCostUsd, retryAfterHint, stepsFromAgentStreamSlice, turnErrorOf } from "@motet/client";
import type { AgentStreamSlice, ChatMessage } from "@motet/client";

export function Reply({ message, onRetry }: { message: ChatMessage; onRetry: () => void }) {
  const streams = (message.meta?.agentStreams ?? {}) as Record<string, AgentStreamSlice>;
  const failed = turnErrorOf(message);
  return (
    <article>
      {Object.entries(streams).map(([agentId, slice]) => (
        <section key={agentId}>
          <h4>{agentId}</h4>
          {(slice.activities ?? []).map((row) => (
            <div key={row.activityId}>
              {formatActivityLine(row.label, row.status, { detail: row.detail, durationMs: row.durationMs, error: row.error })}
            </div>
          ))}
          {stepsFromAgentStreamSlice(slice).map(({ step, lines }) => (
            <details key={step}>
              <summary>Step {step}</summary>
              {lines.map((line, index) => (
                <div key={index}>
                  {line.text}
                  {line.output && <pre>{line.output}</pre>}
                </div>
              ))}
            </details>
          ))}
          <small>{formatCostUsd(slice.costUsd)}</small>
        </section>
      ))}
      <p>{message.content}</p>
      {failed && (
        <p role="alert">
          {failed.message} {retryAfterHint(failed)}
          {failed.retryable && <button onClick={onRetry}>Try again</button>}
        </p>
      )}
    </article>
  );
}
```

## More than one agent

When an agent hands work to others, each takes part under its own id in `meta.agentStreams`, and its text arrives there as `contentText`. `assistantTurnSlices(message.meta, agents, agentId)` gives them in display order, with each agent's name and which one is the main reply.

An agent started to work alone (a sub-agent) has a conversation of its own. It appears in `meta.spawn_children` with its `child_conversation_id`, a `title`, a `preview` of what it wrote and its `cost_usd`. Draw a card, and open that conversation when the person clicks it.

## When it needs the person

Three things can arrive on `meta` that the person has to act on: an approval, a question from a tool server (`meta.serverQuestions`), and a sign-in to a service (`meta.auth_required`). [Conversations, agents and what a turn asks](./conversations-agents-and-asks.md#what-a-turn-can-ask-the-person) has the call for each.

## When it fails or has to wait

A failed turn does not throw. Its message has `status: "error"`, keeps whatever text had streamed, and carries the reason:

```typescript
const failed = turnErrorOf(message);
// failed.code, failed.message, failed.retryable, failed.retryAfterSeconds
```

Show `failed.message` as it is: it is written for the person. Two cases are worth drawing on purpose:

- **The organization was asleep** (`code: "tenant_waking"`). The first message after a quiet spell wakes its seats. `retryable` is true and `retryAfterSeconds` says how long; show "Starting up" and send the message again after the wait instead of showing an error.
- **The connection dropped** (`code: "stream_lost"`). The turn is still running. Offer a reload of the conversation, never a retry, which would start a second turn.

[Errors and retries](./errors-and-retries.md) has every code.

## After a reload

A conversation read back with `resume` (or `session.load()`) gives the same messages with the same `meta`, so the component above draws a stored turn as it drew the live one. A stored agent entry carries `toolSummaries` and `modelCalls` in place of the live rows; `stepsFromAgentStreamSlice` reads either.

## Reading the stream yourself

An app that cannot use the client reads the events directly. [Chat stream reference](./chat-stream-reference.md) lists every event and its fields; the client's reducer, `reduceChatEvent`, is the reference for how they fold into a message.
