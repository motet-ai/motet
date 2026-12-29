# @motet/client

```bash
npm install @motet/client
```

Put Motet's agents in your own app. This package is the part of Motet's own
chat apps that talks to the API, with no UI framework: a chat turn as a stream
of events (with its reattach and Stop), the reducer that turns those events
into what a page shows, conversations and their cost, the approvals and the
questions a turn asks the person, the person's accounts and the popup a
sign-in runs in, the agents they can talk to, and the rest of what a signed-in
person has: their files, what is remembered about them, their workspaces and
previews, the schedules an agent made for them, and sharing a conversation
with their organization's admins.

It runs in a browser and in Node 20 or newer, and needs only `fetch`,
`ReadableStream` and Web Crypto. For React there is `@motet/react`, which
wraps this package in hooks.

## How requests reach the API

Every call takes an **access** first: the headers each request carries, where
the API is, and the `fetch` to use.

```ts
import { bearerAccess } from "@motet/client";

// Your app signed the person in; Motet trusts your identity provider's token.
const access = bearerAccess({
  baseUrl: "https://motet.example.com",
  organization: "acme",                // your organization: a token of your own sign-in names none
  getToken: () => session.idToken(),   // asked before each request, so a renewed token is used
});
```

`project` names the project when the person works in more than one; a person
of your own identity provider has the one project the provider gives them.

An access can also be a plain object, `{ headers, baseUrl?, fetch? }`, when the
app builds its own headers. A page served by Motet itself leaves `baseUrl` out.

A failure always throws `MotetApiError`: `error.info` has a message a person
can read, a `code`, whether the same request may work again (`retryable`) and
how long to wait (`retryAfterSeconds`). An aborted request stays an
`AbortError`.

## A chat turn

```ts
import { ChatTurns } from "@motet/client";

const turns = new ChatTurns({ access });

// The registry holds each conversation's reply as it streams.
turns.liveTurns.subscribe(() => {
  const live = turns.liveTurns.get(conversationId);
  render(live?.message);               // content, status, meta (steps, tools, sources, cost)
});

const outcome = await turns.run({
  conversation_id: conversationId,     // yours to choose; a UUID is fine
  agent_id: "core.default",
  messages: [{ role: "user", content: "What changed in the last release?" }],
});
// "ended" (the reply is complete, or the turn failed and message.meta.error says why),
// "aborted" (stopped or replaced), or "lost" (the connection could not be
// reattached; the turn is still running and its reply will be in the conversation)

turns.stop(conversationId);            // the Stop button: cancels the turn on the server
```

One stream runs per conversation, and several conversations stream at once. A
dropped connection reattaches to the same turn and carries on where it left
off. To keep the events in your own store, pass `deliver` to `run` and reduce
them with `reduceChatEvent`; `streamChatTurn` is the stream alone, without the
registry.

## A conversation as a chat view shows it

`ChatSession` is one conversation on top of the turn runner: the messages so
far, the reply as it streams, and whether a turn is running. It is what
`@motet/react`'s `useChat` reads, and it fits any other store subscription (a
Svelte store, a Vue `shallowRef`).

```ts
import { ChatSession, turnErrorOf } from "@motet/client";

const session = new ChatSession({ turns, conversationId, request: { agent_id: "core.default" } });
session.subscribe(() => {
  const { messages, busy } = session.getState();   // the same object until something changes
  render(messages, busy);
});

await session.load();                               // the stored conversation, when the person comes back
await session.send("What changed in the last release?");
const failed = turnErrorOf(session.getState().messages.at(-1));
if (failed?.retryable) await session.retry();       // the last message again
session.stop();                                     // the Stop button
```

A person can write while a turn runs. `send` then joins the running turn: the
agent reads the message before its next step, and `messages` shows it where
the agent read it. `enqueue` keeps it for a turn of its own, after the running
one. `getState().queue` lists the waiting messages (`messages`) and why they
wait for the person (`held`); `editQueued`, `removeQueued` and `sendQueued`
change them until their turn starts. `getState().sendError` is why the last
one was refused.

