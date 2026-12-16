# Put it in front of people

A published agent can be reached in four ways. They are not exclusive: the same agent, with the same record of what it did, sits behind all of them.

```mermaid
graph LR
    A((Your agent))
    C[Chat Explorer] --> A
    P[The API] --> A
    Y[Your own app] --> A
    S[A schedule or an event] --> A
```

| Where | Good for | People sign in with |
|---|---|---|
| Chat Explorer | Your colleagues, today, with nothing to build | Your organization's sign-in |
| The API | A script, a backend, another system | A person's token or a service account |
| Your own app | Your product's users, in your own UI | Your app's own sign-in |
| A schedule or an event | Work nobody asks for by hand | Nobody: it runs as the person or service that set it up |

## Chat Explorer

Motet's own chat. Anyone in your organization who may use the agent sees it in the list when they start a chat.

Two settings on the agent decide who that is ([Agent Loop](./agents-reference.md#configuring-agents-in-a-bundle-yaml)):

- `allowed_roles`: which roles may use it. The default is everyone signed in.
- `selectable`: whether it is offered when starting a chat. Turn it off for an agent only other agents call.

## The API

One call, naming the agent, with the reply streamed back:

```bash
curl -N -X POST $MOTET_API_URL/api/v1/chat \
  -H "Authorization: Bearer $MOTET_JWT_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"agent_id": "helpdesk.assistant", "messages": [{"role": "user", "content": "Hello"}], "stream": true}'
```

For anything that is not a person at a keyboard, an admin creates a service account and the caller sends its token the same way ([API Reference](./api-reference.md), [Streaming Responses](./streaming-responses.md)).

## Your own app

Your product keeps its own pages and its own sign-in, and each of your users talks to the agent as themselves, with their own conversations and memory. Two packages do the work: one that talks to the API and one with React hooks on it ([Add an agent to your app](./add-an-agent-to-your-app.md)).

## A schedule or an event

An agent does not need someone typing. A schedule runs a turn at a time you set; an event handler runs one when something happens, such as a webhook arriving ([Run work on a schedule](./scheduled-commands.md), [Events and event handlers](./sdk-events.md#event-handlers)).

## Before you widen who can use it

- **Its tools act as the person using it.** An integration a person has signed in to works as that person. Check what the agent can do with a colleague's access, not only yours.
- **Your organization's tool policy applies.** An admin can deny a tool or put an approval in front of it, for one agent or all ([Tool policy and approvals](./tool-policy-and-approvals.md#rules-and-approvals)).
- **Each turn is metered** against your organization's budget, whoever started it.
