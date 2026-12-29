# Motet Frontend Monorepo

This monorepo contains the frontend applications for the Motet.

## Structure

- `package.json` — the workspace root (`packages/*`, `apps/*`)
- `tsconfig.base.json` — shared TypeScript config
- `packages/motet-client/` — framework-free API client (`@motet/client`)
- `packages/motet-react/` — React hooks on the client, no UI library (`@motet/react`)
- `packages/motet-ui-common/` — shared UI components, hooks, and utilities
- `scripts/pack-package.mjs` — compiles a package into what it publishes (`build/package`)
- `scripts/check.mjs` — `npm run check`: every package's, app's and example's type check and tests
- `apps/chat-explorer/` — Chat Explorer (`/chat/`)
- `apps/ops-dashboard/` — Ops/admin UI (`/manage/`)
- `examples/app-on-motet/` — a sample app with its own sign-in, on `@motet/client` and `@motet/react` (not a workspace; see [its README](examples/app-on-motet/README.md))

## Quick Start

```bash
# Install all dependencies
npm install

# Start chat-explorer development server
npm run dev

# Build all packages
npm run build

# Type-check and test every package, app and example (what CI's frontend job runs)
npm ci && npm run check
```

`npm run check` runs `tsc --noEmit` on each folder under `packages/`, `apps/`
and `examples/` that has a `tsconfig.json`, and the tests of each that has a
`test` script (Node's test runner through `tsx`, a pinned dev dependency of
the workspace, so no test fetches anything). It fails when a folder has test
files and no `test` script, or when a `test` script names its files and
leaves one out. Each step prints one line; a failing one prints its output.
CI's frontend job runs the same two commands.

## Packages

### @motet/client

The part of the apps that talks to the API, with no UI framework and no
dependencies: how requests reach the API (`ApiAccess`, `bearerAccess`,
`apiFetch`, `apiJson`), a chat turn as a stream with its reattach and Stop
(`ChatTurns`, `streamChatTurn`, `consumeChatSse`, `parseSseBuffer`), the
reducer and registry that turn the stream into what a page shows
(`reduceChatEvent`, `LiveTurnRegistry`), one conversation as a chat view
shows it (`ChatSession`), the error contract (`MotetApiError`,
`chatTurnErrorFrom`), conversations and their cost, the lockbox calls, the
sign-in popup (`openPopupWindow`, `signInThroughPopup`) and what a Lockbox
card or view says and offers (`cardPlan`, `cardBody`, `credentialsLine`),
approvals, an MCP server's questions, the agent list, a person's files
(`listFiles`, `uploadFile`, `filePreview`, `openFileInNewTab`), the facts
agents remember (`listFacts`, `createFact`, `forgetFact`), the search over
their conversations (`searchConversations`), workspaces and previews
(`conversationWorkspaces`, `keepRunning`, `openPreview`), schedules and saved
workflows (`mySchedules`, `myWorkflows`), support requests
(`shareWithSupport`), the privacy notice (`getPrivacyNotice`), and display
helpers (`countText`, `formatCostUsd`, `resolveAgentDisplayName`). Every call
takes the access first. Chat Explorer, Manage and `@motet/ui-common` import it; it is also what
an outside app installs. See [its README](packages/motet-client/README.md).

```bash
cd packages/motet-client
npm test        # no network
npm run pack    # build/package: compiled dist/ with types, for `npm pack`
```

### @motet/react

React hooks on `@motet/client`, with no UI library: `MotetProvider` (how
requests reach the API and one turn runner for the tree) with `useMotet`,
`useChat` (one conversation's messages, the reply as it streams, send, retry
and stop), `useConversations` (the person's conversation list with rename
and delete), `useLiveTurns` (every conversation with a turn in flight) and
`useThrottle` (one update per interval for a fast stream). Manage's assistant
sidebar is `useChat`; Chat Explorer follows its conversations with
`useLiveTurns` and `useThrottle`. It is also what an outside React app
installs. See [its README](packages/motet-react/README.md).

