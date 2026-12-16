# Add agents to your app

Ship the feature, not the infrastructure. Your product keeps its own pages and its own sign-in. Each of your users talks to a Motet agent as themselves, and you build none of what runs it.

```mermaid
sequenceDiagram
    participant U as Your user
    participant A as Your app
    participant S as Your sign-in
    participant M as Motet
    U->>A: opens the assistant
    A->>S: who is this?
    S-->>A: the user's token
    A->>M: a message, with that token
    M->>M: check the token against your keys
    M-->>A: the reply, as it is written
    A-->>U: draws it your way
```

Your backend is not in the path of a chat. Motet checks the token your sign-in already issues; it stores no session and mints nothing.

## What you can count on

- **You keep your own UI and your own sign-in.** The client library has no components and no styles, and any OpenID Connect sign-in works as it is.
- **Each of your users is a person to the agent**, with their own conversations, memory, files and connected accounts. Nothing of one user's reaches another.
- **You draw one message.** The client folds the stream into it: the text, what the agent is doing, the agents it started, what it is waiting on ([Draw a turn](./draw-a-turn.md)).

And with a limit you should know first:

- **You run nothing.** But an organization that has been quiet is asleep, and the first message waits a few seconds for it to wake. Its capacity is a setting on the organization; it does not grow by itself under load.
- **You can see what each user costs**, on the admin's Spend page. Your app cannot read it with a user's token, and all your users share one spending limit.
- **A user can delete their own conversations, files and memories from your app.** Erasing everything about a person is an admin's action, not a call your app can make for them.

## The path

| # | Page | What you have at the end |
|---|---|---|
| 1 | [Add an agent to your app](./add-an-agent-to-your-app.md) | Your sign-in connected and a reply streaming on your page |
| 2 | [Conversations, agents and what a turn asks](./conversations-agents-and-asks.md) | The person's conversations, an agent picker, files, and the cards a turn can raise |
| 3 | [Draw a turn](./draw-a-turn.md) | A reply that shows what the agent is doing, its sub-agents, and failures |
| 4 | [Errors and retries](./errors-and-retries.md) | Every failure your app can meet, and what to do about each |
| 5 | [Each user's data](./each-users-data.md) | What a user can see and remove, and what needs an admin |
| 6 | [The OpenAI-compatible endpoint](./openai-compatible-endpoint.md) | Whether the client you already have is enough |

## Reference

- [API Reference](./api-reference.md): every route
- [Streaming Responses](./streaming-responses.md): every event of a turn, for an app that reads the stream itself
- [Conversations](./conversations.md): how conversations are scoped and listed

Building the agent itself is a different job, often a different person's: [Build agents](./build-agents.md).
