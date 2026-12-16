# @motet/react

```bash
npm install @motet/client @motet/react
```

React hooks for putting Motet's agents in your own app. The package has no UI
library and no styles: it gives a component a conversation's messages, the
reply as it streams, and send, retry and stop, and the component draws them
however the app draws anything else. It is the code Motet's own apps run:
Manage's assistant is `useChat`, and Chat Explorer follows its many
conversations with `useLiveTurns`.

Everything that talks to the API is `@motet/client`, which this package
depends on. Import calls and types (`bearerAccess`, `turnErrorOf`,
`ChatMessage`, the approval and lockbox calls) from there. React 18 or newer.

## A chat in a component

```tsx
import { useMemo, useState } from "react";
import { bearerAccess, turnErrorOf } from "@motet/client";
import { MotetProvider, useChat } from "@motet/react";

export function App({ session }: { session: { idToken(): Promise<string> } }) {
  // Your app signed the person in; Motet trusts your identity provider's token.
  const access = useMemo(
    () => bearerAccess({ baseUrl: "https://motet.example.com", organization: "acme", getToken: () => session.idToken() }),
    [session],
  );
  return (
    <MotetProvider access={access}>
      <Chat conversationId={conversationIdForThisPerson()} />
    </MotetProvider>
  );
}

function Chat({ conversationId }: { conversationId: string }) {
  const [draft, setDraft] = useState("");
  const { messages, busy, send, stop, retry } = useChat({
    conversationId,
    agentId: "support.helpdesk",
    resume: true,                 // show the stored conversation when the component opens
  });
  return (
    <>
      {messages.map((message, index) => (
        <p key={index} className={message.role}>
          {message.content}
          {turnErrorOf(message) && <button onClick={() => retry()}>Try again</button>}
        </p>
      ))}
      <input value={draft} onChange={(event) => setDraft(event.target.value)} />
      {busy
        ? <button onClick={stop}>Stop</button>
        : <button onClick={() => { send(draft); setDraft(""); }}>Send</button>}
    </>
  );
}
```

## `MotetProvider`

`<MotetProvider access={access}>` gives the hooks below it how requests reach
the API and one turn runner for the whole tree. A reply keeps streaming while
the component that started it is unmounted, and is there when it mounts
again; several conversations stream at once.

- `access` is what every `@motet/client` call takes first: an object
  (`{ headers, baseUrl?, fetch? }`), `bearerAccess(...)`, or a function asked
  before each request. Keep it the same object between renders (`useMemo`):
  a new one makes a new turn runner, and running replies stay with the old.
- `turns` is optional: a `ChatTurns` the app made itself, to pass its own
  registry or to log reattaches.

`useMotet()` returns `{ access, turns }` in any component below the provider,
for the client's other calls:

```tsx
const { access } = useMotet();
const agents = await listAgents(access);
```

## `useChat(options)`

| Option | |
|---|---|
| `conversationId` | The conversation. Yours to choose (a UUID is fine) and to keep, so the person can come back to it. A new id is a new, empty conversation. |
| `agentId` | The agent, by qualified id. The organization's default agent when not given. |
| `surfaceId` | The surface the app talks on, when the organization limits agents by surface. |
| `overrides` | Model choice and limits for the turns. |
| `context` | Per-turn options (`mode`, `page_context`). A function is asked when a message is sent. |
| `resume` | Read the stored conversation when the component opens. |
| `initialMessages` | Messages the view starts from, when the app has them already. |
| `sendTranscript` | Send the messages so far with each new one. Only for an agent whose turns do not read the stored conversation (one with no context-prepare step); for any other agent Motet's copy is the history and a client's earlier messages are dropped. |

`agentId`, `surfaceId`, `overrides` and `context` are read when a message is
sent, so changing them restarts nothing.

It returns:

| | |
|---|---|
| `messages` | The conversation, oldest first: `{ role, content, status, meta }`. The last one is the reply while it streams (`status` is `"loading"` until the first text, `"updating"` while it grows, then `"success"` or `"error"`). `meta` carries the reply's steps, tool calls, sources and cost, an MCP server's questions (`serverQuestions`) and an account the turn needs (`auth_required`). |
| `busy` | A turn is running. `send` does nothing while it is. |
| `send(text, { attachments? })` | Sends the person's message. Only the new message travels (unless `sendTranscript`): Motet holds the conversation. Resolves when the turn ends: `"ended"`, `"aborted"` or `"lost"`, or `null` when nothing was sent. |
| `retry()` | Sends the last message of the person again, after a failed or stopped reply. |
| `stop()` | The Stop button: cancels the turn on the server. |
| `loadError` | Why the stored conversation could not be read (`resume`), else `null`. A conversation that does not exist yet is not an error. |

A turn that fails does not throw: its reply has `status: "error"` and
`turnErrorOf(message)` gives the message to show, whether trying again may
work and how long to wait.

## `useConversations(options?)`

The person's conversations for a list component:

```tsx
const { conversations, loading, error, reload, rename, remove } = useConversations({ agentId });
```

Motet lists one agent's conversations at a time: `agentId` names the agent,
and without it the list is the default agent's. An app with an agent picker
passes the chosen agent, so the list follows it. `surfaceId` keeps the
conversations on one surface.

`conversations` are the rows in the API's order; `error` is why they could not
be read, else `null`; `signedOut` is true when Motet answered that nobody is
signed in. `rename(id, title)` and `remove(id, { deleteFiles? })` change the
list once Motet has answered, and throw `MotetApiError` when it refuses.
Motet makes a conversation on its first turn, so call `reload()` when a turn
of a new conversation ends. `agentId` and `surfaceId` narrow the list.

## Following several conversations

`useLiveTurns(turns.liveTurns)` re-renders as any conversation's turn
changes and returns the ids with a turn in flight (`inFlightIds`), whether
one is answering (`isBusy(id)`) and its live reply (`get(id)`): what a
conversation list needs to show which chats are answering.
`useThrottle(value, intervalMs, resetKey?)` holds a fast-changing value to one
update per interval, for a transcript that re-renders on every token.

## What it does not have

Not built: components (a message list, a composer, the cards for an approval,
a server's question or an account the turn needs). The calls behind each card
are in `@motet/client` ("What a turn asks the person" in its README), as are
the account card's decisions and wording (`cardPlan`, `cardBody`); the app
draws them.

Not built: a hook for attachments that follows an upload while Motet prepares
it. `uploadFile` in `@motet/client` uploads; Chat Explorer's own hook tracks
the preparation for its Ant Design file cards.

## Development

```bash
npm test          # node's test runner through tsx; renders with react-dom/server
npm run typecheck
npm run pack      # packs @motet/client first, then writes build/package
```

## License

Apache License, Version 2.0. See [LICENSE](LICENSE).