`send` sends only the new message: Motet holds the conversation by its
`conversation_id`. `request` may be a function, asked when a message is sent.
`sendTranscript: true` sends the messages so far as well; it is only for an
agent whose turns do not read the stored conversation (one with no
context-prepare step, as Manage's admin assistant), since for any other agent
the stored turns are the history and a client's earlier messages are dropped.

A message can name the person's other conversations (`send(text, { mentions:
[conversationId] })`), which the agent may then ask without a confirmation. A
message another conversation's agent asked carries
`meta.inbox.askedBy` (its `conversationId` and `title`).

A reply may offer a new chat (`meta.conversation_offer`, one card per
`offer_id`). On the person's click, `startConversationFrom(access,
conversationId, { offer_id, title, brief, mode })` creates it, or returns the
one the card already created; with `mode: "do"`, send the brief there as their
message. `getState().started` lists the cards already used and `startedFrom`
the chat this one came from, both as `load` read them.

`backgroundCallCount(messages)` is how many tool calls the agent started
without waiting are still running.

## Conversations

```ts
import { listConversations, getConversation, updateConversationTitle, deleteConversation } from "@motet/client";

const conversations = await listConversations(access, { agent_id: agentId }); // null when the person is signed out
const page = await getConversation(access, conversationId);   // its messages, newest page first
await updateConversationTitle(access, conversationId, "Release notes");
await deleteConversation(access, conversationId);
```

`getConversationCostSummary` and `getConversationCost` read what a
conversation's turns cost.

## What a turn asks the person

A turn can need the person. Each of these has its call here:

- **An approval.** A tool the organization's policy holds for the person, or a
  command on their own device. `ApprovalWatcher` does all of the following for
  a chat view and keeps the result as a store (`@motet/react`'s `useApprovals`
  reads it). The calls it makes: `myApprovals(access, conversationId)` lists
  them, `approvalLine(approval)` words each, `youDecide(approval)` says which
  are the person's, `approvalDetail`
  with `commandsOf` and `callsOf` gives what to show, and `decideApproval`
  approves or refuses. Every call but a question to another conversation
  carries a `summary` (a title and labelled lines: what runs, when, how often,
  or each argument) to show first, with its `fields` behind a "Details"
  control; `summaryLineText(line)` gives a line's value, a time in the
  reader's zone. A value with line breaks is best drawn as a block under its
  label. The turn continues by itself, as its own task: the
  decided approval names it (`resume_task_id`), and
  `turns.follow(conversationId, approval.resume_task_id, { from: pausedReply })`
  shows the rest of the turn in the reply it paused in as it runs. A
  sub-agent's approval (`waits: "subagent"`) resumes the sub-agent first and
  its parent turn under another task; read the conversation again for that
  one, and when `follow` ends `"lost"`.
- **A question from an MCP server** (the live message's
  `meta.serverQuestions`, while the tool call waits).
  `questionFields(question)` gives the form's fields, `answerProblem` says
  what stops an answer being sent, and `answerQuestion(access, askId,
  "accept" | "decline", values)` sends it.
- **The person's own account at a service** (`meta.auth_required`: the
  `auth_required` event, after which the turn ends). Its `action` says what
  the person must do and its `message` says it in words. To allow a use of an
  account they have, call `setUse(access, entry, consumer, true)`; for a
  service that takes a token, `saveToken(access, entry, token, { allow:
  consumer })`; for one that takes a sign-in, `authorization_endpoint` is
  where it starts. Open the popup inside the click, then hand it to the API:

  ```ts
  import { openPopupWindow, signInThroughPopup } from "@motet/client";

  button.onclick = () => {
    const popup = openPopupWindow("motet_sign_in");   // before any await, or the browser blocks it
    if (!popup) return showPopupsBlocked();
    signInThroughPopup(access, popup, authRequired.authorization_endpoint, { conversation_id: conversationId })
      .catch((error) => { popup.close(); show(error); });
  };
  ```

  The popup never receives the person's token: the page asks for a one-time
  ticket, and the API's page in the popup proves it was opened by this page
  before the sign-in starts. Once the person has connected or allowed the
  account, send their message again.

`listEntries(access)` and the other lockbox calls show the accounts and tokens
the person has connected and what uses each; no stored value ever reaches the
page.

`cardPlan(authRequired)` decides what the account card offers (Connect, Allow,
Reconnect, a token field, or nothing when the organization does not allow the
use) and `cardBody` what it says, in the words Motet's own apps use. The same
module (`src/api/lockboxRules.ts`) words a whole Lockbox screen: how an entry
was made (`madeBy`), who it acts as (`actsAs`), what uses it (`usedBy`,
`usedBySummary`), and what a chat's workspace may use (`credentialsLine`). It
is plain functions over the API's rows, in English.

## Files

```ts
import { uploadFile, listFiles, filePreview, openFileInNewTab, fileDownloadPath } from "@motet/client";

