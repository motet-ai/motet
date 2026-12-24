# Conversations, agents and what a turn asks

[Add an agent to your app](./add-an-agent-to-your-app.md) ends with a reply streaming on your page. This page is the rest of what `@motet/client` and `@motet/react` give your app: the person's conversations, the agents they can talk to, what a turn can ask them, and a named call for everything else a signed-in person has. Each call takes the `access` that page builds.

## Conversations

```typescript
import { deleteConversation, getConversation, listConversations, updateConversationTitle } from "@motet/client";

const conversations = await listConversations(access, { agent_id: agentId }); // the person's own with that agent
const page = await getConversation(access, conversationId);   // its messages, newest page first
await updateConversationTitle(access, conversationId, "Refund for order 1042");
await deleteConversation(access, conversationId);
```

A list is one agent's conversations: `agent_id` names the agent by qualified id, and without it the list is the organization's default agent's. An app that lets the person choose an agent lists with the chosen one, as the sample does.

In React, `useConversations({ agentId })` from `@motet/react` gives a list component the same rows with `loading`, `error`, `reload`, `rename` and `remove`; a row changes once Motet has answered.

A conversation exists once its first turn has run, and is titled `New Chat` until your app gives it a title; the sample titles it with the person's first message. Read a conversation with `resume` (or `session.load()`) only when it is one the list returned: a new id has nothing stored yet.

### Mentioning another conversation

```typescript
await session.send("Ask the finance chat what is left for travel.", { mentions: [financeId] });
```

The agent may then ask that conversation's agent without the person confirming. Without the mention, such an ask waits as an approval, whose `approvalDetail` gives the target's title and the message.

### What is sent

`send` sends only the new message. Motet holds the conversation by its `conversation_id` and puts the earlier turns in front of the model itself, so a reload, a second tab and a second device all see the same history, and a client cannot rewrite it. The one exception is an agent built without a context-prepare step, whose turns do not read the stored conversation: for that agent pass `sendTranscript: true` and the messages so far travel with each new one.

A provider's person sends no `overrides` on a turn (`400`): the agent's own model choice applies.

## Agents

```typescript
import { listAgents } from "@motet/client";

const agents = (await listAgents(access)).filter((agent) => agent.selectable !== false);
```

A provider's person is listed the agents allowed on the provider's surfaces, each with its `qualified_id`, `display_name`, `description` and `selectable`. Offer the ones that are selectable; the others are agents another agent starts.

## What a turn can ask the person

A reply can carry more than text. Each of these arrives on the live message's `meta`, and each has its call in `@motet/client`:

- **An approval.** A tool the organization's policy holds for the person. In React, `useApprovals` from `@motet/react` does what follows and gives your card what waits, what it will do and `decide` (without React, `ApprovalWatcher`). The calls it makes: `myApprovals(access, conversationId)` lists them, `approvalDetail` gives what to show, and `decideApproval` approves or refuses. The turn continues by itself, as its own task: the decided approval names it (`resume_task_id`), and `turns.follow(conversationId, approval.resume_task_id, { from: pausedReply })` shows the rest of the turn in the reply it paused in as it runs. A sub-agent's approval (`waits: "subagent"`) resumes its parent turn under another task; read the conversation again for that one, and when `follow` ends `"lost"`. An approval whose `conversation_id` is not this conversation's was raised in one this conversation asked: its turn resumes there, so read this conversation again rather than following it.
- **A question from an MCP server** (`meta.serverQuestions`, while the tool call waits). `questionFields(question)` gives the form's fields and `answerQuestion(access, askId, "accept", values)` sends the answer.
- **The person's own account at a service** (`meta.auth_required`, after which the turn ends). Its `message` says what is needed in words. For a service the person signs in to, open a popup inside the click and hand it to the API:

```typescript
import { openPopupWindow, signInThroughPopup } from "@motet/client";

connectButton.onclick = () => {
  const popup = openPopupWindow("motet_sign_in");   // before any await, or the browser blocks it
  if (!popup) return showPopupsBlocked();
  signInThroughPopup(access, popup, need.authorization_endpoint, { conversation_id: conversationId })
    .catch((error) => { popup.close(); show(error); });
};
```