```bash
cd packages/motet-react
npm test        # renders with react-dom/server; no network
npm run pack    # packs @motet/client first, then build/package
```

### The sample app

`examples/app-on-motet/` is what an outside app looks like: its own sign-in
(a backend that signs each person's token, added to the organization as an
identity provider), a page that calls the API from the browser with
`bearerAccess`, a conversation list from `useConversations`, and a chat drawn
with `useChat` and plain elements. It reads
the two packages from `packages/` and runs against a local stack. See
[its README](examples/app-on-motet/README.md).

### @motet/ui-common

Shared React and Ant Design components and hooks for Motet's own apps, on top
of `@motet/client` and `@motet/react`.

**Hooks:**
- `useAuth` - Authentication management (JWT, SSO, API keys). Chat Explorer and Manage pass `tokenStoragePrefix: SSO_TOKEN_PREFIX` (`motet`): they share one sign-in. The SSO keys win over the saved auth state, so a new sign-in replaces the session (also in other tabs); `logout` clears the tokens, signing out both apps.
- `tabOrganization` (`enterOrganizationFromUrl`, `resolvePathOrganization`, `tabOrganizationFor`, `switchOrganization`) - The organization a tab works in: the one the address names (`/chat/<organization>`, `/manage/<organization>/...`). An address that names none is rewritten to the last used organization, else the token's first membership; one that names an organization the token does not list is refused (`usePathOrganization`, `NotInOrganizationPage`). The auth session sends the organization as `X-Motet-Organization`; switching loads the other organization's address. `useOwnOrganizations` and `organizationMenuItems` give the account menu its "Switch organization" entry (two or more organizations).
- `installAuthSession` - The one token path for an app's API requests; call it in `main.tsx` before rendering. Every same-origin `/api/` fetch with a Bearer JWT goes through it: a 401 refreshes once at `/api/v1/auth/refresh` (the HttpOnly refresh cookie, one tab at a time across the browser) and retries once, a token that got a 401 is never sent again, every request carries the tab's organization, and when the refresh fails the app's tokens are cleared, requests stop, and the browser goes to `/api/v1/auth/login` with the current page as `redirect_uri` and `prompt=login`. It never ends the identity-provider session, which other tabs share; only an explicit sign-out does (`finishRemoteLogout`). `useAuth` follows it (`sessionExpired`).
- `useConversationManager` - Conversation list, active chat, and the per-scope list cache. The cache belongs to one principal in one organization (`conversationCachePrefix`) and is cleared on sign-out. A conversation the person started, opened or writes in stays open when the server's list arrives without it (`OpenedConversations`).
- `useEventBus` - SSE event subscription
- `RecordsFeedProvider` / `useRecordsChanged` - The tab's one connection to `/api/v1/events?event_kinds=records.changed`, opened by the shell; a page names the records it shows (and Task Flow its task) and refetches when a change names them, at most every 2 s, not while the tab is hidden, and on every reconnect or resync. `live` says the feed is up, so a page polls once a minute then and at its own pace otherwise (`RecordsFeed` and `RecordsWatcher` in `src/utils/recordsFeed.ts` hold the connection and the rules)
- `useIdleSignOut` - For an app that signs an idle person out: the seconds left once its warning shows, and a callback when the time is up. It counts input (a key press, a pointer press, a wheel turn, a touch; not pointer movement) in any Motet tab of the browser, which `useAuth` stamps in every app (`useActivityStamp`, the `motet_last_activity` key). The timing logic is `utils/idleWatch.ts` (`IdleWatch`), which reads the clock at each check, so a slowed background tab or a laptop that slept is idle for as long as the clock says.

