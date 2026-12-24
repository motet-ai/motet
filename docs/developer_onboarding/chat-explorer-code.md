# Chat Explorer's code and the shared UI library

For someone working on Motet's own frontends, or reading Chat Explorer as an example of a client of the API. [Chat Explorer](./chat-explorer.md) says what the app does for the person using it; this page says how it is built.

Chat Explorer is a React application (Ant Design + Ant Design X). Chat Explorer and the ops dashboard are built on three packages: **`@motet/client`** (the API calls and the chat protocol, with no UI framework), **`@motet/react`** (React hooks on the client) and **`@motet/ui-common`** (the sign-in, hooks and Ant Design components Motet's own apps share). The first two are what an app of your own installs: see [Add an agent to your app](./add-an-agent-to-your-app.md).

## Run a dev server

With the API server and workers running (e.g. via Docker or [Quick Start](./quick-start-guide.md)):

```bash
# From repo root; frontend monorepo
cd motet/interfaces/frontend
npm install
npm run dev
# Or: npm run dev:chat  (workspace apps/chat-explorer)
```

To run a second Chat Explorer dev server beside the stack's own (for example
from a git worktree), give it a port and point live reload at that port.
`VITE_API_TARGET` sets where `/api` is proxied (default `http://localhost:8000`).

```bash
cd motet/interfaces/frontend/apps/chat-explorer
VITE_HMR_CLIENT_PORT=5181 npx vite --port 5181
```

Sign-in tokens are stored per origin, so a dev server on its own port needs its
own sign-in.

