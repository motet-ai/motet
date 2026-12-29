# Add an agent to your app

Put a Motet agent in your own product. Your app keeps its own sign-in and its own pages; each of your users talks to the agent as themselves, with their own conversations, memory, files and connected accounts. Two packages carry the work:

- **`@motet/client`** talks to the API: a chat turn as a stream, conversations, the things a turn can ask the person, and the agents they can talk to. It has no UI framework and runs in a browser or in Node 20 or newer.
- **`@motet/react`** is React hooks on the client (`useChat`), with no UI library and no styles. Your components draw the chat however your app draws anything else.

They are the code Motet's own apps run: Chat Explorer and Manage call the same functions.

A complete sample is in the repository at `motet/interfaces/frontend/examples/app-on-motet/` ([The sample app](#the-sample-app)).

## How it fits together

[Agents in your app](./agents-in-your-app.md) draws it: your user, your app, your sign-in and Motet.

Your sign-in issues the token it already issues. Motet verifies it with your public keys; it mints nothing and stores no session, and your backend is not in the path of a chat.

## 1. Add your sign-in to the organization

An admin of your organization adds your sign-in as an **identity provider**: where its tokens come from, the one project your users work in, the surfaces they chat on, and the browser origins your app runs on.

```bash
motet identity-providers add portal \
  --issuer https://login.acme.example \
  --audience acme-portal \
  --project support \
  --surface partner_portal \
  --origin https://portal.acme.example \
  --daily-limit-usd 50
```

The same form is in Manage, on **Organization › App sign-ins** (**Add sign-in**).

![App sign-ins in Manage: each sign-in with its issuer, the project, surfaces and origins its people use, its keys and spend limits, and People, Edit and Disable on its row](../images/manage-app-sign-ins.png)

Auth0, Clerk, Firebase, Cognito and any other OpenID Connect sign-in work as they are: the key endpoint is read from the issuer. An app with no identity provider of its own signs a short token per user on its backend and adds the public key instead (`--public-key-file`); the sample app does this. The token rules, every field and how to stop access are in [Your application's own sign-in](./authentication.md#your-applications-own-sign-in).

Each of your users becomes a person of the organization the first time they call, with the role `limited`:

- They chat on the provider's surfaces, in its project, with the agents allowed there, and reach their own conversations, files, memory, approvals, connected accounts and workspaces.
- They run no tool, command or workflow directly, choose no model, and read none of the organization's lists. Those answer `403` `access_denied`.
- Everyone your sign-in signs in has the same access. The daily and monthly limits on the provider cap what they spend together.

## 2. Install and say how requests reach Motet

```bash
npm install @motet/client @motet/react
```

`@motet/react` needs React 18 or 19. An app without React installs `@motet/client` alone. Both are licensed under Apache 2.0.

Every call takes an **access** first: the API's address, your organization, and the user's token.

```typescript
import { bearerAccess } from "@motet/client";

const access = bearerAccess({
  baseUrl: process.env.MOTET_API_URL,   // where your organization's Motet API is
  organization: "acme",                 // your sign-in's token names no organization, so the request does
  getToken: () => session.idToken(),    // asked before each request
});
```

`getToken` is asked before every request, and again when a dropped stream reattaches, so return a token with life left in it: renew it in `getToken` a minute before it expires and a long chat never sends an expired one. Prefer your sign-in's ID token to an access token that is also valid at your own API.

A page on one of the provider's origins calls the API directly; a call from your backend carries no `Origin` and passes. A page on any other origin is refused.

## 3. A chat

```tsx
import { useMemo, useState } from "react";
import { bearerAccess, turnErrorOf } from "@motet/client";
import { MotetProvider, useChat } from "@motet/react";

type Props = { session: { idToken(): Promise<string> }; conversationId: string };

export function Assistant({ session, conversationId }: Props) {
  const access = useMemo(
    () => bearerAccess({ baseUrl: import.meta.env.VITE_MOTET_API_URL, organization: "acme", getToken: () => session.idToken() }),
    [session],
  );
  return (
    <MotetProvider access={access}>
      <Chat conversationId={conversationId} />
    </MotetProvider>
  );
}

function Chat({ conversationId }: { conversationId: string }) {
  const [draft, setDraft] = useState("");
  const { messages, busy, send, stop, retry } = useChat({ conversationId, resume: true });
  return (
    <>
      {messages.map((message, index) => (
        <p key={index} className={message.role}>
          {message.content}
          {turnErrorOf(message)?.retryable && <button onClick={() => retry()}>Try again</button>}
        </p>
      ))}
      <input value={draft} onChange={(event) => setDraft(event.target.value)} />
      <button onClick={() => { send(draft); setDraft(""); }}>Send</button>
      {busy && <button onClick={stop}>Stop</button>}
    </>
  );
}
```

`MotetProvider` holds the access and one turn runner for everything below it. Keep the access the same object between renders (`useMemo`). A reply keeps streaming while the component that started it is unmounted and is there when it mounts again, and several conversations stream at once.

`useChat` returns the conversation's `messages` (the last one is the reply while it streams), whether a turn is running (`busy`), and `send`, `retry` and `stop`. Its options:

| Option | |
|---|---|
| `conversationId` | The conversation. Yours to choose (a UUID is fine) and to keep, so the person can come back to it. A new id is a new, empty conversation. |
| `agentId` | The agent, by qualified id. The organization's default agent when not given. |
| `surfaceId` | One of the provider's surfaces. The provider's first when not given. |
| `resume` | Read the stored conversation when the component opens. |
| `context` | Per-turn options. `mode` forces how the turn runs (`auto`, `no_tools`, `agentic`). `page_context` is an object saying where the person is in your app (`{ current_page: "orders/1042" }`); an agent sees it, as JSON in front of the model, only when its bundle runs `core.page_context` in its `context_inject` hook. |

Not using React? `ChatSession` is the same conversation as a plain store ([Without React](./conversations-agents-and-asks.md#without-react)).

A person can write while the agent works. `send` then gives the message to the running turn: the agent reads it before its next step, and `messages` shows it where the agent read it. `enqueue` keeps it for a turn of its own after the running one; `queue` lists the waiting messages, and `editQueued`, `removeQueued` and `sendQueued` change them. `sendError` says why the last one was refused.

`send` sends only the new message; Motet holds the conversation and puts the earlier turns in front of the model itself ([What is sent](./conversations-agents-and-asks.md#what-is-sent)).

## 4. Stop and failures

`stop()` cancels the turn on the server and keeps the text the reply had. A failed turn does not throw: its reply has `status: "error"`, and `turnErrorOf(message)` says whether the same message may work again. A dropped connection does not stop the turn; the client reattaches to it. [Errors and retries](./errors-and-retries.md) has every failure and what your app does about each.

## The sample app

`motet/interfaces/frontend/examples/app-on-motet/` is a small app with its own sign-in: a page (React, plain CSS) with an agent picker, a conversation list, a chat with Stop and retry, and the card for an account a turn needs; and a backend of about 60 lines that signs each user's token. It runs against a local stack ([Quick Start](./quick-start-guide.md)).

```bash
cd motet/interfaces/frontend
npm install                        # the workspace the sample reads the two packages from
cd examples/app-on-motet
npm run keys                       # makes the signing key and prints the identity-providers command
```

Run the printed `motet identity-providers add sample-app ...` command as an admin of the organization, then start the backend and the page in two terminals:

```bash
npm run server
```

```bash
VITE_MOTET_API_URL=$MOTET_API_URL VITE_MOTET_ORGANIZATION=acme npm run dev
```

Open the address Vite prints, type a name to sign in, and chat. Each name is a separate person of the organization, with their own conversations. When you are done, `motet identity-providers disable sample-app` and then `motet identity-providers delete sample-app` remove the provider; what its people made stays until an admin deletes it per person ([Deleting all of a person's data](./your-peoples-data.md#deleting-all-of-a-persons-data)).

## Where to go next

- **[Conversations, agents and what a turn asks](./conversations-agents-and-asks.md)** — the person's conversations, the agents they can talk to, approvals, questions and sign-ins, and the rest of what the packages cover
- **[Draw a turn](./draw-a-turn.md)** — what the agent is doing, its sub-agents and failures, on the message
- **[Errors and retries](./errors-and-retries.md)** — every failure and what to do about it
- **[Authentication](./authentication.md#your-applications-own-sign-in)** — the identity provider's fields, the token rules and stopping access
- **[API Reference](./api-reference.md)** — every route