**Components:**
- `AuthModal` - Authentication credential entry
- `SignedOutPage` - Full-page sign-in landing (welcome, after logout, session expired, or signed out after a time without activity), with a Docs link (`/help`) and a pointer to `/llms.txt` for AI agents
- `TurnSources` - The Sources row under a reply (the file places and links it cites)
- `MermaidBlock` / `renderMarkdownWithMermaid` - Markdown with its Mermaid diagrams drawn (Mermaid 12). A diagram is drawn at its real width in the app's font, in a box as tall as the diagram, and shrinks only to fit; below 70% of its real width it offers Expand. In dark mode it is drawn in Mermaid's dark theme on the page's background; one whose source sets colours of its own (`style`, `classDef`, a theme) is drawn as written on a white panel. The rules are in `src/components/markdown/mermaidSizing.ts`
- `LockboxEntries` / `TokenField` / `InfoTip` - A person's lockbox as a list of accounts, each one summary line (who it acts as, how it was made, "Used by 2 tools, 1 workspace", how many ask for an OK) that opens to Connect, Replace, Disconnect and its uses grouped as Tools, Skills, Workspaces and Schedules, each with a switch or Allow, or "Not allowed" for a use the organization refuses; uses of something no longer installed fold into "N no longer installed · Forget". Explanations sit behind an info icon (`InfoTip`). Then the token form (help text, a password field, Save). Chat Explorer's Lockbox view and Manage's Credentials › Your lockbox draw the same list, ending with the tools that act as the organization (`OrganizationServers`, "as acme-bot"); every word and decision is in `src/api/lockboxRules.ts`, and no value reaches the page

**Utilities:**
- `randomId` - Generate random IDs
- `debugLog` - Development-only logging
- `buildHeaders` - Construct auth headers

**Usage:**
```typescript
import { useAuth, AuthModal, AuthState } from "@motet/ui-common";

function App {
 const { auth, handleSsoLogin, isAuthenticated } = useAuth;
 //...
}
```

## Apps

### chat-explorer (Chat Explorer)

Reference multi-surface chat UI at `/chat/`. Default channel
`surface_id=demo_chat`. Features:
- Real-time streaming chat with AI
- Conversation list scoped by agent and surface
- Memory panel (header **Memory** button): what the agents remember about you in the project, with source and date; add, edit, confirm, pin or unpin (a pinned fact is used in every chat), forget (with the older versions it replaced), and history
- "Don't remember this chat": a switch in the Conversation card title and an item in each conversation's menu; the list marks those chats
- Agent and surface pickers in the header; agents show by display name (the id on hover and in search, and beside the name only when two agents share it)
- Model picker on the composer (`provider : model` by display name, or Auto; the API id on hover and in search); key icon when the provider has an API key, unselectable when it does not. A Thinking select beside it is Off or a reasoning effort (Low to Max). Model and thinking restore per conversation. Reply and Chat costs sit at the right of that row (`formatUsd`: four decimals under a cent, two from a cent up)
- The chat's header row has a bulb toggle for whether the chat is remembered (a slashed amber bulb, "Not remembered", when it is not). Below 768 px the closed side panels take no width: a menu button and a panel button in that row open them over the thread, and text fields use 16px so iOS Safari does not zoom in
- File attachments
- Lockbox (rail view and account menu): the accounts and tokens agents use for you, each with who it acts as and what uses it, and the default for all your chats; and the card a thread shows when a tool call needs one: a plain question ("Let this chat use your GitHub account?"), one line on what yes does, the risk behind "What this allows", and Connect, Allow or Reconnect (a token is pasted in the card itself). The card is planned from the turn's `auth_required` frame (`cardPlan`, `cardBody`); its tests read `packages/motet-client/src/api/fixtures/authRequiredFrames.json`, the frames the runtime sends, which a runtime test writes and holds equal to what a turn streams
- Retrieval popover (This chat / My files / Workspace) on the composer
- Mermaid diagram rendering, in light and dark mode
- Reasoning / thinking visualization
- Full-page sign-in landing when signed out
- Expired sign-ins refresh once and carry on; when the refresh fails, polling stops and the browser goes to sign-in and back to the same page
- A turn waiting for approval shows a card above the composer (a command on your own device: Run once, Always allow, Refuse). The card follows the records feed: a request shows a few seconds after it is made, and the chat reloads when the resumed turn's rows are written

