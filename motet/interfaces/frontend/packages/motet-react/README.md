# @motet/react

```bash
npm install @motet/client @motet/react
```

React hooks for putting Motet's agents in your own app. The package has no UI
library and no styles: it gives a component a conversation's messages, the
reply as it streams, and send, enqueue, retry and stop, and the component draws them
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
      <button onClick={() => { send(draft); setDraft(""); }}>Send</button>
      {busy && <button onClick={stop}>Stop</button>}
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
| `busy` | A turn is running. |
| `send(text, { attachments? })` | Sends the person's message. Only the new message travels (unless `sendTranscript`): Motet holds the conversation. Resolves when the turn ends: `"ended"`, `"aborted"` or `"lost"`, or `null` when nothing was sent. While a turn runs the message joins it (`"joined"`): the agent reads it before its next step, and `messages` shows it where the agent read it. |
| `enqueue(text, { attachments? })` | Keeps the message for a turn of its own after the running one (`"queued"`). With no turn running it is sent. |
| `queue` | The waiting messages (`messages`) and why they wait for the person (`held`: the last turn was stopped, failed or hit a limit), else `null`. |
| `editQueued(id, text)`, `removeQueued(id)`, `sendQueued(id)` | Change, delete or send a queued message now, until its turn starts. |
| `sendError` | Why the last message sent while a turn ran, or the last change to the queue, was refused, else `null`. |
| `retry()` | Sends the last message of the person again, after a failed or stopped reply. |
| `stop()` | The Stop button: cancels the turn on the server. |
| `load()` | Read the stored conversation again. |
| `followResumed(taskId)` | Show the turn an approval resumed, continuing the reply it paused in; `false` when it cannot be (`load()` then). `useApprovals` calls it. |
| `startedFrom`, `started` | The conversation this one was started from, and the new chats its cards created (`offer_id`, `conversation_id`), as `resume` or `load()` read them. |
| `loadError` | Why the stored conversation could not be read (`resume`), else `null`. A conversation that does not exist yet is not an error. |

A turn that fails does not throw: its reply has `status: "error"` and
`turnErrorOf(message)` gives the message to show, whether trying again may
work and how long to wait.

## `useApprovals(options)`

What waits for the person's approval in a conversation: a tool that asks them
before each call, a command on their device, or a tool their organization's
approvers must allow.

```tsx
import { approvalLine } from "@motet/client";
import { useApprovals, useChat } from "@motet/react";

const chat = useChat({ conversationId, resume: true });
const { approvals, decide } = useApprovals({
  conversationId,
  busy: chat.busy,                 // a turn that ends is looked at
  turnKey: chat.messages.length,   // so is a chat that changed
  follow: chat.followResumed,      // show the rest of the turn after a decision
  reload: () => void chat.load(),  // for a turn that cannot be followed
});

approvals.map(({ approval, decision }) => (
  <div key={approval.approval_id}>
    <p>{approvalLine(approval)}</p>
    {decision?.calls.map((call) => <h4>{call.summary?.title ?? call.tool}</h4>)}
    {decision && <button disabled={!decision.loaded || decision.deciding}
      onClick={() => void decide(approval.approval_id, "approve")}>Approve</button>}
  </div>
));
```

`decision` is set while the person is the one to decide: `calls` (each with a
`summary` to show first and its `fields`), `commands` on their device,
`loaded`, `deciding` and `error`. `decide(id, "approve" | "reject", { remember,
note })` resolves `false` when it did not go through. A decided request stays
until the resumed turn has been shown.

Without a `MotetProvider`, pass `access`. An app that holds Motet's records
feed open passes `live` and calls `refresh()` on an `approvals` change, and
reloads when a run of one of `awaitedTasks` changes. Without it the hook polls.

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
a server's question, a new chat or an account the turn needs). `useApprovals`
keeps what an approval card shows. The calls behind the other cards are in
`@motet/client` ("What a turn asks the person" in its README), as are the
account card's decisions and wording (`cardPlan`, `cardBody`); the app draws
them.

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