The popup never receives the person's token: the page asks the API for a one-time ticket, and the API's page in the popup proves it was opened by your page before the sign-in starts. For a service that takes a token, `saveToken(access, entry, token, { allow: consumer })` stores it; to allow a use of an account the person already has, `setUse(access, entry, consumer, true)`. Once the account is connected or allowed, send the person's message again (`retry()`).

What a person connects is kept in their lockbox, whose stored values never reach your page. `listEntries(access)` lists the entries and what uses each.

## Without React

`ChatSession` is the same conversation as a plain store: subscribe and read its state. It fits a Svelte store, a Vue `shallowRef` or a page with no framework.

```typescript
import { ChatSession, ChatTurns, turnErrorOf } from "@motet/client";

const turns = new ChatTurns({ access });
const session = new ChatSession({ turns, conversationId });

session.subscribe(() => {
  const { messages, busy } = session.getState();   // the same object until something changes
  render(messages, busy);
});

await session.load();                               // the stored conversation, when the person comes back
await session.send("What changed in the last release?");
const failed = turnErrorOf(session.getState().messages.at(-1));
if (failed?.retryable) await session.retry();
session.stop();                                     // the Stop button

// While a turn runs:
await session.send("Only the last month.");         // the working agent reads it before its next step
await session.enqueue("Then draft the email.");     // a turn of its own, afterwards
```

## What the packages cover

`@motet/client` has a named call for everything above and for the rest of what a signed-in person has. Each takes the access first and throws `MotetApiError`:

| | Calls |
|---|---|
| Files | `uploadFile`, `listFiles`, `deleteFile`, `deleteChatFiles`, `deleteAllFiles`, `filePreview` (an image's bytes), `videoPlayback` (an address a `<video>` plays), `downloadFile`, `openFileInNewTab` |
| Memory | `listFacts`, `createFact`, `updateFact`, `forgetFact`, `setConversationExtraction` (whether a chat is remembered), `searchConversations` |
| Workspaces | `conversationWorkspaces`, `resetWorkspace`, `keepRunning`, `stopKeepingRunning`, `conversationKeepAwake`; the person's own: `ownWorkspaces`, `createOwnWorkspace`, `updateOwnWorkspace`, `resetOwnWorkspace`, `deleteOwnWorkspace`, `attachWorkspace`, `detachWorkspace` |
| Previews | `conversationPreviews`, `openPreview`, `wakePreview`, `closePreview` |
| Schedules an agent made for the person | `mySchedules`, `suspendSchedule`, `resumeSchedule`, `deleteSchedule` |
| Help from the organization's admins | `previewSupport`, `shareWithSupport`, `mySupportRequests`, `withdrawSupportRequest` |
| What admins can see of the person | `getPrivacyNotice` |

A file goes in a message by its upload:

```typescript
import { uploadFile } from "@motet/client";

const uploaded = await uploadFile(access, file, { conversationId });   // file: a File from an <input> or a drop
await session.send("Summarize this", { attachments: [uploaded] });
```

The card for an account a turn needs (`meta.auth_required`) is planned by `cardPlan(authRequired)` and worded by `cardBody`: which one action it offers (Connect, Allow, Reconnect, a token field) and what it says, as Motet's own apps say it. The same module words a whole Lockbox screen (`usedBy`, `entrySummary`, `credentialsLine`). The wording is English.

Three calls are for people with the stack's own sign-in and answer `403` to a person of your sign-in: `shareFile` (sharing a file with the project) and the saved-workflow calls (`myWorkflows`, `shareWorkflow`, `deleteWorkflow`).

Not built: a named call for the action record (what agents did for the person). Reach a route without one with `apiJson(access, path, init)` or `apiFetch(access, path, init)`, which send the same headers to the same API; the [API Reference](./api-reference.md) has each route.

`@motet/react` has hooks and no components: your app draws the message list, the composer and the cards for an approval (`useApprovals` keeps what one shows), a question and an account. Not built: a hook that follows an upload while Motet prepares it (an image's sizes, a document's text, a video's frames); Chat Explorer's own hook does that for its Ant Design file cards.

## Where to go next

- [Draw a turn](./draw-a-turn.md): what the agent is doing, its sub-agents and failures, on the message
- [Errors and retries](./errors-and-retries.md): every failure and what to do about it
- [Each user's data](./each-users-data.md): what each of your users has, and who else can see it
- [API Reference](./api-reference.md): every route, for what has no named call