See [Chat Explorer's code and the shared UI library](../../../docs/developer_onboarding/chat-explorer-code.md), and [Chat Explorer](../../../docs/developer_onboarding/chat-explorer.md) for what the app does.

### ops-dashboard

Administration for an organization's admins, its approvers and reviewers,
and the platform operator (`/manage/`).

Features:
- **Signs an idle person out.** After 15 minutes with no input in any Motet tab of the browser the shell signs the person out (`IDLE_SIGN_OUT_MS` in `src/App.tsx`, `useIdleSignOut`), with a **Still there?** dialog for the last minute (Stay signed in, or Sign out now). It is a full sign-out, the same as the account menu's: the browser's one sign-in ends, so Chat Explorer tabs are signed out too, and the sign-in page says why. Working in a Chat Explorer tab counts as activity. An unattended page would otherwise keep refreshing, which keeps the organization's seats and its Valkey running.
- Navigation by what an admin does (`src/layout/navModel.ts`): one menu item per entry (`src/layout/LeftSidebar.tsx`), and an entry's pages as tabs above the page (`src/layout/EntryTabs.tsx`), each on its own route. **Home**; **Activity** (`/activity/runs`, `logs`, `audit`, `agent-actions`); **Oversight** (Approvals, Tool policy, Checks, Action record); **Privacy** (Settings, Cases, Support requests); **Agents** (Agents, Surfaces, Models); **Automations** (Schedules, Event handlers, Workflows); **Tools and skills** (Tools, Skills, Bundles, MCP servers, Devices, Commands); **Data** (Memory, Files, Conversations); **Credentials** (Credentials, Services, Model keys); **Cost** (Spend, Compute time, Model calls, Budgets); **Organization** (Projects, People, Settings). The platform role also gets a **Platform operator** group: **Infrastructure** (Seats, Hosts, Snapshots, Workspaces, Model profile) and **Organizations**. **Help** in the header opens the API reference and Documentation. A route from before the tabs (`/tasks`, `/vault`, `/models?tab=providers`) redirects to its tab with its query (`MOVED_ROUTES`); an entry's own route opens its first tab, Oversight's on Approvals when a request waits
- Activity's tabs share one time range (`src/api/activityRange.ts`, `src/hooks/useActivityRange.ts`): `range` in the URL (1h, 24h, 7d, 30d, all) or `since` / `until` from a link, picked in the tab bar and carried from tab to tab. With none picked, Logs open on the last hour and the rest on 24 hours. Runs and Agent actions read it as is; Audit too (a link to one task or person opens on any time); Logs read at most its last 7 days and say so. Query keys name the range (`rangeId`) and the bounds are taken when a page fetches, so a preset follows the clock without dropping loaded pages
- **Runs** is what the API and CLI call a task: the page says a run's id is the task id `motet audit task` uses. Task Flow is a run's detail and belongs to Runs
- Organization › Projects: a project's name opens its detail view (`src/pages/ProjectDetailPage.tsx`, lines from `src/api/projectDetailRules.ts`): its tool rules, approvers, provider tools, check settings, action record and reviewers, project facts and file sharing, each linking to where it is changed. Organization › People (`src/pages/PeoplePage.tsx`, rules in `src/api/peopleRules.ts`, `GET /api/v1/people`): everyone who has signed in to the organization, by name, with Admin and any other role from their last sign-in, their approver and reviewer duties (linking to Tool policy and Action record), their devices (linking to Devices), the services they connected in their Lockbox tagged Connected or Needs reconnect with how many asked-for services they have not connected (`GET /api/v1/people/services`, read only: never a value, last four, account or expiry), and when they were last and first seen; filters for admins, approvers and reviewers and a search. Read only: people and roles are managed in the identity provider, so someone added there appears after their first sign-in. Organization › Settings names the organization and links to where each organization-wide setting lives
- Cost › Spend (`src/pages/CostPage.tsx`) is the money: today's cost, requests, cache savings and tokens, the budget on one line, Who paid and cost by person. Compute time (`src/pages/ComputeTimePage.tsx`) is hours and start-ups by day and, with every organization in scope, each organization's seat time, start-ups and kept workspace storage over the window, ranked by the memory its seats held (`rankOrganizations` in `src/api/costRules.ts`); Model calls (`src/pages/ModelCallsPage.tsx`) is the latest calls, each with its key, billed amount, tokens and task. The tabs share their reads (`src/api/cost.ts`, `costKeys`) and header (`src/pages/cost/parts.tsx`)
- Cost › Budgets (`src/pages/BudgetsPage.tsx`, `src/api/budgetRules.ts`) shows the signed-in organization's budget status, a bar per limit against the alert threshold (`src/pages/cost/BudgetStatus.tsx`), and sets its daily and monthly limits and alert threshold; an empty limit removes it
- Infrastructure › Hosts (`src/pages/HostsPage.tsx`) and Snapshots (`src/pages/SnapshotsPage.tsx`) are the platform's seat hosts and warm-version inventory (`src/api/seats.ts`, `src/api/seatRules.ts`); Hosts shows, per host and summed over the active hosts, the memory the running seats may use against the host's admission limit and the memory they hold against the host's resident limit (its RAM where it has none); Seats names a lost host or a bake-stamp split in a banner that links to Hosts
- Automations: a schedule's row says what it runs (an agent, workflow, tool or command, linked), when, how its last run went, and whom it runs as; a workflow lists the schedules that run it (`src/api/automationRules.ts`); an event handler links to its bundle
- `/` lands on Home for an organization's admin, on Infrastructure › Seats for the platform role, on Approvals for an approver and on Agent actions for a reviewer. Home answers "is it working for people?" from `GET /api/v1/health` (`src/pages/HomePage.tsx`, wording in `src/api/healthRules.ts`): what needs the admin now (people who must reconnect a service, an MCP server whose tools changed since their review, a bundle that failed to start), the agents' turns, failures and slowest median reply, the runs and why the failed ones failed, agents that could not start, and approvals waiting, each linking to where to act; never seats, workers or workspaces
- Tenant pages use the organization's words (`src/api/vocabulary.ts`): Logs say where a line came from (Agents, MCP server, Bundle, Workspace), error output and blocked network requests; Cost says compute time; Credentials and Files are titled so; a bundle's raw fields sit in a Details disclosure. The platform's terms (seat, GiB-hours, golden) stay on operator pages and in tooltips
- A page says what it is for in one line under its title (`src/components/PageIntro.tsx`), with a **How this works** link to the onboarding guide where its rules are explained (`GUIDES`; Privacy, Oversight, Files and Conversations link the privacy guide). The page shows the current state; what each option does sits where it is chosen: in the Change dialog, a tooltip on the option, or a column header
- Agents shows each agent's last 7 days (turns, failures, median reply); Credentials lists the people whose lockbox entry needs reconnecting (`src/components/ReconnectCard.tsx`) above four tabs: **Your lockbox**, the admin's own entries (the shared `LockboxEntries`); **Organization accounts** (`src/pages/OrganizationLockbox.tsx`, words in `src/api/organizationLockboxRules.ts`, `GET /api/v1/lockbox/organization`), the organization's own tokens: who each acts as, "Needs you", "Used by" with a switch per server, "Shared with" the service principals installed bundles declare, servers with a key of their own; **Tool and skill secrets**, each installed bundle's own space; and **All stored credentials**; Credentials › Services (`src/pages/ServicesPage.tsx`, rules in `src/api/servicesRules.ts`, `GET /api/v1/services`) lists each service the organization's people can connect in six columns: Service (whose it is and a short description), Connect with, Sent to (the first host and "+N"), Used by (Tools and Skills), People (how many connected it and how many need to reconnect, linking to People) and Limits ("No limits" or what the organization does not allow), with **Change**: a dialog of four switches (not offered here, not for the agent's own code, not for skills, read only) saved with `PUT /api/v1/services/{service}/narrowing`; the install screen names a tools bundle's entries by their services' titles (`entryTitle`); Activity › Audit has a **Credential reads** view (each use of a person's lockbox entry: who, which entry, its kind, what used it and the project; rules in `src/api/credentialReadRules.ts`); the MCP servers gallery says when a server takes each person's own token (`gallerySignIn`); Tools and skills › Devices lists the organization's devices (owner, connected now, sandboxed or not, the owner's rule count; `src/pages/DevicesPage.tsx`); Bundles shows one state per install (installed, starting, failed to start with the reason) and MCP Servers each server's state and short last error, the workers, instances and restarts behind them for the platform role only
- An approver or reviewer who is not an admin enters Manage with only those pages: at sign-in the app reads `GET /api/v1/identity/me` and, for anyone without an admin role, the person's own grants (`GET /api/v1/identity/grants`); another route says it is not part of their access
- Pages show only the controls the reader can use (`src/components/controlRules.ts`): Bundles' Image stacks and Hot Load, MCP servers' restart / disable / enable and their seats, a schedule's worker targeting, the operator log channel and Model Profile are the platform role's
- The admin assistant (right panel) shows to the platform role only; each message names its page (`current_page`, the route without its leading slash, `activity/runs`) and the menu entry holding it, and `core.page_context` maps the route to a read (`MANAGE_PAGE_READS`)
- Organization / project controls in the header, shaped by role (`src/components/ScopeSelector.tsx`, rules in `src/components/scopeRules.ts`): a platform admin gets an organization selector ("All organizations" or one, tenant id beside the name), a project selector for the chosen organization, and a **Viewing:** chip naming what the pages act on; a tenant admin sees the organization's name and a project selector only when it has more than one active project. The shell holds the choice (`src/hooks/useScope.ts`) and mirrors it in the URL; a menu click or a link that names no scope keeps it. Pages read it from the URL (`src/api/scope.ts` `scopedUrl` / `applyScopeParams`; `scopedPath` for in-app links)
- Someone with no administrator role and no approver or reviewer grant sees only the header and a page saying Manage is for administrators (`src/components/NotAdministratorPage.tsx`); a failed identity read shows its error with Retry
- **Organization settings** (`src/pages/OrganizationSettingsPage.tsx`): the organization's projects for its admin — create, rename, disable, enable, choose who may share files; a platform admin may also delete one. The `default` project is never disabled or deleted; a line names the organization's admin access to people's data and links to Privacy. **Privacy** (`src/pages/PrivacyPage.tsx`, rules in `src/api/privacyRules.ts`), for the organization's admin: **Admin access to people's data** (`src/components/AdminDataAccessCard.tsx`) shows the setting (inside a case or with a reason, or off) with what each mode means, and changes it with a reason after a confirmation that says the change is recorded and members are told; each project's file sharing (read only); how many cases are open; **Retention** (how long each kind of record is kept, "until deleted" when it has no period, and who sets it); and **Delete all of a person's data** (files, conversations and memory facts, chosen; a reason; a confirmation that names the person and the project, says it cannot be undone and is recorded, and takes the person's name typed; works while the setting is off; shows the counts deleted). **Organizations** (`src/pages/OrganizationsPage.tsx`) is the platform admin's catalog of every organization and its projects
- Shared auth header helper (`src/api/http.ts` `getAuthHeaders` / `setLiveAuth`; uses live `useAuth` state and the `motet_*` SSO tokens Manage shares with Chat Explorer); `HttpError` / `readHttpError` carry a failed response's status and the API's reason, and React Query never retries a 4xx
- People show by name: the audit and cost APIs return a `principals` map beside rows that name principal ids, rendered by `src/components/PrincipalName.tsx` (name, else email, else a short id; email and full id on hover, copy icon for the id)
- Header user control shows display name plus organization
- Pages: Seats, Hosts, Snapshots, MCP Servers (each running, not started or disabled; a server's seat starts on its first call), Runs (Flow/JSON plus Cancel on running or suspended rows; graph colors command families; live nodes show an executing or suspended chip), Schedules, Memory (see below), Artifacts (the organization's admins: every upload in the project with name, owner, kind, size, date and shared state, searchable by name and filterable by owner; Open and Delete of another person's private file inside a covering case or with a reason (a refusal is read from the API's code: `reason_needed` asks for a reason, `admin_access_off` says the setting is off), Stop sharing; per-person totals when admin access to people's data is off; reindex for platform admins), Conversations (`src/pages/ConversationsPage.tsx`, the organization's admins: every conversation in the project with owner, agent, surface, start, last activity and a Spawned marker, never a title, filterable by owner with `?owner=`; Open (the title and transcript, read only, in a drawer), Export (a JSON file) and Delete of another person's conversation inside a covering case or with a reason; per-person totals when admin access to people's data is off), Cases (the organization's cases: open with a name, reason, people or the project and days, renew, close, each linking to what was read under it on Audit; the holder of an open case searches the covered people's files or conversations from **Search…**, where the query is recorded for each person searched, results name the file and pages or the conversation and days, and Open on a result opens it under the case), Vault, Bundles (see below), Workflows (YAML download for loaded definitions; unregister `user.*`), Models, Cost (UTC days and times, labelled; budget status "No limit" when none is set; spend by person; compute time in hours with start-ups, GiB-hours for the platform role), Audit (time window, person picked by name or email, task link to the task flow for a platform admin or to the task's commands for anyone else, logs only where a command can have lines; every read of a person's data by someone else is an access row naming the person, the basis and the case or reason, with links to the person's facts on Memory or conversations on Conversations; "Access to people's data" and "File activity" views; opening, renewing and closing a case are tagged "case"; `?taskId=`, `?commandType=`, `?subjectId=` and `?grantId=` open it filtered; it refreshes when new rows are recorded), Task Flow (platform admins only), API (ReDoc), Documentation (grouped onboarding nav with lexical search)
- Memory page (`src/pages/MemoryPage.tsx`, `src/pages/memory/`, `src/api/memoryFacts.ts`, rules in `src/api/memoryFactRules.ts`), for an organization's admins: what agents remember in the project in scope. **People** shows the project's totals and one row per person with facts, counted by kind, source and status with first and last dates, never the text. A row opens the person's drawer: their facts as rows without text, and **View** (says it is recorded in Audit; the text then shows in the drawer until it closes or the page reloads, never cached or stored), **Export** (for the person's own request; the browser saves the JSON file) and **Forget** (selected facts or all, with a confirmation naming the count and the person). Each dialog says "Recorded under case …" when one of the admin's open cases covers the person, and asks for a reason otherwise (`src/components/CaseOrReason.tsx`). When admin access to people's data is off, the drawer shows the person's counts and says why there is no list. After each, a notice links to the Audit page filtered to that person and action. A failed action (the Audit record could not be written) shows the API's message and changes nothing. **Project facts** lists, adds and forgets the facts every agent takes as true for everyone in the project. Load failures show the API's error, not an empty list. A platform admin picks an organization first
- Bundles page (`src/pages/BundlesPage.tsx`, `src/pages/bundles/`, `src/api/deploy.ts`): **Deployed bundles** lists the scope tenant's installs with their catalogs and the workers that loaded them, with undeploy. **Packages** is the install screen: for the tenant in the header scope, every package version any publisher offers that the tenant may install, one row per publisher and name (manifest and content version, published when and by whom, who may install it, hosted or not), the version the tenant runs with its `follow` (pinned or follows latest) and the last deploy's status, and the actions Install (newest or a chosen version; a platform admin may pick several tenants), Change version, Roll back (a version from the tenant's history) and Uninstall. The install and change-version confirmation lists what the chosen version's code may reach beyond its own commands and tools, in the admin's terms ("Reads and writes your tenant's memory", "Calls these tools: core.web_search, mcp.github.*", "Calls bundle sales"; a `*` entry is flagged), and for a change of version what it newly asks for or drops compared with the version the tenant runs. Each action confirms, then shows the deploy result (status, acked / failed / pending workers, note) and refreshes. A tenant holds one install per name, so a row whose name the tenant runs from another publisher says which publisher blocks it and offers to uninstall that one first. An install whose version its publisher withdrew is marked withdrawn with the reason and told to change version or roll back; a platform admin also sees each publisher's withdrawn versions and may withdraw a version with a required reason. Details opens a drawer with the install, what the installed version reaches, the live workers' reports (version, loaded / failed / waiting, error) and the history. What the actor may not do is disabled with the API's reason: a tenant's admin acts on its own tenant only; a platform admin on the tenant in scope. **Deploy (git)** and **Upload** publish a bundle, with Validate (lint-only) beside Deploy.
- Dark/light mode support
- Documentation page (`src/pages/DeveloperDocsPage.tsx`, rules in `src/api/docsRules.ts`): the pages `GET /api/v1/developer-docs` serves, by section, with search. Every heading has the id the docs site gives it, so an address or a link with `#section` opens there and a search hit opens at its matching heading; a page opened without one starts at the top. Screenshots load from `/api/v1/developer-docs/images/`, a link to a file or folder of the repository opens it in the public repository at the release's tag, and a link to another site opens in a new tab
- Signed-out landing while unauthenticated (dashboard shell is not shown)
- Every request goes through the app's auth session (`installAuthSession` in `src/main.tsx`): an expired token is refreshed once and the request retried; when the refresh fails, page polls stop and the browser goes to sign-in and back to the same page
- Pages refresh when their record changes: the shell opens the records feed for the organization in scope (`RecordsFeedProvider`), and Runs, Audit, Task Flow, Approvals, Home, Agent actions, Checks, Tool policy, Budgets, Cost, Schedules and Workflows' Run by refetch on it (`src/hooks/useRecordsRefetch.ts`), polling once a minute while it is up; on "All organizations" a platform admin has no feed and the pages keep their polls

## Development

```bash
# Start chat-explorer (default)
npm run dev

# Start ops-dashboard (runs on port 5174)
npm run dev:ops

# Build specific apps
npm run build:chat
npm run build:ops
```

### Running Ops Dashboard Locally

The ops-dashboard runs on port 5174 by default:

```bash
cd motet/interfaces/frontend
npm run dev:ops
```

Then access at: http://localhost:5174/manage/

Note: The ops-dashboard proxies API requests to `http://localhost:8000` by default
(`VITE_API_TARGET` names another API). Make sure the FastAPI backend is running.

A second dev server beside the stack's (for a branch in another worktree) runs on its
own port with live reload pointed at it:

```bash
cd motet/interfaces/frontend/apps/ops-dashboard
VITE_HMR_CLIENT_PORT=5182 npm run dev -- --port 5182
```

Sign-in redirects only to `http://localhost:8000`, so a session on another port has to
be signed in on `:8000` first.

Type check and unit tests (the role rules, and the pure rules behind Memory, Artifacts, Conversations, Cases, Privacy and Audit's access rows):

```bash
cd motet/interfaces/frontend/apps/ops-dashboard
npx tsc --noEmit -p tsconfig.json
npm test
```

## Architecture

This monorepo uses npm workspaces for dependency management. The packages
(`@motet/client`, `@motet/react`, `@motet/ui-common`) are linked automatically
during `npm install`.

Mermaid is held at version 12 by an `overrides` entry in the workspace's
`package.json` and in each app's (the apps are also installed on their own, by
the local stack's Vite containers): Ant Design X, whose `Mermaid` component
draws the diagrams, asks for Mermaid 11. The docs site draws with Mermaid 12
too, so a diagram is laid out the same in both.

Each app extends `tsconfig.base.json` and compiles the packages from their
`src` (a Vite alias and a tsconfig path per package), so a change in a package
shows in the apps without a build step.