const uploaded = await uploadFile(access, file, { conversationId });   // a File or Blob
await session.send("Summarize this", { attachments: [uploaded] });

const { files, from_chats } = await listFiles(access);   // the person's uploads, the project's shared files, files chats made
image.src = URL.createObjectURL(await filePreview(access, uploaded.artifact_id));
await openFileInNewTab(access, fileDownloadPath(files[0].artifact_id), { file: files[0].file });   // inside a click
```

`deleteFile`, `deleteChatFiles` and `deleteAllFiles` delete; `shareFile` shares
a file with the project or stops; `videoPlayback` answers a short-lived
address a `<video>` element plays and seeks in; `downloadFile` reads a file's
bytes. `openFileInNewTab` needs a browser.

## Memory

```ts
import { listFacts, createFact, updateFact, forgetFact, setConversationExtraction, searchConversations } from "@motet/client";

const { facts } = await listFacts(access);                  // what agents remember about the person in the project
const written = await createFact(access, { text: "I'm vegetarian" });
await updateFact(access, written.fact.id, { pinned: true });
await forgetFact(access, written.fact.id);
await setConversationExtraction(access, conversationId, false);   // don't remember this chat
const { results } = await searchConversations(access, "the boat");  // what was said, by conversation
```

## Workspaces and previews

The agent runs its own code in a conversation's workspace, and each skill in
its own. `conversationWorkspaces(access, conversationId)` lists them with
their disk use and running processes; `resetWorkspace` discards one;
`keepRunning` and `stopKeepingRunning` keep one running while the rest of the
organization sleeps, and `conversationKeepAwake` says how the last one ended.
A person's own workspaces outlive a chat: `ownWorkspaces`,
`createOwnWorkspace`, `updateOwnWorkspace`, `resetOwnWorkspace`,
`deleteOwnWorkspace`, and `attachWorkspace` / `detachWorkspace` for a chat.

A preview is a server the agent runs in the conversation's workspace, on an
address only the conversation's owner opens: `conversationPreviews`,
`openPreview` (a one-time link for this browser), `wakePreview`,
`closePreview`.

## Schedules, saved workflows, support and privacy

- `mySchedules`, `suspendSchedule`, `resumeSchedule`, `deleteSchedule`: the
  schedules an agent made for the person. `myWorkflows`, `shareWorkflow`,
  `deleteWorkflow`: the workflows they saved.
- `previewSupport`, `shareWithSupport`, `mySupportRequests`,
  `withdrawSupportRequest`: sharing turns of a conversation with the
  organization's admins to get help; `sharedTurns` and `sharableFiles` work
  out what a choice shares before it is sent.
- `getPrivacyNotice(access)`: what the organization's admins can see of the
  person's data, as sentences to show.
- `listMyDevices(access)`: the person's own devices, each with whether it is
  connected now and the device tools it offered the last time it was used.

A person signed in through an organization's own identity provider is refused
(`403`) by `shareFile` and the saved-workflow calls.

## What it does not have

Not built: a named call for the action record (what agents did for the
person), and following an upload while Motet prepares it. `apiJson(access,
path, init)` and `apiFetch(access, path, init)` send any other request with
the same headers.

## Agents

```ts
import { listAgents } from "@motet/client";

const agents = await listAgents(access);   // qualified_id, display_name, description
```

## Development

```bash
npm test          # node's test runner through tsx; no network
npm run typecheck
npm run pack      # writes build/package: compiled dist/ with types, ready for `npm pack`
```

In this repository the package's `exports` point at `src`, which Motet's own
apps (Chat Explorer and Manage) compile with the rest of their code; they use
the same functions an outside app does.

## License

Apache License, Version 2.0. See [LICENSE](LICENSE).
