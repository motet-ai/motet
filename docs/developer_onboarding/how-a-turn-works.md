# How a turn works

A turn is one message to an agent and everything it does to answer. This is the path it takes.

```mermaid
sequenceDiagram
    participant P as Person or app
    participant API as Motet API
    participant A as Agent, in your organization's seat
    participant M as Model
    participant T as Tools
    P->>API: a message, with who is asking
    API->>A: start the turn
    A->>A: gather instructions, history, memory
    loop until the agent has an answer
        A->>M: the conversation so far
        M-->>A: text, or a request to use tools
        A->>T: run the tools
        T-->>A: what they returned
    end
    A-->>P: the reply, streamed as it is written
    A->>API: the record: what ran and what it cost
```

## 1. A message arrives, with who is asking

Every request carries the person, their organization and the project they are working in. Those come from the sign-in, never from what the caller types, and they travel with everything the turn does.

If the organization has been quiet, its seats are asleep. The first request wakes them, and the API answers `tenant_waking` with a time to retry.

## 2. The turn gathers what the model needs

- The agent's instructions and settings.
- The conversation so far. Motet keeps the history and fits it into the model's context; you do not manage it.
- What memory holds for this person and project: their standing instructions, and the facts that match the message ([Memory](./memory-management.md#what-a-turn-sees)).

## 3. The model answers, or asks for tools

The agent sends the conversation to its model. The model either writes the reply or asks to use tools. To find a tool it searches the catalog; it does not carry every tool in every request.

## 4. Tools run, each as its own recorded step

Each tool call is a command: it has an input, a timeout and a record of its own. Before it runs, your organization's tool policy is checked. A tool can be allowed, denied, or held until a person approves it, in which case the turn waits ([Tool policy and approvals](./tool-policy-and-approvals.md#rules-and-approvals)).

A tool may be a built-in, one you wrote, an MCP server, a workflow, or another agent.

## 5. The loop repeats until there is an answer

The results go back to the model, which answers or asks for more. A turn has a fixed budget of rounds and model calls. When it is spent, the turn ends and says so; it is not quietly extended ([Agent Loop](./agent-loop.md#turn-budgets-and-continue)).

## 6. The reply streams as it is written

The person sees text as the model writes it, along with what the agent is doing: which tools it called, which agents it started. An app reads the same stream ([Streaming Responses](./streaming-responses.md)).

## 7. What is left afterwards

- The conversation, with the new turn.
- A record of every step the turn ran, and what the turn cost.
- New memory: after the reply has streamed, Motet reads what the person said and keeps what is worth remembering. This never delays the reply.

## Where to go next

- [Agent Loop](./agent-loop.md): the same path in full; every setting is in the [Agents reference](./agents-reference.md)
- [What an agent has on day one](./what-an-agent-has.md): the tools a turn can reach