[Open it](./chat-explorer.md#open-it) has the address the stack serves it at and the accounts to sign in with.

## Frontend monorepo structure

The frontend is an npm workspace monorepo under `motet/interfaces/frontend/`:

- `apps/chat-explorer/` — Chat Explorer (reference chat UI)
- `apps/ops-dashboard/` — operations and admin UI
- `packages/motet-client/` — `@motet/client`: the API calls and the chat protocol, no UI framework
- `packages/motet-react/` — `@motet/react`: React hooks on the client, no UI library
- `packages/motet-ui-common/` — `@motet/ui-common`: sign-in, hooks and components for Motet's own apps
- `examples/app-on-motet/` — a sample app with its own sign-in, built on the first two packages

Both apps resolve the three packages from source through Vite aliases. `@motet/client` and `@motet/react` are also what an app outside the repository installs; `@motet/ui-common` is used only by Motet's own apps.

## `@motet/ui-common`, the shared UI library

`@motet/ui-common` is the shared package that contains the framework-aware UI primitives. It exists so that Motet's own frontend applications (Chat Explorer and the ops dashboard) share a single implementation of sign-in, conversation management, attachments and rendering. It builds on Ant Design; the API calls and the chat protocol it uses are `@motet/client`'s.

### What it provides

| Category | Exports | Purpose |
|----------|---------|---------|
| **Hooks** | `useAuth`, `useConversationManager`, `useAttachments`, `useRequestContext`, `useEventBus` | React hooks for auth state, conversation CRUD, file uploads, model/behavior overrides and SSE event subscriptions. |
| **Auth session** | `installAuthSession`, `getAuthSession`, `createAuthSession` | The one token path for an app's API requests. Installed in `main.tsx`, it routes every same-origin `/api/` fetch with a Bearer JWT: a 401 refreshes once at `/api/v1/auth/refresh` (with the HttpOnly refresh cookie, one tab at a time) and retries once; a token that got a 401 is never sent again; when the refresh fails, requests stop and the browser goes to sign-in with the current page as `redirect_uri`. `useAuth` follows it and exposes `sessionExpired`. |
| **Components** | `AuthModal`, `SignedOutPage`, `RenameModal`, `MermaidBlock`, `renderMarkdownWithMermaid`, `TurnSources` | Auth dialogs, full-page sign-in landing, conversation rename modal, Markdown with live Mermaid (each diagram at its real width, shrinking only to fit; one shrunk below 70% offers **Expand**, a large dialog at Fit or 100% that scrolls both ways), the Sources row under a reply, and `useProjectSelection` (the organization's active projects and the per-user choice; its `requestAuth` sends `X-Project-Id`). |
| **Lockbox** | `LockboxEntries`, `TokenField`, `InfoTip`, `OrganizationServers` | The Lockbox view's list and token form. What the view and the thread's card say and offer is `@motet/client`'s (`cardPlan`, `credentialsLine`). |
| **Types** | `AuthState`, `AttachmentState`, `ConversationEntry`, etc. | Shared type definitions for auth, attachments and the conversation store. |
| **Utilities** | `randomId`, `debugLog`, `buildHeaders` | Request headers from the auth state and small helpers. |

The calls and types that are not about drawing come from the other two packages:

| Package | Exports | Purpose |
|---------|---------|---------|
| **`@motet/client`** | `listConversations`, `getConversation`, `updateConversationTitle`, `deleteConversation`, `mapHistoryToMessages` | Typed fetch wrappers for the Conversations API (`/api/v1/conversations`). |
| **`@motet/client`** | `ChatTurns`, `ChatSession`, `reduceChatEvent`, `LiveTurnRegistry`, `consumeChatSse`, `streamChatTurn`, `streamAgentKeyFromData`, `withAgentStream` | A chat turn with its reattach and Stop, the framework-agnostic SSE reducer, and a conversation-keyed live-turn map so more than one chat can stream at once. |
| **`@motet/client`** | `SSEvent`, `AgentStreamSlice`, `AgentReasoningPanel`, `Overrides`, `parseSseBuffer`, `resolveAgentDisplayName`, `shortAgentLabel`, `formatExecutionStatusLine` | Event and multi-agent stream types, SSE buffer parsing, agent display names and formatting helpers. |
| **`@motet/client`** | `cardPlan`, `cardBody`, `credentialsLine`, `listFiles`, `uploadFile`, `openFileInNewTab`, `listFacts`, `searchConversations`, `conversationWorkspaces`, `openPreview`, `mySchedules`, `shareWithSupport`, `getPrivacyNotice` | What a Lockbox card says and offers, and the typed calls behind the Files, Memory, Workspace, Automations and support views. |
| **`@motet/react`** | `MotetProvider`, `useChat`, `useConversations`, `useLiveTurns`, `useThrottle` | One conversation as a hook, the conversation list, per-conversation in-flight turns, and throttled updates. |

### Package exports

The package exposes subpath exports so consumers can import from the root or from specific modules:

```typescript
// Root import (most common)
import { useAuth, AuthModal } from "@motet/ui-common";

// Subpath imports for tree-shaking or clarity
import { useAttachments } from "@motet/ui-common/hooks";
import { MermaidBlock } from "@motet/ui-common/components";
import type { AuthState } from "@motet/ui-common/types";
import { buildHeaders } from "@motet/ui-common/utils";

// The API calls and the chat protocol
import { listConversations, cardPlan, reduceChatEvent, parseSseBuffer, type Overrides } from "@motet/client";
```

### Key hook details

**`useConversationManager`** — Full conversation lifecycle management. Handles list/get/rename/delete against the Conversations API, maintains a local `ConversationStore` keyed by conversation ID, supports agent and surface scoping, and persists the active conversation to localStorage. Apps receive a `ConversationStore` and action callbacks.

**`useAttachments`** — Manages the full attachment lifecycle: file selection, upload through `@motet/client`'s `uploadFile` (`/api/v1/artifacts`), progress tracking, preview URLs (`filePreview`, `videoPlayback`), and cleanup on send or discard. Handles image, PDF, and document types with content-type detection and preset icon inference.

**`useRequestContext`** — Manages model and behavior overrides (model provider/name, thinking, reasoning effort) that are sent alongside chat messages. When `conversationId` is set, each chat has its own localStorage map entry; switching conversations restores that chat. New chats copy the last saved model and thinking. Existing chats with no entry stay Auto. A single-object overrides key, when present in storage, seeds the conversation that is open on first load.

**`useAuth`** — Auth state management supporting JWT, API key, service account, and dev-mode header authentication. Builds the correct `Authorization` or `X-*` headers for API requests based on the active auth method.

### Chat protocol reducer

The `reduceChatEvent` function (`@motet/client`) is the core of the streaming chat experience. It takes a parsed SSE event and the current `ChatOutput` state and returns the next state. This is a pure reducer — framework-agnostic, no React dependency — so it can be used in any JavaScript runtime.

The reducer handles:

- **Content streaming** — Appending each `token` frame's `t` to the response, then taking `end`'s `content`.
- **Extended thinking** — Appending `thinking` frames' `text` until `is_complete`; a later model call's thinking in the same turn starts after a blank line. The frame that ends a call's thinking carries the server's `thinking_ms`, which the slice's `thinkingMs` adds instead of the client's own clock.
- **Tool executions** — Recording each call's start and end, matched by `tool_call_id`. A failed call (`tool_execution_failed`, or `tool_execution_completed` with `status: "error"`) keeps the frame's user-safe `error`, its `code` as `errorCode` and `error_ref` as `errorRef`; the step line shows the message only when the code is more specific than `tool_failed` (`failureDetail`). `status: "auth_required"` shows as waiting for authorization.
- **Reasoning steps** — ReAct-style thought/action/observation events.
- **Workflow steps** — Workflow step start, completion, and error events.
- **Per-agent attribution** — Bucketing all of the above by qualified agent ID (e.g. `core.default`, `expert-panel.researcher`) from the top-level `agent_id` on each frame's JSON.
- **Stream lifecycle** — `task_created` (the turn's task id, stored as the message's `taskId`), `turn` states, `usage` totals, `end` (and a nested agent's `agent_turn_complete`) and `error`. The reducer has no case for `suspended`: a client that hands tool calls back reads that frame itself.
- **Reattach** — `streamChatTurn` runs the chat POST and, when the connection drops before a terminal frame, reattaches through `GET /api/v1/tasks/{task_id}/events` with `Last-Event-ID` set to the last frame id (every frame's SSE `id:`), replaying from the start after a reset when no id was seen yet. When every attempt fails, or the task is gone, it delivers a synthetic `error` frame with code `stream_lost` (`streamLostError`, not retryable). A drop before the task id is known is a retryable `network_error`.
- **Errors** — An `error` frame (or a non-2xx response to the chat POST) leaves the streamed content as it was, sets the message's status to `error`, and stores the normalized error on `meta.error` (`chatTurnErrorFrom`: `code`, `message`, `retryable`, `retryAfterSeconds`). Chat Explorer renders it as a notice on the turn, never as the agent's reply, with **Retry** when `retryable`. `end` with `stop_reason: "cancelled"` is a stop, not an error. A failed conversation list or history load shows an error with Retry instead of an empty list; a `404` `conversation_not_found` history is a new, empty chat.
- **Stop** — A client feeds the local `stopped` event (`STOPPED_CHAT_EVENT`) when the user stops a turn. The reply ends as success with `meta.stopped`, keeps its text, and loses its thinking status.
- **Budget stops** — When `end.stop_reason` is `max_iterations` or `max_model_calls`, Chat Explorer shows a **Continue** control that sends `continue_after_budget: true` (a new turn with a fresh budget). This is not the same as resuming a suspended tool-handback turn. See [Agent Loop — Turn budgets and Continue](./agent-loop.md#turn-budgets-and-continue).

### How apps consume it

Chat Explorer and ops-dashboard import the API calls from `@motet/client`, the chat hooks from `@motet/react`, and shared hooks, components and types straight from `@motet/ui-common`; an app module exists only where it adds app-specific wiring:

```typescript
// chat-explorer/src/hooks/useConversation.ts — wraps useConversationManager
// with app-specific defaults and derives ConversationStore
import { useConversationManager, computeInitialConversations } from "@motet/ui-common";
```

The chat provider (`chatProvider.ts`) runs one SSE fetch per conversation through `@motet/client`'s `ChatTurns` and its `LiveTurnRegistry` (`reduceChatEvent` + `consumeChatSse`). `useLiveTurns` (`@motet/react`) overlays the visible thread. A second chat can stream without aborting the first. The ops dashboard's assistant is `useChat` from `@motet/react`.

**`LiveTurnRegistry`** — Map of in-flight turns keyed by `conversation_id`. `applyChunk` reduces that conversation only. `overlayFor(visibleId)` returns the owner message, a projected spawn child, or nothing. `isBusy(visibleId)` says whether a turn runs in that chat; the composer then shows Stop and Queue beside Send.

**Messages while a turn runs.** `useMotetChat` sends them through `sendWhileRunning`, `useMessageQueue` holds the queue that `QueuedMessages` draws, and `threadRows` splits the live reply where the agent read a message (`replyParts` from `@motet/client`).

## APIs it uses

Chat Explorer shows how a client uses Motet's public APIs:

| API | Usage in Chat Explorer |
|-----|------------------------|
| **Conversations** (`/api/v1/conversations`) | List conversations (sidebar), get history when switching conversation (not on every live token), rename (PATCH), delete (DELETE; `?delete_files=true` also deletes the files the chat made). Filtered by `agent_id` + `surface_id`. |
| **Files** (`/api/v1/artifacts`) | The Files panel: your files and the project's shared files (`GET /files`, each with `owned`, `shared`, `can_share`, `can_unshare`; `from_chats` with the same share fields), share or stop sharing (`POST /{id}/share`), delete (`DELETE /{id}`), delete every file from your chats (`DELETE /from-chats`), open (`GET /{id}/download`, also for a Sources chip). |
| **Memories** (`/api/v1/memories`) | The left rail's message search (`GET /conversations/search?q=…&limit=20`; "Search older chats too" under the results adds `include_older=true` for chats with no message for 30 days). The Memory panel: list your facts in the project (`GET /facts`, replaced ones included, then your organization's project facts, read-only), add one (`POST /facts`), edit or confirm (`PATCH /facts/{id}`; confirming a fact held for review keeps it and replaces the one it contradicted), forget with the older versions it replaced (`DELETE /facts/{id}`), and "don't remember this chat" (`PUT /conversations/{id}/extraction`, also before a chat's first message, with its agent and surface). Conversation list items carry `memory_extraction`. |
| **Chat** (`/api/v1/chat`) | POST to send a message and receive a streamed response (SSE). Drives the main chat thread and streaming UX. |
| **Artifacts** (`/api/v1/artifacts`) | Upload files (multipart POST), associate with `conversation_id`, get preview (GET `/{id}/preview`) for images, delete when user removes attachment. |
| **Models** (`/api/v1/models`) | List available models for the composer model selector, including `has_api_key`, which marks keyed providers, and `available`, which says whether a call could be served; the picker leaves out the rest. Catalog: [Supported models](./supported-models.md). |
| **Auth** (`/api/v1/auth`) | Login, logout, refresh, identity-provider logout. |
| **Lockbox** (`/api/v1/lockbox`) and the sign-in flow (`/api/v1/oauth`) | The rail's Lockbox view and the thread's lockbox card: the services the person can have an entry for (`GET /api/v1/lockbox/entries`: the entry their project uses, the servers and bundles that ask for it in `asked_by`, and in `replaces` the entry for all projects when the project has its own), Connect by signing in (`POST /api/v1/oauth/{service}/initiate`, in a popup) or by saving a token (`PUT /api/v1/lockbox/entries/{service}`), Allow and the uses' switches (`PUT /api/v1/lockbox/entries/{service}/uses/{consumer}`), Forget for a use of something no longer installed (`DELETE /api/v1/lockbox/entries/{service}/uses/{consumer}`), and Disconnect (`DELETE /api/v1/lockbox/entries/{service}`, a sign-in revoked at the provider too). The lockbox is a person's own entries (the accounts they signed in to and the tokens they pasted, each with where it is used and what may use it, its value never returned); the vault is the raw store beneath it, an organization's and the platform's rows by id. |
| **Schedules** (`/api/v1/schedules`) | The rail's Automations view: your own schedules (`GET ?mine=true`, each row with `summary`, `conversation_id` and `last_error`), pause and resume (`POST /{id}/suspend`, `/{id}/resume`) and delete (`DELETE /{id}/delete`). |
| **Workflows** (`/api/v1/workflows`) | The rail's Automations view: the workflows you saved (`GET ?mine=true`) and delete (`DELETE /{id}`). |
| **Events** (`/api/v1/events`) | Optional SSE of the caller’s tenant command/turn events for debugging (the rail's Activity view). Chat tokens still come from `/api/v1/chat`. |
| **Vault** (`/api/v1/vault`) | Not called directly by Chat Explorer. When MCP or other tools need API keys, the backend resolves them from the vault in commands. The manage UI can use vault list/stats/health. See [API Reference](./api-reference.md) for credential store/retrieve and MCP environment endpoints. |

Together, these show how to:

- Use the **Conversations API** for multi-session chat (list, get, rename, delete, clear).
- Use the **Chat API** for sending input and consuming streamed output (SSE).
- Use the **Artifacts API** for uploads, previews, and conversation-scoped files.
- Use **Auth/OAuth** for secure, tenant- and principal-aware access.

## Multi-agent stream attribution

When a conversation involves multiple agents (e.g. an expert-panel bundle with researcher, critic, and synthesizer agents), the backend attaches `agent_id` to SSE stream events (and `parent_agent_id` on nested loops). The frontend uses this to:

1. **Bucket streaming content by agent** — Each agent's tokens, thinking trace, tool executions, and reasoning steps are tracked in a separate `AgentStreamSlice`.
2. **Render per-agent reasoning panels**: one panel per agent in the rail's Activity view ([Activity](./chat-explorer.md#activity) says what each shows).
3. **One assistant bubble per turn**: the selected chat agent owns it ([The reply](./chat-explorer.md#the-reply) says how it is drawn).

The Sources row under a reply is `TurnSources` ([Sources](./chat-explorer.md#sources)).

The `streamAgentKeyFromData` utility extracts the agent key from an SSE event payload, and `withAgentStream` is a reducer helper that routes updates into the correct agent bucket.

## Where it lives in the codebase

### The client and the hooks (`@motet/client`, `@motet/react`)

- **Client root**: `motet/interfaces/frontend/packages/motet-client/`
- **API calls**: `motet-client/src/api/` — `access.ts` (how requests reach the API), `chat.ts` (SSE reducer + protocol types), `conversations.ts`, `cost.ts`, `approvals.ts`, `serverQuestions.ts`, `lockbox.ts`, `lockboxRules.ts` (every word and decision a Lockbox view and card show), `oauthPopup.ts`, `agents.ts`, `errors.ts`, `files.ts`, `openFile.ts`, `memoryFacts.ts`, `conversationSearch.ts`, `workspaces.ts`, `previews.ts`, `automations.ts`, `support.ts`, `privacy.ts`
- **Turns**: `motet-client/src/utils/` — `chatStream.ts` (the stream and its reattach), `chatTurns.ts` (the turn runner), `chatSession.ts` (one conversation as a store), `liveTurns.ts`, SSE parsing, agent display helpers, formatting
- **Hooks root**: `motet/interfaces/frontend/packages/motet-react/` — `MotetProvider`, `useChat`, `useConversations`, `useLiveTurns`, `useThrottle`

### Shared library (`@motet/ui-common`)

- **Package root**: `motet/interfaces/frontend/packages/motet-ui-common/`
- **Hooks**: `motet-ui-common/src/hooks/` — `useAuth`, `useConversationManager`, `useAttachments`, `useRequestContext`, `useEventBus`
- **Components**: `motet-ui-common/src/components/` — Auth modal, signed-out landing, `RenameModal`, `MermaidBlock`
- **Types**: `motet-ui-common/src/types/` — Auth, attachments, the conversation store
- **Utilities**: `motet-ui-common/src/utils/` — the records feed, the idle watch

### Chat Explorer app

- **App root**: `motet/interfaces/frontend/apps/chat-explorer/`
- **URL mount**: `/chat/`
- **Chat provider**: `chat-explorer/src/chatProvider.ts` — one SSE fetch per conversation, folded through `LiveTurnRegistry` / `reduceChatEvent` from `@motet/client`.
- **Chat processing**: `chat-explorer/src/hooks/useChatProcessing.tsx` — Wires reduced SSE state into React component state, builds per-agent reasoning panels.
- **Multi-agent chat**: `chat-explorer/src/hooks/useMotetChat.tsx` — Renders one assistant bubble per turn, with spawn-child cards that open the child conversation and in-thread speaker blocks for peer agents.
- **Conversations**: `chat-explorer/src/hooks/useConversation.ts` — Wraps `useConversationManager` from `@motet/ui-common` with app-specific defaults.
- **Right rail**: `chat-explorer/src/components/RightSidebar.tsx` (the icon strip, the Activity view with per-agent collapsible reasoning panels, and the views the app passes in), `chat-explorer/src/components/RailView.tsx` (a view's title row and scrolling body).
- **Files panel**: `chat-explorer/src/components/FilesPanel.tsx` (the rail view), `chat-explorer/src/api/fileRows.ts` (the one list, its filters and the delete-all counts); the files routes are `@motet/client`'s `files.ts`, and its `openFileInNewTab` opens a file at its page.
- **Memory panel**: `chat-explorer/src/components/MemoryPanel.tsx` (the rail view), `@motet/client` `memoryFacts.ts` (the `/api/v1/memories` fact routes), `chat-explorer/src/utils/memoryFacts.ts` (source labels, order, held and organization facts, the forget cascade).
- **Workspace**: `chat-explorer/src/components/WorkspacePanel.tsx` (the rail view), `WorkspaceCredentials.tsx` (its accounts section; what each row says and offers is `credentialsLine` in `@motet/client`), `@motet/client` `workspaces.ts` (a conversation's workspaces, keeping one running and reset) and `previews.ts` (its previews, open and close), `chat-explorer/src/api/workspaces.ts` (the panel's wording).
- **Conversation list**: `chat-explorer/src/components/LeftSidebar.tsx` (the list, its header row, the collapsed strip and the search), `chat-explorer/src/api/conversationSearch.ts` (the title filter and how a result reads; the message search is `searchConversations` in `@motet/client`), `chat-explorer/src/utils/conversationTree.ts` (sub-agent chats under their parent).
- **Automations**: `chat-explorer/src/components/AutomationsPanel.tsx` (the rail view), `@motet/client` `automations.ts` (your schedules and saved workflows and their actions), `chat-explorer/src/api/automations.ts` (the schedule wording and order).
- **Lockbox**: `chat-explorer/src/components/LockboxPanel.tsx` (the rail view) and `LockboxCard.tsx` (the thread's card); `@motet/ui-common/components` `LockboxEntries`, `TokenField` and `InfoTip` (the list, the token form and the info icon beside a row, which Manage's Credentials › Your lockbox draws too; under the entries, `OrganizationServers` names each tool that acts as the organization by its account); `@motet/client` `lockbox.ts` and `oauthPopup.ts` (the `/api/v1/lockbox` client and the `/api/v1/oauth` sign-in popup) and `lockboxRules.ts` (every word and decision the view and the card show).
- **Privacy notice**: `chat-explorer/src/components/PrivacyNotice.tsx` (the panels' privacy tags), `chat-explorer/src/api/privacy.ts` (`getPrivacyNotice` from `@motet/client`, `GET /api/v1/privacy/notice`, read once per project).
- **Storage**: localStorage keys use the `chat_explorer_*` prefix, except the SSO tokens Chat Explorer shares with Manage (`motet_*`) and the tab's organization (`sessionStorage` `motet_organization`, last used in `motet_last_organization`). Composer model and thinking live in `chat_explorer_overrides_by_conversation` (map keyed by conversation id, plus a last-used entry copied onto new chats). The cached conversation lists are kept per organization (`chat_explorer_conversation@<org>_list:*`, `…_current:*`) and belong to one signed-in principal (`…_owner`): another principal starts with them cleared, nothing is cached while signed out, and Logout removes them.

### Ops dashboard

- **App root**: `motet/interfaces/frontend/apps/ops-dashboard/`
- Consumes `installAuthSession`, `useAuth`, `AuthModal`, `SignedOutPage`, `buildHeaders`, and `renderMarkdownWithMermaid` from `@motet/ui-common`; its assistant is `useChat` from `@motet/react`.

## Building a new frontend app

An app outside this repository, with its own sign-in, installs `@motet/client` and `@motet/react`: see [Add an agent to your app](./add-an-agent-to-your-app.md). To create a new Motet frontend application inside the monorepo that shares the common infrastructure:

1. Add a new app under `motet/interfaces/frontend/apps/`.
2. Add `paths` entries for `@motet/ui-common` and `@motet/ui-common/*` to its `tsconfig.json`, pointing at the package's `src` (see `chat-explorer/tsconfig.json` for the pattern).
3. Configure a Vite alias so `@motet/ui-common` resolves to the source directory (see `chat-explorer/vite.config.ts` for the pattern).
4. Import the API calls from `@motet/client`, `useChat` from `@motet/react`, and the auth hooks and components from `@motet/ui-common` (alias the first two the same way).
5. Call `installAuthSession({ tokenStoragePrefix: "<your_app>" })` in `main.tsx` before rendering, and pass the same prefix to `useAuth`, so expired tokens refresh and a failed refresh sends the person to sign in.

The shared package has `react`, `react-dom`, `antd`, `@ant-design/x`, and `@ant-design/x-markdown` as peer dependencies — your app must provide these.

## Where to go next

- [Add an agent to your app](./add-an-agent-to-your-app.md): your own app, with your own sign-in, on `@motet/client` and `@motet/react`
- [Chat stream reference](./chat-stream-reference.md): every frame the reducer handles
- [API Reference](./api-reference.md): the routes behind each view
- [Authentication](./authentication.md): tokens, sign-in and the organization a request works in
