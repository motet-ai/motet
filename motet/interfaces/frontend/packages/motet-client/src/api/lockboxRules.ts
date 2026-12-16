/**
 * Motet Client - Lockbox Wording and Rules
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-08
 *
 * Description:
 *     What the lockbox screens say and decide, as plain functions over the
 *     API's rows: how an entry was made ("Signed in", "Token ending 4f2a"),
 *     who it acts as, when it expires, its state, which entry a project
 *     uses and which it is used in place of, what uses it ("Used by": on,
 *     off or waiting for the person to allow it), and the one action the
 *     thread card offers for a call that could not use the person's entry
 *     (Connect, Allow, Reconnect, or Give access when the agent asked for
 *     its own code). Chat Explorer's Lockbox view and
 *     card and Manage's Credentials share them, so the two say the same.
 *
 *     The screens answer the person's question at a glance and keep the
 *     explanation behind an info icon: an account's summary line
 *     (``entrySummary``, ``usedBySummary``: "Used by 2 tools, 1
 *     workspace") and its facts (``entryInfo``); its uses grouped as
 *     Tools, Skills, Workspaces and Schedules (``usedBy``'s ``group``,
 *     ``USE_GROUPS``), with uses of something no longer installed folded
 *     away to be forgotten (``gone``); the thread card's plain question,
 *     one line, and the caution behind "What this allows"
 *     (``CARD_CAUTIONS``). End-user words never say "bundle".
 *
 *     The agent's own code is three more kinds of use: one chat, one of
 *     the person's own workspaces, and all their chats in the project,
 *     each with an access level (read only, or read and write).
 *     ``usedBy`` lists them with the servers, and ``credentialsLine`` is
 *     what the Workspace view shows for the open chat: which entries its
 *     workspace's code may use, at which level, and what the person can
 *     do about each.
 *
 *     One of the person's schedules is a use too (``schedule:{id}``):
 *     code in a scheduled run uses no account until its person allows
 *     that schedule. ``usedBy`` lists it with its level, its switch and
 *     the other level, and ``cardPlan`` gives its thread card two
 *     buttons, read only and read and write. An approval given for
 *     something else than the schedule runs now (``stale``) is never
 *     shown as allowed: every screen says the schedule changed and
 *     offers to allow it again, which is sent as such
 *     (``approveChanged``). A schedule's row under Automations draws
 *     the accounts the schedule listing sends (``scheduleAccounts``): the
 *     server decides which its runs need and whether each is approved,
 *     including a run that was refused one, which the row offers the
 *     card's two buttons for, and a use the organization's switches
 *     refuse (``not_allowed``), which the row says in the organization's
 *     words with no button (``scheduleNarrowedLine``).
 *
 *     A skills bundle is one more kind of use. Its scripts act as the
 *     person at the service and never hold the entry: the workspace's
 *     network adds it. Its installed version declares a level; the person
 *     allows it at that level or holds it to read only, and the level in
 *     force is the lower of the two (``skillsUse``). "Used by" lists it
 *     with that level and its switch, and the thread's card
 *     (``skillsAllow``) names the bundle, its publisher, the hosts, the
 *     level, that the agent can run any command in that skill's
 *     workspace as the person, and that the scripts never see the value.
 *
 *     A service may take a token or a sign-in (GitHub, where the platform
 *     has its GitHub App). The connect form then leads with the sign-in
 *     and keeps the token field one click away (``signInFirst``), and the
 *     thread card offers the sign-in beside its token field
 *     (``signInBeside``). An app's sign-in reaches only where the app is
 *     installed, so a row says where it reaches now and how to install the
 *     app elsewhere (``appReach``).
 *
 *     The organization may narrow a platform service (``narrowed``): not
 *     offered here, not for the agent's own code, not for skills, read
 *     only. A row then says so in one line (``narrowedLine``), a use it
 *     refuses reads ``not_allowed`` with no switch and no Allow, a level
 *     above read is not offered while it holds the service to read, and a
 *     thread card whose ``reason`` is the organization's
 *     (``NARROWING_REASONS``) says so and has no button. An MCP server or a
 *     tools bundle is never narrowed.
 *
 *     A skills bundle, or a tools bundle whose manifest names scopes for
 *     the entry, can need scopes the person's sign-in does not hold
 *     (``needs_scopes``). The card then offers Reconnect for the scopes
 *     the service's sign-in offers (``required_scopes``), and with none
 *     of those it has no button and says the sign-in does not offer them,
 *     naming the skill or the tools bundle that needs them.
 *
 * Dependencies:
 *     - ./lockbox: the rows' types
 *
 * Usage:
 *     madeBy(row)                    // "Token ending 4f2a"
 *     actsAs(row)                    // "as ada-lovelace"
 *     expiryWords(row, Date.now())   // "expires in 12 days"
 *     usedBy(row, projectId)         // [{ consumer: "mcp:github", title: "GitHub", status: "waiting" }]
 *     narrowedLine(row)              // "Your organization doesn't let the agent's own code use GitHub."
 *     cardPlan(msg.meta.auth_required)   // { action: "connect", kind: "token", button: "Connect GitHub", ... }
 *     skillsUse(asker, use)          // { status: "on", level: "read", asksMore: false }
 *     skillsAllow(plan, asker)       // { heading, message, button: "Allow gh-skills", access: "write", readOnly: {...} }
 *     scheduleAccounts(schedule)     // [{ entry: "github", status: "refused", line: "Its run on Fri 20 Nov, 09:00 …" }]
 *     credentialsLine(entries, { projectId, conversationId, attachedWorkspaceId: "", agentAccounts: true })
 *     // { offered: true, scope: "chat", rows: [{ entry: "github", status: "granted", access: "read", ... }] }
 *
 * Notes:
 *     - Nothing here holds or shows a value: the API never returns one.
 *     - A sign-in's ``expires_at`` is its access token's, which the
 *       platform refreshes, so only a token's expiry is shown.
 *     - The card's kind is the answer's. An answer that names none is a
 *       sign-in's only when it names where the sign-in starts
 *       (``authorization_endpoint``); otherwise the kind is unknown and the
 *       card asks the lockbox what the service takes (``resolveCardKind``).
 *       A service that takes a token is never offered a sign-in button.
 *     - "Used by" offers only the servers the API says ask for the entry
 *       (``asked_by``), and a use already stored for a server that no
 *       longer does, so it can still be switched off.
 *     - "Used by" lists a chat or a workspace by its name, cut to fit a
 *       row, while its use is on; one that is switched off is listed only
 *       when it is a chat taken out of the use for all chats.
 *     - A card whose use is the agent's own code (the agent asked for an
 *       account for a command it ran) gives that chat's code the entry,
 *       read only, with its one action. One the agent asked for after a
 *       command was refused for its level (``reason`` ``access_level``,
 *       ``access`` ``write``) raises that code's own use to read and write
 *       instead, with "Allow read and write for this chat".
 *     - The use for all the person's chats is read only (the server
 *       refuses write for it): its "Used by" row and a chat it covers say
 *       so, and say a chat is given read and write on its own.
 *     - A skills bundle whose installed version declares more than the
 *       person answered for (``asked``) waits for an Allow again; a switch
 *       keeps its levels and is not an answer. The server refuses a level
 *       above the declared one, whatever a screen sends.
 *     - A chat's own use decides for that chat, switched off included;
 *       with none, the use for all chats does. One of the person's own
 *       workspaces has only its own use, which holds in every chat it is
 *       attached to. The server decides the same way; this is what the
 *       screens show before they ask. A schedule's accounts are not
 *       worked out here at all: the listing sends them.
 */
import {
  type AccessLevel,
  type EntryKind,
  type LockboxAsker,
  type LockboxEntry,
  type LockboxNarrowing,
  type LockboxReplacedEntry,
  type LockboxUse,
  type OrganizationServer,
  acceptsSignIn,
} from "./lockbox.ts";

/** What the Lockbox view says it is, above the list: one line, with the rest behind its info icon. */
export const LOCKBOX_INTRO = "The accounts and tokens agents use for you.";
/** What the Lockbox's info icon says. */
export const LOCKBOX_ABOUT =
  "Once something is saved here, nobody gets its value back: not an agent, not an admin, not you. An entry "
  + "serves all your projects unless you make it for one. Open an account to see what uses it and change that.";

export const SCOPE_ALL_PROJECTS = "All my projects";
export const SCOPE_THIS_PROJECT = "Only this project";

type Made = Pick<LockboxEntry, "kind" | "last4"> | Pick<LockboxReplacedEntry, "kind" | "last4">;

/** How an entry was made: signed in, or a token and the four characters the lockbox keeps for it. */
export function madeBy(row: Made): string {
  if (row.kind === "sign_in") return "Signed in";
  if (row.kind === "token") return row.last4 ? `Token ending ${row.last4}` : "Token";
  return "";
}

/** Who an entry acts as, where its provider named an account. */
export function actsAs(row: { account?: string }): string {
  return row.account ? `as ${row.account}` : "";
}

const DAY_MS = 86_400_000;

/** When a token expires, in days from ``now``; empty for a sign-in and for a token with no expiry. */
export function expiryWords(row: { kind: EntryKind | ""; expires_at?: string | null }, now: number): string {
  if (row.kind !== "token" || !row.expires_at) return "";
  // The API's times are UTC without a zone.
  const at = Date.parse(/[zZ]|[+-]\d\d:?\d\d$/.test(row.expires_at) ? row.expires_at : `${row.expires_at}Z`);
  if (Number.isNaN(at)) return "";
  if (at <= now) return "expired";
  const days = Math.floor((at - now) / DAY_MS);
  if (days === 0) return "expires today";
  return days === 1 ? "expires in 1 day" : `expires in ${days} days`;
}

const RECONNECT_REASONS: Record<string, string> = {
  refresh_refused: "its provider refused to renew the sign-in",
  validation_failed: "its provider no longer accepts it",
  check_failed: "its provider no longer accepts it",
  expired: "it expired",
  unreadable: "it could not be read",
  organization_changed_service: "your organization changed where it signs in",
};

/** What a token says for ``organization_changed_service``: a token is held only to the service's generation, so the
 *  organization removed the service and added it again under its id (a sign-in is held to where it signs in). */
const TOKEN_SERVICE_CHANGED = "your organization removed this service and added it again";

/** Why an entry needs reconnecting, in words; ``kind`` is the entry's (a token's reasons are a token's). */
export function reconnectWords(reason: string, kind?: string): string {
  if (reason === SERVICE_CHANGED_REASON && kind === "token") return TOKEN_SERVICE_CHANGED;
  return RECONNECT_REASONS[reason] ?? "it stopped working";
}

/** Which projects an entry serves. */
export function scopeWords(row: { scope: string }): string {
  if (row.scope === "organization") return SCOPE_ALL_PROJECTS;
  return row.scope === "project" ? SCOPE_THIS_PROJECT : "";
}

/** The entry's facts on one line: who it acts as, how it was made, its expiry and which projects it serves. */
export function entryFacts(row: LockboxEntry, now: number): string[] {
  return [actsAs(row), madeBy(row), expiryWords(row, now), scopeWords(row)].filter(Boolean);
}

/** What an account's summary line says of it: who it acts as, how it was made and a token's expiry. */
export function entrySummary(row: LockboxEntry, now: number): string {
  return [actsAs(row), madeBy(row), expiryWords(row, now)].filter(Boolean).join(" · ");
}

/**
 * What an account's info icon says, one fact a line: which projects it serves, whose service it is and where it
 * is sent, the organization's narrowing, where an app's sign-in reaches, and that a sign-in is offered in place
 * of a token. The summary line and the uses answer the rest.
 */
export function entryInfo(row: LockboxEntry): string[] {
  const reach = row.state !== "needs_connection" && row.kind === "sign_in" ? appReach(row) : null;
  return [
    row.state !== "needs_connection" ? scopeWords(row) : "",
    row.replaces ? REPLACEMENT_NOTES.own : "",
    addedByLine(row),
    narrowedLine(row),
    reach && !reach.warn ? reach.line : "",
    signInOfferedLine(row),
    row.state === "needs_connection" ? row.description : "",
  ].filter(Boolean);
}

/** The replaced entry's facts on one line (it always serves all projects). */
export function replacedFacts(replaced: LockboxReplacedEntry, now: number): string[] {
  return [actsAs(replaced), madeBy(replaced), expiryWords(replaced, now), SCOPE_ALL_PROJECTS].filter(Boolean);
}

/** What the two rows say when a project's own entry is used in place of the one for all projects. */
export const REPLACEMENT_NOTES = {
  own: "This project uses it in place of your entry for all your projects.",
  replaced: "Not used in this project: this project's own entry is used in its place.",
} as const;

/** What "Add a connection" is called, and what the list says when it holds nothing yet. */
export const ADD_A_CONNECTION = "Add a connection";
export const NOTHING_LISTED = "Nothing in this organization asks for one of your accounts yet.";

/**
 * A person's lockbox as two lists. ``shown`` are the services it lists: the ones they have an entry for or
 * that something installed asks for (``listed``), and the ones they picked to add in this view (``added``).
 * ``addable`` are the rest, which "Add a connection" offers, by title. An answer that does not say lists the
 * service.
 */
export function lockboxList(
  entries: LockboxEntry[], added: readonly string[] = [],
): { shown: LockboxEntry[]; addable: LockboxEntry[] } {
  const shown = entries.filter((row) => row.listed !== false || added.includes(row.entry));
  const addable = entries.filter((row) => !shown.includes(row))
    .sort((a, b) => a.title.localeCompare(b.title));
  return { shown, addable };
}

/**
 * The one line a row of a service the organization defined says of whose it is, where a person signs in and where
 * its codes and refresh tokens go for a sign-in of its own, and where a token for it goes ("Added by acme · signs in
 * at login.crm.example · tokens from auth.crm.example · sent to api.crm.example"); "" for a platform service.
 */
export function addedByLine(row: Pick<LockboxEntry, "added_by" | "sent_to" | "signs_in_at" | "tokens_at">): string {
  if (!row.added_by) return "";
  const parts = [`Added by ${row.added_by}`];
  if (row.signs_in_at && (!row.tokens_at || row.tokens_at === row.signs_in_at)) {
    parts.push(row.tokens_at ? `signs in and gets its tokens at ${row.signs_in_at}` : `signs in at ${row.signs_in_at}`);
  } else if (row.signs_in_at) {
    parts.push(`signs in at ${row.signs_in_at}`, `tokens from ${row.tokens_at}`);
  }
  const hosts = row.sent_to ?? [];
  if (hosts.length) parts.push(`sent to ${hosts.join(", ")}`);
  return parts.join(" · ");
}

/** The heading of the tools that act as the organization, under a person's own entries. */
export const ORGANIZATION_SERVERS_HEADING = "Tools that act as your organization";

/** What a person reads of a server that acts as the organization: whose name its actions carry, whoever calls it. */
export function organizationServerLine(server: Pick<OrganizationServer, "title" | "service_title" | "account">): string {
  if (!server.account) {
    return `${server.title} acts as your organization at ${server.service_title}, whoever uses it. `
      + "Your organization hasn't set up its account for it yet.";
  }
  return `${server.title} acts as ${server.account} at ${server.service_title}, your organization's account, `
    + "whoever uses it. Your own accounts are not used for it.";
}

/** The tag beside a service the organization defined: whose it is ("from acme"); "" for a platform service. */
export function fromTag(row: Pick<LockboxEntry, "added_by">): string {
  return row.added_by ? `from ${row.added_by}` : "";
}

/** What "Add a connection" offers for a service: its title, and who added it when the organization did. */
export function addOptionLabel(row: Pick<LockboxEntry, "title" | "added_by">): string {
  return row.added_by ? `${row.title} (added by ${row.added_by})` : row.title;
}

/** What a use allowed before the organization changed where its service sends the credential says. */
export function serviceChangedNote(title: string): string {
  return `${serviceChangedWords(title)} since you allowed this, so it uses nothing until you allow it again.`;
}

/** Why a use or a sign-in waits for the person after the organization changed its own service (the server's
 *  ``REASON_SERVICE_CHANGED``). */
export const SERVICE_CHANGED_REASON = "organization_changed_service";

/** The server's ``SERVICE_CHANGED_WORDS``: what the organization changed, for a service's title. */
export function serviceChangedWords(title: string): string {
  return `Your organization changed where ${title} is sent`;
}

/** The button that allows such a use again. */
export const ALLOW_AGAIN = "Allow again";

/** How the service takes an entry: a token to paste, a sign-in, or either. */
export function takesToken(row: Pick<LockboxEntry, "kinds">): boolean {
  return row.kinds.includes("token");
}

/**
 * Whether the connect form leads with the sign-in: a service that takes both kinds offers its sign-in first (it
 * expires and renews by itself, and nobody makes or copies a token), with the token field one click away.
 */
export function signInFirst(row: Pick<LockboxEntry, "kinds">): boolean {
  return acceptsSignIn(row) && takesToken(row);
}

export const PASTE_A_TOKEN_INSTEAD = "Paste a token instead";
export const SIGN_IN_INSTEAD = "Sign in instead";
export const INSTALL_APP = "Install the app on an account or organization";

const REPOSITORIES: Record<string, string> = { all: "all repositories", selected: "selected repositories" };

/**
 * What an app's sign-in reaches, for a row that has one (``sign_in_reach``): the accounts it reaches now, when the
 * provider named them, else the template's sentence. ``install`` is the line under it: where to install the app on
 * another account or organization, and that an organization's owners approve that. Empty for any other row.
 */
export function appReach(
  row: Pick<LockboxEntry, "kind" | "state" | "sign_in_reach" | "install_url" | "installations">,
): { line: string; warn: boolean; install: string } {
  if (!row.sign_in_reach) return { line: "", warn: false, install: "" };
  const install = row.install_url
    ? "Install it on another account or organization to reach its repositories. An organization's owners approve "
      + "the install, or are asked to."
    : "";
  const connected = row.kind === "sign_in" && row.state === "connected";
  const found = connected ? row.installations : null;
  if (!found) return { line: row.sign_in_reach, warn: false, install };
  if (found.length === 0) {
    return {
      line: "Your sign-in reaches no repositories yet: the app is not installed anywhere you can use it.",
      warn: true, install,
    };
  }
  const places = found.map((item) => {
    const which = REPOSITORIES[item.repositories];
    return which ? `${item.account} (${which})` : item.account;
  });
  const listed = places.length > 1 ? `${places.slice(0, -1).join(", ")} and ${places[places.length - 1]}` : places[0];
  return { line: `Reaches ${listed}, where the app is installed.`, warn: false, install };
}

/**
 * Whether the thread card offers the service's sign-in beside the token field: the card would draw the token
 * field, and the lockbox says the platform offers a sign-in for the service too.
 */
export function signInBeside(body: CardBody, kinds: EntryKind[] | null | undefined): boolean {
  return body === "token" && Boolean(kinds?.includes("sign_in"));
}

/**
 * The line under a connected token of a service that also takes a sign-in (GitHub with the platform's GitHub App):
 * the sign-in sits behind Replace, so the row says it is there. Empty for any other row.
 */
export function signInOfferedLine(row: Pick<LockboxEntry, "kinds" | "kind" | "state" | "title">): string {
  if (!signInFirst(row) || row.kind !== "token" || row.state !== "connected") return "";
  return `You can sign in to ${row.title} in place of this token: Replace, then Sign in to ${row.title}. `
    + "A sign-in renews by itself.";
}

/** The one verb on an entry's main button. */
export function connectVerb(row: Pick<LockboxEntry, "state">): "Connect" | "Reconnect" | "Replace" {
  if (row.state === "needs_reconnect") return "Reconnect";
  return row.state === "connected" ? "Replace" : "Connect";
}

/**
 * Where a use is listed under an account: tools (an MCP server or a tools bundle), skills (a skills bundle),
 * workspaces (the agent's own code in a chat, in one of the person's own workspaces, or in all their chats), and
 * schedules. ``gone`` is a use of a server or a bundle that no longer asks for the account: it is folded into
 * one line ("1 no longer installed · Forget").
 */
export type UseGroup = "tools" | "skills" | "workspaces" | "schedules" | "gone";

/** The groups in the order a Lockbox lists them, with their headings. */
export const USE_GROUPS: { group: Exclude<UseGroup, "gone">; title: string; one: string; many: string }[] = [
  { group: "tools", title: "Tools", one: "tool", many: "tools" },
  { group: "skills", title: "Skills", one: "skill", many: "skills" },
  { group: "workspaces", title: "Workspaces", one: "workspace", many: "workspaces" },
  { group: "schedules", title: "Schedules", one: "schedule", many: "schedules" },
];

export type UsedByRow = {
  consumer: string;
  title: string;
  /** Where the row is listed. */
  group: UseGroup;
  /** A short tag beside its name: who published it ("by acme") or the host its code reaches. */
  tag?: string;
  /** The level the use has now, drawn as a pill, for a use that has a level and is on. */
  level?: AccessLevel;
  /** A switch that asks before it turns on: the question and what it says. */
  confirmOn?: { title: string; text: string };
  /** For a row that sums up uses the screen cannot name: how many it stands for. */
  count?: number;
  /** True for the default for all chats offered while it is off: something the person may turn on, not a use. */
  offer?: boolean;
  /**
   * ``on``: allowed and in use. ``off``: allowed once, switched off. ``waiting``: it asks, and the person has not
   * allowed it here, or allowed a schedule for something else than it runs now. ``not_allowed``: the
   * organization does not allow this use; nothing the person does changes it, so it has no switch.
   */
  status: "on" | "off" | "waiting" | "not_allowed";
  /**
   * What the row's info icon says: for a bundle, who published it and where its code can send the value or act
   * as the person; for the agent's own code or a schedule, what its level means. Absent for an MCP server.
   */
  note?: string;
  /** The access level switching this use on sends: a use by the agent's own code is switched on read only. */
  onAccess?: AccessLevel;
  /** The access level Allow sends: a skills bundle is allowed at the level its installed version declares. */
  allowAccess?: AccessLevel;
  /** What the Allow button says when it is not a first Allow: a schedule that changed is allowed again. */
  allowLabel?: string;
  /** True when Allow approves what a schedule runs now, after it changed: the request says so. */
  approveChanged?: boolean;
  /** For a skills bundle that may write: the other level the person can pick, and the button that picks it. */
  levelChange?: { label: string; access: AccessLevel };
  /** True for a row that sums up uses the screen cannot name: it has no switch. */
  summary?: boolean;
};

const CHAT_PREFIX = "conversation:";
const WORKSPACE_PREFIX = "workspace:";
/** The use that lets the agent's own code use an entry in all the person's chats in a project. */
export const ALL_CHATS_CONSUMER = "conversations";
export const ALL_CHATS_TITLE = "All my chats in this project";

/** The use of one chat's own workspace. */
export function chatConsumer(conversationId: string): string {
  return `${CHAT_PREFIX}${conversationId}`;
}

/** The use of one of the person's own workspaces, in every chat it is attached to. */
export function workspaceConsumer(workspaceId: string): string {
  return `${WORKSPACE_PREFIX}${workspaceId}`;
}

/** The chat a use names (``conversation:{id}``); "" for any other. */
export function consumerChat(consumer: string): string {
  return consumer.startsWith(CHAT_PREFIX) ? consumer.slice(CHAT_PREFIX.length) : "";
}

/** The workspace a use names (``workspace:{id}``); "" for any other. */
export function consumerWorkspace(consumer: string): string {
  return consumer.startsWith(WORKSPACE_PREFIX) ? consumer.slice(WORKSPACE_PREFIX.length) : "";
}

/** Whether a use is the agent's own code: a chat's, a workspace's, or the one for all chats. */
export function isAgentCode(consumer: string): boolean {
  return consumer === ALL_CHATS_CONSUMER || !!consumerChat(consumer) || !!consumerWorkspace(consumer);
}

/** An access level in the person's words. A use that names none is read only. */
export function accessWords(access: string | undefined | null): "read only" | "read and write" {
  return access === "write" ? "read and write" : "read only";
}

/** The button that allows a use at a level, where a screen offers both: a schedule's, or a skills bundle held to read. */
export const ALLOW_AT: Record<AccessLevel, string> = { read: "Allow read only", write: "Allow read and write" };

/** The button that moves a use that is on to its other access level, from the level it has now. */
export function levelChange(level: string | undefined | null): { label: string; access: AccessLevel } {
  return level === "write" ? { label: "Make it read only", access: "read" } : { label: ALLOW_AT.write, access: "write" };
}

/** Where a use by the agent's own code holds, in the person's words: one of their own workspaces, or a chat. */
export function codePlace(consumer: string): "this chat" | "this workspace" {
  return consumerWorkspace(consumer) ? "this workspace" : "this chat";
}

/** The button that gives the agent's own code an entry, in the Workspace view and on the thread's card. */
export const GIVE_ACCESS = "Give access";

/** What the person is asked before the agent's own code is given an entry (the card's heading; a question on a confirmation). */
export function grantQuestion(title: string, place: string): string {
  return `Let ${place} use your ${title} account`;
}

/** The question before the agent's own code in a chat or a workspace is raised to read and write. */
export function raiseQuestion(title: string, place: string): string {
  return `Let ${place} change things on ${title} as you`;
}

/** The button that raises the agent's own code in a chat or a workspace to read and write. */
export function raiseButton(place: string): string {
  return `Allow read and write for ${place}`;
}

/** Why the agent asked for read and write (an answer's ``reason``): a command was refused for its level. */
export const ACCESS_LEVEL_REASON = "access_level";

/**
 * What the screens say of the use for all the person's chats: it stays read only, and where one chat is given
 * read and write. The server refuses write for it.
 */
/** The server's ``ALL_CHATS_ONE_CHAT_WORDS``: how one chat gets read and write (``lockboxRules.json``). */
export const ALL_CHATS_ONE_CHAT =
  "One chat is given read and write on its own, from its Workspace view or when the agent asks there.";
export const ALL_CHATS_READ_ONLY = `Read only in every chat. ${ALL_CHATS_ONE_CHAT}`;

/** What names a chat or a workspace on a screen, by id: the chats and workspaces the screen knows. */
export type UseNames = {
  chats?: Record<string, string>; workspaces?: Record<string, string>; schedules?: Record<string, string>;
};

const NAME_MAX = 48;

/** A chat's or a workspace's name cut to fit a row: a chat's title can be its whole first message. */
function shortName(name: string): string {
  const flat = name.replace(/\s+/g, " ").trim();
  return flat.length > NAME_MAX ? `${flat.slice(0, NAME_MAX - 1).trimEnd()}…` : flat;
}

/** The title and kind of a use by the agent's own code; undefined for a server's or a bundle's. */
function agentCodeTitle(
  consumer: string, names: UseNames,
): { title: string; kind: "chat" | "all_chats" | "workspace" } | undefined {
  if (consumer === ALL_CHATS_CONSUMER) return { title: ALL_CHATS_TITLE, kind: "all_chats" };
  const chat = consumerChat(consumer);
  if (chat) return { title: names.chats?.[chat] ? `Chat: ${shortName(names.chats[chat])}` : "A chat", kind: "chat" };
  const workspace = consumerWorkspace(consumer);
  if (workspace) {
    const named = names.workspaces?.[workspace];
    return { title: named ? `Workspace: ${shortName(named)}` : "One of your workspaces", kind: "workspace" };
  }
  return undefined;
}

const SCHEDULE_PREFIX = "schedule:";

/** The schedule a use names (``schedule:{id}``): the person's approval of that schedule's runs; "" for any other. */
export function consumerSchedule(consumer: string): string {
  return consumer.startsWith(SCHEDULE_PREFIX) ? consumer.slice(SCHEDULE_PREFIX.length) : "";
}

/** The use that is the person's approval of one schedule's runs. */
export function scheduleConsumer(scheduleId: string): string {
  return `${SCHEDULE_PREFIX}${scheduleId}`;
}

/** One account a schedule's runs need, as the schedule listing sends it (computed once, on the server). */
export type ScheduleAccount = {
  entry: string;
  title: string;
  /** What the entry reaches from a workspace, in words: "`gh` and `git` to github.com". */
  reaches: string;
  /**
   * ``allowed``: what a fire is given now, at ``access`` (the level in force). ``off``: they switched that off.
   * ``changed``: they allowed it for something else than it runs now, or before the organization changed where
   * its service sends the account (``reason`` ``organization_changed_service``), so its runs have no account until
   * they allow it again (``stale``). ``refused``: a run of what it runs now was refused the account (at ``refused_at``) and the schedule
   * was never allowed. ``waiting``: the chat the schedule runs in lets its code act as them, and this schedule was
   * never allowed. ``not_allowed``: the organization does not allow the use its runs ask through (``reason``), so
   * nothing the person allows gives them the account.
   */
  status: "allowed" | "off" | "changed" | "refused" | "waiting" | "not_allowed";
  approved: boolean;
  /** The level in force; read for a row with nothing in force, which is what Allow starts at. */
  access: AccessLevel;
  stale: boolean;
  /** When the refused run ran, for ``refused``; null otherwise. */
  refused_at: string | null;
  /** For ``not_allowed``: one of ``NARROWING_REASONS``; for ``changed``, ``organization_changed_service`` when the
   *  organization changed its service; "" or absent otherwise. */
  reason?: string;
};

/** What a schedule's row says of one account its runs need, and what its buttons write. */
export type ScheduleAccountRow = Pick<ScheduleAccount, "entry" | "title" | "status" | "access" | "reason"> & {
  /** The use this row's buttons write: the schedule's. */
  consumer: string;
  /** What the row says beside the account's name, at a glance; "" for an allowed one, which shows its level. */
  label: string;
  /** The row in full, for its info icon. */
  line: string;
};

/** The two buttons a schedule's account row offers to allow it, by level. */
export const SCHEDULE_LEVEL_BUTTONS: Record<AccessLevel, string> = { read: "Read only", write: "Read and write" };

/** What a schedule's row says of a run that was refused an account; ``ranAt`` is when it ran, in words. */
export function scheduleRefusedLine(title: string, reaches: string, ranAt: string): string {
  return `Its run ${ranAt} could not use your ${title} account: ${reaches} act as nobody in its runs until you allow this schedule.`;
}

/** A time a refused run ran, in words, when the screen gives no formatter of its own. */
function ranAtWords(iso: string): string {
  const at = new Date(iso);
  return Number.isNaN(at.getTime()) ? "earlier" : `on ${at.toLocaleString(undefined, {
    weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit",
  })}`;
}

/**
 * The accounts a schedule's row shows, from what the server sent (``accounts``): it decides which accounts the
 * runs need and whether each is approved, and this only puts each in words. A row the server sent no accounts for
 * (another person's schedule, one that cannot fire, or a Lockbox that could not be read) shows none.
 */
export function scheduleAccounts(
  schedule: { schedule_id: string; accounts?: ScheduleAccount[] | null },
  ranAt: (iso: string) => string = ranAtWords,
): ScheduleAccountRow[] {
  const consumer = scheduleConsumer(schedule.schedule_id);
  return (schedule.accounts ?? []).map((account) => {
    const { entry, title, reaches, status } = account;
    const access: AccessLevel = status === "allowed" && account.access === "write" ? "write" : "read";
    const ran = account.refused_at ? ranAt(account.refused_at) : "earlier";
    const label = {
      allowed: "",
      off: "Off: needs your OK",
      changed: account.reason === SERVICE_CHANGED_REASON
        ? "Your organization changed it: needs your OK again" : "Changed since you allowed it: needs your OK again",
      refused: `Refused a run ${ran}: needs your OK`,
      waiting: "Needs your OK",
      not_allowed: account.reason === "organization_services_unknown"
        ? "Can't be checked just now" : "Not allowed by your organization",
    }[status];
    const line = {
      allowed: `${reaches} act as you in its runs, ${accessWords(access)}.`,
      off: `${title} is off for this schedule's runs.`,
      changed: account.reason === SERVICE_CHANGED_REASON
        ? scheduleServiceChangedLine(title, reaches) : scheduleChangedLine(reaches),
      refused: scheduleRefusedLine(title, reaches, ran),
      waiting: `Its runs have no ${title} account: ${reaches} act as nobody there until you allow this schedule.`,
      not_allowed: scheduleNarrowedLine(account.reason, title),
    }[status];
    return { entry, title, status, access, consumer, label, line, reason: account.reason ?? "" };
  });
}

/** What a schedule's row says of an account it was allowed before the organization changed where the service sends
 *  it. */
export function scheduleServiceChangedLine(title: string, reaches: string): string {
  return `${serviceChangedWords(title)} since you allowed this schedule: ${reaches} act as nobody in its runs until you `
    + "allow it again.";
}

/** Why a schedule's account waits for an Allow again, in a few words: what it runs, or the organization's service. */
export function scheduleChangedWhy(row: Pick<ScheduleAccountRow, "reason" | "title">): string {
  return row.reason === SERVICE_CHANGED_REASON
    ? `${serviceChangedWords(row.title)} since you allowed it.` : "What it runs has changed since you allowed it.";
}

/**
 * What a schedule's row says of an account the organization does not allow its runs to use: the organization's
 * words, and that nothing allowed here changes it (no button follows).
 */
export function scheduleNarrowedLine(reason: string | undefined | null, title: string): string {
  const words = narrowingWords(reason, title) || `Your organization doesn't allow this use of ${title}.`;
  if (reason === "organization_services_unknown") return words;
  return `${words} Its runs can't use your ${title} account, whatever you allow here.`;
}

/** What a schedule's row says of an account it was allowed for something else than it runs now. */
export function scheduleChangedLine(reaches: string): string {
  return `What this schedule runs has changed since you allowed it: ${reaches} act as nobody in its runs until you allow it again.`;
}

/** What the Lockbox says of a schedule the person allowed for something else than it runs now. */
export function scheduleChangedNote(title: string): string {
  return `What this schedule runs has changed since you allowed it, so its runs do not use your ${title} account. Allow it again only if you want what it runs now to act as you.`;
}

/** The buttons that allow a schedule again after it changed, by level. */
export const SCHEDULE_ALLOW_AGAIN: Record<AccessLevel, string> = {
  read: "Allow again, read only", write: "Allow again, read and write",
};

/** What a person is told before a schedule's runs are allowed to read and write with nobody watching. */
export const SCHEDULE_WRITE_WARNING = "Nobody is watching a scheduled run. Allow read and write only for what you would let it change on its own.";

/** What the Lockbox says of a schedule the person allowed to use an entry, at a level. */
export function scheduleNote(access: string | undefined | null): string {
  return `Code in this schedule's runs acts as you, ${accessWords(access)}. Nobody is watching a scheduled run.`;
}

const BUNDLE_PREFIX = "bundle:";

/** The bundle a use names (``bundle:{bundle}``); "" for an MCP server's. */
export function consumerBundle(consumer: string): string {
  return consumer.startsWith(BUNDLE_PREFIX) ? consumer.slice(BUNDLE_PREFIX.length) : "";
}

/** Where a bundle's code can send an entry's value, in the person's words. */
export function bundleSendsTo(hosts: string[] | undefined): string {
  return hosts && hosts.length ? `Its code can send it only to ${hosts.join(", ")}.` : "Its code reaches no network.";
}

/**
 * What the Lockbox says of a bundle that uses an entry: its publisher, where its code can send the value, and
 * that switching it off stops its next read while a value it already holds works until the service ends it.
 */
export function bundleNote(asker: Pick<LockboxAsker, "publisher" | "hosts">, service: string): string {
  const by = asker.publisher ? `Tools published by ${asker.publisher}. ` : "";
  return `${by}${bundleSendsTo(asker.hosts)} Switching it off stops its next use; a value it already holds works until ${service} ends it.`;
}

/** "a", "a and b", "a, b and c". */
function listed(names: string[]): string {
  return names.length <= 1 ? names.join("") : `${names.slice(0, -1).join(", ")} and ${names[names.length - 1]}`;
}

type SkillsAsker = Pick<LockboxAsker, "bundle_type" | "access" | "publisher" | "hosts">;

/** Whether an asker is a skills bundle: its scripts act with the entry and never hold it. */
export function isSkillsBundle(asker: Pick<LockboxAsker, "bundle_type"> | undefined | null): boolean {
  return asker?.bundle_type === "skills";
}

const LEVELS: AccessLevel[] = ["read", "write"];
const rank = (level: string | undefined | null) => LEVELS.indexOf(level as AccessLevel);

/** The level a skills bundle's installed version declares; one that names none a screen knows is read as write. */
export function declaredLevel(asker: Pick<LockboxAsker, "access">): AccessLevel {
  return asker.access === "read" ? "read" : "write";
}

/**
 * A skills bundle's use, from what its installed version declares and what the person allowed: on at the lower
 * of the two levels, off, or waiting for an Allow (never allowed here, or the version declares more than the
 * person answered for, ``asksMore``). The server decides the same way.
 */
export function skillsUse(
  asker: Pick<LockboxAsker, "access">, use: LockboxUse | undefined,
): { status: UsedByRow["status"]; level: AccessLevel; asksMore: boolean } {
  const declared = declaredLevel(asker);
  if (!use || !use.allowed) return { status: "waiting", level: declared, asksMore: false };
  if (!use.on) return { status: "off", level: LEVELS[Math.max(0, Math.min(rank(declared), rank(use.access)))], asksMore: false };
  if (rank(declared) > rank(use.asked) || rank(use.access) < 0) return { status: "waiting", level: declared, asksMore: true };
  if (use.in_force !== undefined && use.in_force !== null) {
    // The server's level in force: a version that declares no level a screen knows is in force at nothing.
    return use.in_force ? { status: "on", level: use.in_force, asksMore: false }
      : { status: "waiting", level: declared, asksMore: true };
  }
  return { status: "on", level: LEVELS[Math.min(rank(declared), rank(use.access))], asksMore: false };
}

/** What a skills bundle does with an entry, said wherever a person allows it: the same words on every screen. */
export const SKILLS_ANY_COMMAND = "The agent can run any command in that skill's workspace as you, not only the skill's own scripts.";
export const SKILLS_NEVER_SEE = "Its scripts never see the value: the workspace's network adds it on the way out.";

/** Where a skills bundle acts as the person, and at which level. */
function skillsReach(asker: SkillsAsker, level: AccessLevel): string {
  const hosts = asker.hosts ?? [];
  return `Its skills act as you${hosts.length ? ` at ${listed(hosts)}` : ""}, ${accessWords(level)}.`;
}

/**
 * What the Lockbox says of a skills bundle that uses an entry: its publisher, where it acts as the person and at
 * which level, that the agent can run any command there as them, and that the scripts never see the value.
 */
export function skillsBundleNote(asker: SkillsAsker, level: AccessLevel, asksMore = false): string {
  const by = asker.publisher ? `Skills published by ${asker.publisher}. ` : "";
  const more = asksMore ? `It now asks for ${accessWords(declaredLevel(asker))} access. ` : "";
  return `${by}${more}${skillsReach(asker, level)} ${SKILLS_ANY_COMMAND} ${SKILLS_NEVER_SEE} Switching it off stops its next command.`;
}

/** The tag a bundle's row carries: its publisher, else the first host it reaches. */
function askerTag(asker: Pick<LockboxAsker, "publisher" | "hosts">): string {
  if (asker.publisher) return `by ${asker.publisher}`;
  const hosts = asker.hosts ?? [];
  return hosts.length ? (hosts.length > 1 ? `${hosts[0]} +${hosts.length - 1}` : hosts[0]) : "";
}

/** One row for the uses by the agent's own code that are on, for a screen that cannot name a chat. */
function agentCodeSummary(uses: LockboxUse[]): UsedByRow | undefined {
  const on = uses.filter((use) => use.allowed && use.on && isAgentCode(use.consumer));
  if (!on.length) return undefined;
  const count = (n: number, one: string, many: string) => (n === 1 ? `1 ${one}` : `${n} ${many}`);
  const chats = on.filter((use) => consumerChat(use.consumer)).length;
  const workspaces = on.filter((use) => consumerWorkspace(use.consumer)).length;
  const parts = [
    ...(on.some((use) => use.consumer === ALL_CHATS_CONSUMER) ? ["all your chats in this project"] : []),
    ...(chats ? [count(chats, "chat", "chats")] : []),
    ...(workspaces ? [count(workspaces, "of your workspaces", "of your workspaces")] : []),
  ];
  return {
    consumer: "", title: "The agent's own code", status: "on", summary: true, group: "workspaces", count: on.length,
    note: `In ${parts.join(", ")}. Change it in Chat Explorer, in a chat's Workspace view or the Lockbox.`,
  };
}

/** The reasons a server's answer gives when the organization does not allow a use (``lockbox_services``). */
export const NARROWING_REASONS = [
  "organization_not_offered", "organization_not_for_code", "organization_not_for_skills",
  // The organization's settings could not be read yet (just after a restart): the use waits, nothing to press.
  "organization_services_unknown",
];

/** Whether an answer's ``reason`` is the organization's narrowing. */
export function isNarrowingReason(reason: string | undefined | null): boolean {
  return NARROWING_REASONS.includes(reason ?? "");
}

/** What a person is told for one of ``NARROWING_REASONS``; "" for any other reason. */
export function narrowingWords(reason: string | undefined | null, title: string): string {
  if (reason === "organization_not_offered") return `Your organization doesn't offer ${title}.`;
  if (reason === "organization_not_for_code") return `Your organization doesn't let the agent's own code use ${title}.`;
  if (reason === "organization_not_for_skills") return `Your organization doesn't let skills use ${title}.`;
  if (reason === "organization_services_unknown") {
    return `Your organization's settings for ${title} can't be read just now. Try again in a minute.`;
  }
  return "";
}

/**
 * The reason the organization refuses one kind of use (the agent's own code, which includes a schedule's runs,
 * or a skills bundle), or "" when it allows it. The server judges the same way.
 */
export function narrowingRefusal(n: LockboxNarrowing | undefined | null, use: "code" | "skills"): string {
  if (!n) return "";
  if (n.not_offered) return "organization_not_offered";
  if (use === "code" && n.not_for_agent_code) return "organization_not_for_code";
  if (use === "skills" && n.not_for_skills_bundles) return "organization_not_for_skills";
  return "";
}

/** The one line a Lockbox row says of the organization's narrowing; "" when there is none. */
export function narrowedLine(row: Pick<LockboxEntry, "title" | "narrowed">): string {
  const n = row.narrowed;
  if (!n) return "";
  if (n.not_offered) {
    return `Your organization doesn't offer ${row.title}: only what it installed can use it, and not the agent's `
      + "own code or skills.";
  }
  const refused = [
    ...(n.not_for_agent_code ? ["the agent's own code"] : []),
    ...(n.not_for_skills_bundles ? ["skills"] : []),
  ];
  const parts = [
    ...(refused.length ? [`doesn't let ${refused.join(" or ")} use ${row.title}`] : []),
    ...(n.read_only && refused.length < 2 ? [`holds ${refused.length ? "the rest" : row.title} to read only`] : []),
  ];
  return parts.length ? `Your organization ${parts.join(" and ")}.` : "";
}

/**
 * What uses an entry in one project: each server that asks for it, any stored use of another, and the chats
 * and workspaces whose code the person lets use it, each with its access level. ``names`` titles the chats
 * and workspaces the screen knows; a screen that passes none gets those uses as one row with no switch.
 * ``offerAllChats`` lists the use for all the person's chats as a switch even while it is off, for a connected
 * entry the agent's own code can use in a project that lets it: the Lockbox is where that default is set.
 */
export function usedBy(
  row: Pick<LockboxEntry, "uses" | "asked_by" | "state">
    & Partial<Pick<LockboxEntry, "narrowed" | "code_reaches">> & { title?: string },
  projectId: string, names?: UseNames, options: { offerAllChats?: boolean } = {},
): UsedByRow[] {
  if (row.state === "needs_connection") return [];
  const service = row.title || "this service";
  const here = new Map(row.uses.filter((use) => use.project_id === projectId).map((use) => [use.consumer, use]));
  const rows: UsedByRow[] = [];
  const seen = new Set<string>();
  for (const asker of row.asked_by ?? []) {
    const use = here.get(asker.consumer);
    seen.add(asker.consumer);
    const bundle = consumerBundle(asker.consumer);
    const tag = bundle ? askerTag(asker) : "";
    if (isSkillsBundle(asker)) {
      const base = { consumer: asker.consumer, title: asker.title, group: "skills" as const, ...(tag ? { tag } : {}) };
      const refused = narrowingRefusal(row.narrowed, "skills");
      if (refused) {
        rows.push({ ...base, status: "not_allowed", note: narrowingWords(refused, service) });
        continue;
      }
      if (use?.service_changed && use.allowed) {
        rows.push({ ...base, status: "waiting", note: serviceChangedNote(service), allowAccess: declaredLevel(asker),
                    allowLabel: ALLOW_AGAIN, approveChanged: true });
        continue;
      }
      const found = skillsUse(asker, use);
      const declared = declaredLevel(asker);
      // Only a bundle that declares write has a level to choose: the person may hold it to read only.
      rows.push({
        ...base, status: found.status,
        note: skillsBundleNote(asker, found.level, found.asksMore),
        ...(found.status === "on" ? { level: found.level } : {}),
        ...(found.status === "waiting" ? { allowAccess: declared } : {}),
        // Held to read by the organization: there is no other level to pick.
        ...(found.status === "on" && declared === "write" && !row.narrowed?.read_only
          ? { levelChange: levelChange(found.level) } : {}),
      });
      continue;
    }
    const base = { consumer: asker.consumer, title: asker.title, group: "tools" as const, ...(tag ? { tag } : {}) };
    if (use?.service_changed && use.allowed) {
      // Allowed before the organization changed where the service sends it: allowed again only on purpose.
      rows.push({ ...base, status: "waiting", note: serviceChangedNote(service), allowLabel: ALLOW_AGAIN,
                  approveChanged: true });
      continue;
    }
    rows.push({
      ...base, status: use ? (use.allowed && use.on ? "on" : "off") : "waiting",
      ...(bundle ? { note: bundleNote(asker, row.title || "its service") } : {}),
    });
  }
  const every = here.get(ALL_CHATS_CONSUMER);
  const everyOn = !!every?.allowed && every.on;
  const codeRefused = narrowingRefusal(row.narrowed, "code");
  if (names && options.offerAllChats && row.code_reaches && row.state === "connected" && !codeRefused && !everyOn) {
    // The default for all chats, set here: off until the person turns it on, which asks first.
    rows.push({
      consumer: ALL_CHATS_CONSUMER, title: ALL_CHATS_TITLE, group: "workspaces", status: "off", onAccess: "read", offer: true,
      note: `${row.code_reaches} act as you in every chat of yours in this project, read only. ${ALL_CHATS_ONE_CHAT}`,
      confirmOn: { title: `Use ${service} in all your chats in this project?`,
                   text: `${GRANT_WARNING} It applies to every chat of yours in this project, read only.` },
    });
  }
  for (const use of here.values()) {
    if (seen.has(use.consumer) || !use.allowed) continue;
    const code = agentCodeTitle(use.consumer, names ?? {});
    if (code) {
      if (!names) continue;  // summed up below
      const base = { consumer: use.consumer, title: code.title, group: "workspaces" as const };
      if (codeRefused) {
        if (use.on) rows.push({ ...base, status: "not_allowed", note: narrowingWords(codeRefused, service) });
        continue;
      }
      if (use.service_changed && (use.on || (code.kind === "chat" && everyOn))) {
        // Allowed before the organization changed the service: a switch never allows it again, only Allow again.
        rows.push({ ...base, status: "waiting", note: serviceChangedNote(service), allowAccess: "read",
                    allowLabel: ALLOW_AGAIN, approveChanged: true });
        continue;
      }
      // A use that is switched off is listed only where it still says something: a chat taken out of the
      // use for all chats. Any other is given again from the chat's Workspace view.
      if (!use.on && !(code.kind === "chat" && everyOn)) continue;
      const level: AccessLevel = code.kind === "all_chats" ? "read" : (use.in_force || use.access) === "write" ? "write" : "read";
      const note = !use.on ? "Off for this chat, which your default for all chats would give it."
        : code.kind === "all_chats" ? ALL_CHATS_READ_ONLY
          : `The agent's code there acts as you, ${accessWords(level)}. Change its level in that chat's Workspace view.`;
      // Switched on from here it is read only, whatever level it had: read and write is asked for on its own.
      rows.push({ ...base, status: use.on ? "on" : "off", note, onAccess: "read", ...(use.on ? { level } : {}) });
      continue;
    }
    const schedule = consumerSchedule(use.consumer);
    if (schedule) {
      // One of the person's schedules, allowed for its runs: its level, its switch, and the other level.
      const named = names?.schedules?.[schedule];
      const base = { consumer: use.consumer, title: named ? shortName(named) : "One of your schedules",
                     group: "schedules" as const };
      if (codeRefused) {
        rows.push({ ...base, status: "not_allowed", note: narrowingWords(codeRefused, service) });
        continue;
      }
      if (use.stale) {
        // Allowed for something else it ran: never shown as on, and allowed again only by an Allow that says so,
        // read only whatever level it had.
        rows.push({
          ...base, status: "waiting", note: scheduleChangedNote(row.title || "its service's"),
          allowAccess: "read", allowLabel: SCHEDULE_ALLOW_AGAIN.read, approveChanged: true,
        });
        continue;
      }
      if (use.service_changed) {
        rows.push({ ...base, status: "waiting", note: serviceChangedNote(service), allowAccess: "read",
                    allowLabel: ALLOW_AGAIN, approveChanged: true });
        continue;
      }
      const level: AccessLevel = (use.in_force || use.access) === "write" ? "write" : "read";
      rows.push({
        ...base, status: use.on ? "on" : "off", note: use.on ? scheduleNote(level) : "Off for this schedule's runs.",
        // Switched on from here it is read only, whatever level it had, as a chat's is.
        onAccess: "read", ...(use.on ? { level } : {}),
        ...(use.on && !row.narrowed?.read_only ? { levelChange: levelChange(use.access) } : {}),
      });
      continue;
    }
    // A use of something that no longer asks (a server or a bundle since removed): it serves nothing, so it is
    // folded into one line the person can forget.
    const title = consumerBundle(use.consumer) || use.consumer.replace(/^mcp:/, "");
    rows.push({ consumer: use.consumer, title, group: "gone", status: use.on ? "on" : "off" });
  }
  const summary = names || codeRefused ? undefined : agentCodeSummary([...here.values()]);
  return summary ? [...rows, summary] : rows;
}

/** The rows of one group, in the order ``usedBy`` gave them. */
export function usesIn(rows: UsedByRow[], group: UseGroup): UsedByRow[] {
  return rows.filter((row) => row.group === group);
}

/** "1 tool", "2 tools". */
function counted(n: number, one: string, many: string): string {
  return `${n} ${n === 1 ? one : many}`;
}

/**
 * The one line an account's summary says of what uses it: how many tools, skills, workspaces and schedules the
 * opened account lists ("Used by 2 tools, 1 workspace"), whether each is on, off, waiting or refused, so the count
 * matches the list; or that nothing does. The default for all chats offered while off is not a use, and uses of
 * what is no longer installed are folded away. ``waiting`` is how many ask for the person's OK.
 */
export function usedBySummary(rows: UsedByRow[]): { line: string; waiting: number } {
  const parts = USE_GROUPS.flatMap(({ group, one, many }) => {
    const n = usesIn(rows, group).filter((row) => !row.offer)
      .reduce((sum, row) => sum + (row.count ?? 1), 0);
    return n ? [counted(n, one, many)] : [];
  });
  const waiting = rows.filter((row) => row.group !== "gone" && row.status === "waiting").length;
  return { line: parts.length ? `Used by ${parts.join(", ")}` : "Not used yet", waiting };
}

/** What a waiting count says beside the summary. */
export function waitingWords(n: number): string {
  return n === 1 ? "1 asks for your OK" : `${n} ask for your OK`;
}

/** The line folded uses of what is no longer installed read as, before Forget. */
export function goneWords(n: number): string {
  return `${n} no longer installed`;
}

/** What Forget's confirmation says. */
export const FORGET_WORDS =
  "Their switches serve nothing now. If one is installed again, it asks for your OK again.";

/** What the Workspace view says of one entry the open chat's workspace could use. */
export type CredentialRow = {
  entry: string;
  title: string;
  /**
   * ``granted``: this chat's (or the attached workspace's) own use is on. ``by_default``: on through the use
   * for all chats. ``off_here``: on for all chats, switched off in this one. ``available``: connected and not
   * given. ``not_connected`` / ``needs_reconnect``: the entry itself has to be dealt with in the Lockbox first.
   * ``not_allowed``: the organization does not let the agent's own code use the service; nothing can be given.
   */
  status: "granted" | "by_default" | "off_here" | "available" | "not_connected" | "needs_reconnect" | "not_allowed";
  /** True when the organization holds the service to read: read and write is not offered. */
  heldToRead?: boolean;
  /** The level in force; read for a row with nothing in force, which is what a grant from the view starts at. */
  access: AccessLevel;
  /** The use this row's buttons write: the chat's, or the attached workspace's. */
  consumer: string;
  /** Whether the use for all the person's chats in the project is on; always false for an attached workspace. */
  allChats: boolean;
  /** What the row says beside its name, at a glance: where its level comes from, or why nothing can be given. */
  short: string;
  /** The row in full, for its info icon. */
  line: string;
};

export type CredentialsLine = {
  /** The section's heading. */
  title: string;
  /** False when the project does not let its members give the agent's own code their accounts: nothing is offered. */
  offered: boolean;
  /** ``workspace`` when one of the person's own workspaces is attached: a grant is on it, in every chat it is attached to. */
  scope: "chat" | "workspace";
  /** Where a grant made here holds, in words: "this chat" or "this workspace". */
  place: "this chat" | "this workspace";
  /** What the section's info icon says. */
  note: string;
  rows: CredentialRow[];
};

/** The Workspace view's Accounts section heading, by where a grant holds. */
export const CREDENTIALS_TITLE = {
  chat: "Accounts in this chat's workspace", workspace: "Accounts in this workspace",
} as const;
/** The one line that points at the Lockbox, where the default for all chats is set. */
export const CREDENTIALS_DEFAULT_POINTER = "Set a default for all your chats in your Lockbox.";
/** What a row whose access comes from the default for all chats says beside its name. */
export const FROM_DEFAULT = "from your default for all chats";

export const CREDENTIALS_SETTING_OFF = "This project doesn't let agents' own code use your accounts.";
const CREDENTIALS_CHAT_NOTE =
  "Code the agent runs in this chat's workspace can act as you on a service you give it. It never sees your "
  + "token: the workspace's network adds it on the way out.";
const CREDENTIALS_WORKSPACE_NOTE =
  "This chat works in one of your own workspaces. What you give it here holds in every chat that workspace "
  + "is attached to.";
/** What giving access changes, said before the first grant. */
export const GRANT_WARNING =
  "The agent can then act as you on this service from code it writes and runs, within the level you pick. "
  + "The workspace's network opens to the internet through a proxy, and the workspace may restart with its "
  + "files kept.";
/** What raising a use to read and write means, said before it is raised. */
export const WRITE_WARNING =
  "The agent's code can then change things as you, not only read them: push, merge, comment or delete, "
  + "whatever your token allows.";
/** What a card that raises the agent's code to read and write says, when the answer brings no message. */
export const RAISE_WARNING =
  `${WRITE_WARNING} So could an agent that was fed hostile content. Allow it only where you would let the agent `
  + "act for you.";

/** The link that opens a card's caution, and what each kind of card says there. */
export const WHAT_THIS_ALLOWS = "What this allows";
const NEVER_SEES = "The code never sees your token: the workspace's network adds it on the way out.";
export const CARD_CAUTIONS = {
  grant: `${GRANT_WARNING} ${NEVER_SEES}`,
  raise: `${RAISE_WARNING} You can make it read only again in the Workspace view. ${NEVER_SEES}`,
  schedule: `${SCHEDULE_WRITE_WARNING} Read only lets its runs look but not change anything. ${NEVER_SEES}`,
  skills: `${SKILLS_ANY_COMMAND} ${SKILLS_NEVER_SEE}`,
} as const;
/** The link that shows a card's token field under its sign-in. */
export const OR_PASTE_A_TOKEN = "or paste a token";

function useOf(uses: LockboxUse[], projectId: string, consumer: string): LockboxUse | undefined {
  return uses.find((use) => use.project_id === projectId && use.consumer === consumer && use.allowed);
}

function levelOf(use: LockboxUse | undefined): AccessLevel {
  return use?.access === "write" ? "write" : "read";
}

/**
 * The Workspace view's Credentials section for the open chat: each entry its workspace's code could use, what
 * is in force and at which level. ``attachedWorkspaceId`` is the person's own workspace the chat works in, ""
 * for the chat's own.
 */
export function credentialsLine(
  entries: (Pick<LockboxEntry, "entry" | "title" | "state" | "uses" | "code_reaches"> & Partial<Pick<LockboxEntry, "narrowed">>)[],
  where: { projectId: string; conversationId: string; attachedWorkspaceId: string; agentAccounts: boolean },
): CredentialsLine {
  const scope = where.attachedWorkspaceId ? "workspace" : "chat";
  const consumer = scope === "workspace" ? workspaceConsumer(where.attachedWorkspaceId) : chatConsumer(where.conversationId);
  const place = codePlace(consumer);
  const title = CREDENTIALS_TITLE[scope];
  if (!where.agentAccounts) return { title, offered: false, scope, place, note: CREDENTIALS_SETTING_OFF, rows: [] };
  const rows: CredentialRow[] = [];
  for (const row of entries) {
    if (!row.code_reaches) continue;
    const own = useOf(row.uses, where.projectId, consumer);
    // The use for all chats covers a chat's own workspace only, never one of the person's own workspaces.
    const every = scope === "chat" ? useOf(row.uses, where.projectId, ALL_CHATS_CONSUMER) : undefined;
    const allChats = !!every?.on;
    const base = { entry: row.entry, title: row.title, consumer, allChats, heldToRead: !!row.narrowed?.read_only };
    const refused = narrowingRefusal(row.narrowed, "code");
    if (refused) {
      // The organization's answer comes first: nothing connected or given here changes it.
      rows.push({ ...base, status: "not_allowed", access: "read", short: "Not allowed by your organization",
                  line: narrowingWords(refused, row.title) });
      continue;
    }
    if (row.state !== "connected") {
      const dead = row.state === "needs_reconnect";
      rows.push({
        ...base, status: dead ? "needs_reconnect" : "not_connected", access: "read",
        short: dead ? "Needs reconnecting in your Lockbox" : "Not connected: connect it in your Lockbox",
        line: `${row.title} ${dead ? "needs reconnecting" : "is not connected"}. ${openLockboxWords(row.title, dead ? "reconnect" : "connect")}`,
      });
      continue;
    }
    if (own?.on) {
      rows.push({ ...base, status: "granted", access: levelOf(own), short: "",
                  line: `${row.code_reaches} act as you, ${accessWords(own.access)}.` });
    } else if (own && allChats) {
      rows.push({ ...base, status: "off_here", access: "read", short: "Off in this chat",
                  line: `${row.title} is on for all your chats and off in this one.` });
    } else if (!own && allChats) {
      // The use for all chats is read only: read and write is this chat's own use, given here or on the agent's card.
      rows.push({
        ...base, status: "by_default", access: "read", short: FROM_DEFAULT,
        line: `${row.code_reaches} act as you, read only, as in all your chats in this project. That use stays `
          + "read only; read and write is given to this chat on its own.",
      });
    } else {
      rows.push({ ...base, status: "available", access: "read", short: "",
                  line: `${row.code_reaches} could act as you here.` });
    }
  }
  return { title, offered: true, scope, place, note: scope === "workspace" ? CREDENTIALS_WORKSPACE_NOTE : CREDENTIALS_CHAT_NOTE, rows };
}

/** What a tool call that could not use the person's entry carries (``meta.auth_required``). */
export type AuthRequired = {
  service_id?: string;
  display_name?: string;
  message?: string;
  state?: string;
  action?: string;
  entry?: string;
  kind?: string;
  consumer?: string;
  reason?: string;
  authorization_endpoint?: string | null;
  /** With ``needs_scopes``: the scopes the card's Reconnect asks for. */
  required_scopes?: string[];
  /** With ``needs_scopes``: every scope the bundle needs that the sign-in does not hold. */
  missing_scopes?: string[];
  /** With ``needs_scopes``: the missing scopes the service's sign-in does not offer, which no reconnect can add. */
  scopes_not_offered?: string[];
  /** ``skills`` when the use is a skills bundle's: the card says what allowing one means. */
  bundle_type?: string;
  /** A skills bundle's publisher, the hosts it acts as the person at, and the level its installed version declares. */
  publisher?: string;
  hosts?: string[];
  access?: string;
};

export type CardAction = "connect" | "allow" | "reconnect" | "none";

export type CardPlan = {
  action: CardAction;
  /**
   * How the entry is made: a token field in the card, or a sign-in window. Empty when the answer does
   * not say and names no sign-in: the card asks the lockbox (``resolveCardKind``).
   */
  kind: EntryKind | "";
  entry: string;
  serviceId: string;
  /** The use to allow: a server's, a bundle's, or the agent's own code in a chat or one of the person's workspaces. */
  consumer: string;
  /** True when the use is the agent's own code: the card's one action gives that code the entry. */
  givesCode: boolean;
  /** The access level the card's action sends with the use: read for the agent's own code, none for any other. */
  allowAccess?: AccessLevel;
  /** True when the use is a skills bundle's: the card is drawn from ``skillsAllow``, once it knows what the bundle asks. */
  skills: boolean;
  /** True when the use is one of the person's schedules: the card allows that schedule's runs. */
  schedule: boolean;
  /** For a schedule's Allow: the second button, which allows it to read and write. */
  alsoWrite?: { button: string; access: "write" };
  /**
   * True when the schedule runs something else than the person allowed before: the card's action approves what
   * it runs now, and its request says so.
   */
  approveChanged?: boolean;
  title: string;
  /** A plain question the person answers ("Let this chat use your GitHub account?"), or what happened. */
  heading: string;
  /** The one button's label; empty when there is nothing the person can do. */
  button: string;
  /** One line: what allowing does, or what to do. */
  message: string;
  /** What the card keeps behind "What this allows": the risk of saying yes. */
  caution?: string;
  /** Where a sign-in starts; empty for a token. */
  signInEndpoint: string;
};

/** What the card draws under its message. */
export type CardBody = "token" | "sign_in" | "allow" | "ask_lockbox" | "open_lockbox" | "none";

/**
 * The kind of entry the card makes, once the lockbox has been asked: the plan's own, else what the
 * service takes (``kinds`` from ``GET /api/v1/lockbox/entries/{entry}``; undefined while unasked, null
 * when it could not be asked). A service that takes a token is a token's, whatever else it takes.
 */
export function resolveCardKind(plan: Pick<CardPlan, "kind">, kinds: EntryKind[] | null | undefined): EntryKind | "" {
  if (plan.kind) return plan.kind;
  if (!kinds) return "";
  if (kinds.includes("token")) return "token";
  return kinds.includes("sign_in") ? "sign_in" : "";
}

/**
 * What the card draws: the token field, the sign-in button, Allow, or nothing. With the kind unknown it
 * waits for the lockbox's answer (``ask_lockbox``) and, when that cannot be had, sends the person to their
 * Lockbox (``open_lockbox``) instead of offering a button that may do nothing.
 */
export function cardBody(plan: Pick<CardPlan, "action" | "kind">, kinds: EntryKind[] | null | undefined): CardBody {
  if (plan.action === "none") return "none";
  if (plan.action === "allow") return "allow";
  const kind = resolveCardKind(plan, kinds);
  if (kind) return kind;
  return kinds === undefined ? "ask_lockbox" : "open_lockbox";
}

/** What the card says when it cannot tell how the service is connected. */
export function openLockboxWords(title: string, action: CardAction): string {
  return `Open your Lockbox to ${action === "reconnect" ? "reconnect" : "connect"} ${title}.`;
}

/** The card's ``reason`` when a schedule runs something else than the person allowed before. */
export const SCHEDULE_CHANGED_REASON = "schedule_changed";

const ACTIONS: Record<string, CardAction> = {
  needs_connection: "connect", needs_consent: "allow", needs_reconnect: "reconnect", not_a_person: "none",
};

/** The state of a bundle (skills or tools) that needs scopes the person's sign-in does not hold. */
const NEEDS_SCOPES = "needs_scopes";

/** What the card does for an answer: scopes a reconnect can ask for are its one action, and with none it has none.
 * A use the organization does not allow has none either. */
function cardAction(auth: AuthRequired): CardAction {
  if (isNarrowingReason(auth.reason)) return "none";
  if (auth.state === NEEDS_SCOPES) return auth.required_scopes?.length ? "reconnect" : "none";
  // An answer with no state needs connecting.
  return auth.state ? (ACTIONS[auth.state] ?? "connect") : "connect";
}

/** What the card says of missing scopes when the answer brought no message of its own. */
function scopesWords(auth: AuthRequired, title: string): string {
  const adds = auth.required_scopes ?? [];
  const absent = auth.scopes_not_offered ?? [];
  return [
    ...(adds.length ? [`Reconnect ${title} to grant ${listed(adds)}.`] : []),
    ...(absent.length ? [`The ${title} sign-in does not offer ${listed(absent)}.`] : []),
  ].join(" ");
}

/**
 * The thread card for one ``auth_required``: its heading, its one button and what the button does.
 *
 * When the use is the agent's own code (the agent asked for an account for a command it ran), the one action
 * also gives that code the entry, read only: the heading and the button say so, and the message is the tool's.
 */
export function cardPlan(auth: AuthRequired): CardPlan {
  const plan = cardPlanOf(auth);
  // Allowed before the organization changed where the service sends it: the card's answer (an Allow, or the token
  // a Reconnect saves with its use) allows it again.
  const answers = plan.action === "allow" || plan.action === "reconnect";
  return answers && auth.reason === SERVICE_CHANGED_REASON ? { ...plan, approveChanged: true } : plan;
}

function cardPlanOf(auth: AuthRequired): CardPlan {
  const plan = servicePlan(auth);
  const stopped = `Your ${plan.title} account stopped working`;
  if (plan.schedule && plan.action !== "none") {
    // One of the person's schedules asks: the message is the tool's, which names the schedule. One that changed
    // since the person allowed it says so, and its answer approves what it runs now.
    const changed = auth.reason === SCHEDULE_CHANGED_REASON ? { approveChanged: true } : {};
    if (plan.action === "allow") {
      return changed.approveChanged
        ? {
          ...plan, ...changed, heading: `This schedule changed. Let it use your ${plan.title} account again?`,
          button: SCHEDULE_ALLOW_AGAIN.read, alsoWrite: { button: SCHEDULE_ALLOW_AGAIN.write, access: "write" },
          message: auth.message || scheduleChangedNote(plan.title), caution: CARD_CAUTIONS.schedule,
        }
        : {
          ...plan, heading: `Let this schedule use your ${plan.title} account?`, button: ALLOW_AT.read,
          alsoWrite: { button: ALLOW_AT.write, access: "write" }, message: auth.message || plan.message,
          caution: CARD_CAUTIONS.schedule,
        };
    }
    return {
      ...plan, ...changed, caution: CARD_CAUTIONS.schedule, message: auth.message || plan.message,
      heading: plan.action === "reconnect" ? stopped : `Connect your ${plan.title} account for this schedule?`,
    };
  }
  if (plan.skills && plan.action === "reconnect" && auth.state === NEEDS_SCOPES) {
    return { ...plan, caution: CARD_CAUTIONS.skills };
  }
  if (plan.skills && (plan.action === "connect" || plan.action === "reconnect")) {
    // A skill asks and the entry is not there or stopped working: the message is the tool's, which says the
    // skill may then use it.
    return {
      ...plan, caution: CARD_CAUTIONS.skills, message: auth.message || plan.message,
      heading: plan.action === "reconnect" ? stopped
        : `Connect your ${plan.title} account for ${consumerBundle(plan.consumer)}?`,
    };
  }
  if (!plan.givesCode || plan.action === "none") return plan;
  const place = codePlace(plan.consumer);
  if (plan.action === "allow" && auth.reason === ACCESS_LEVEL_REASON && auth.access === "write") {
    // The code holds the entry read only and a command needs to change something: the one button raises it.
    return {
      ...plan, allowAccess: "write", heading: `${raiseQuestion(plan.title, place)}?`, button: raiseButton(place),
      message: auth.message || WRITE_WARNING, caution: CARD_CAUTIONS.raise,
    };
  }
  if (plan.action === "allow") {
    return {
      ...plan, heading: `${grantQuestion(plan.title, place)}?`, button: GIVE_ACCESS, caution: CARD_CAUTIONS.grant,
      message: auth.message || `The agent's code in ${place} could then use it as you, read only.`,
    };
  }
  return {
    ...plan, caution: CARD_CAUTIONS.grant, message: auth.message || plan.message,
    heading: plan.action === "reconnect" ? stopped : `${grantQuestion(plan.title, place)}?`,
  };
}

/** A reason in words as a sentence of its own: "Its provider no longer accepts it." */
function sentence(words: string): string {
  return `${words.charAt(0).toUpperCase()}${words.slice(1)}.`;
}

/** The card for a use by a server, a bundle or anything else that asks in its own name. */
function servicePlan(auth: AuthRequired): CardPlan {
  const serviceId = auth.service_id || "unknown";
  const title = auth.display_name || serviceId;
  const entry = auth.entry || serviceId;
  // The answer says the kind. One that does not is a sign-in's only when it names where the sign-in starts.
  const kind: EntryKind | "" = auth.kind === "token" || auth.kind === "sign_in"
    ? auth.kind
    : auth.authorization_endpoint ? "sign_in" : "";
  const action = cardAction(auth);
  const signInEndpoint = kind === "token"
    ? ""
    : auth.authorization_endpoint || `/api/v1/oauth/${encodeURIComponent(serviceId)}/initiate`;
  const consumer = auth.consumer || `mcp:${serviceId}`;
  const givesCode = isAgentCode(consumer);
  const schedule = !!consumerSchedule(consumer);
  const base = {
    kind, entry, serviceId, consumer, title, signInEndpoint, givesCode, schedule,
    skills: auth.bundle_type === "skills" && !!consumerBundle(consumer),
    ...(givesCode || schedule ? { allowAccess: "read" as const } : {}),
  };
  const bundle = consumerBundle(base.consumer);
  if (action === "allow") {
    // A bundle asks in its own name: the person allows the bundle, not the service.
    if (bundle) {
      return {
        ...base, action, heading: `Let ${bundle} use your ${title} account?`, button: `Allow ${bundle}`,
        message: auth.message || `${bundle} would act as you with it in this project.`,
      };
    }
    return {
      ...base, action, heading: `Let this tool use your ${title} account?`, button: "Allow",
      message: auth.message || `Your ${title} account is connected. This lets this tool use it in this project.`,
    };
  }
  if (action === "reconnect") {
    if (auth.state === NEEDS_SCOPES) {
      const asker = base.skills ? `${bundle}'s skills` : bundle || "this tool";
      return {
        ...base, action, heading: `${title} needs more access for ${asker}`, button: `Reconnect ${title}`,
        message: auth.message || scopesWords(auth, title),
      };
    }
    // What happened leads; the button is the one thing to do about it.
    return {
      ...base, action, heading: `Your ${title} account stopped working`, button: `Reconnect ${title}`,
      message: sentence(reconnectWords(auth.reason || "", kind)),
    };
  }
  if (action === "none" && isNarrowingReason(auth.reason)) {
    // The organization does not allow it: said plainly, with nothing to press.
    return {
      ...base, action, button: "",
      heading: auth.reason === "organization_services_unknown"
        ? `${title} can't be used just now` : `Your organization doesn't allow this use of ${title}`,
      message: auth.message || narrowingWords(auth.reason, title),
    };
  }
  if (action === "none" && auth.state === NEEDS_SCOPES) {
    // A skill's bundle, a tools bundle (by its name), or anything else that asked.
    const asker = base.skills ? `${bundle}'s skills` : bundle || "this tool";
    return {
      ...base, action, heading: `${title} does not offer what ${asker} needs`, button: "",
      message: auth.message || scopesWords(auth, title),
    };
  }
  if (action === "none") {
    return {
      ...base, action, heading: `${title} acts as a person`, button: "",
      message: auth.message || `${title} acts as the person who calls it, and this call runs as no person.`,
    };
  }
  return {
    ...base, action, heading: `Connect your ${title} account?`, button: `Connect ${title}`,
    message: kind === "token"
      ? `This tool needs a ${title} token of your own to continue.`
      : auth.message || (kind ? `Sign in to ${title} to continue.` : `${title} needs connecting to continue.`),
  };
}

/** What a skills bundle asks for, as the card needs it: from the lockbox's row when it has answered, else the frame. */
export function skillsFacts(
  auth: AuthRequired, consumer: string, askedBy: LockboxAsker[] | null | undefined,
): SkillsAsker | undefined {
  if (askedBy) {
    // The lockbox answered: only what it lists as asking can be allowed.
    const asker = askedBy.find((a) => a.consumer === consumer);
    return asker && isSkillsBundle(asker) ? asker : undefined;
  }
  if (auth.bundle_type !== "skills" || !auth.access) return undefined;
  return {
    bundle_type: "skills", access: auth.access === "read" ? "read" : "write", publisher: auth.publisher ?? "",
    hosts: auth.hosts ?? [],
  };
}

/** The thread card that asks a person to allow a skills bundle: everything it says, and what each button sends. */
export type SkillsAllow = {
  heading: string;
  message: string;
  /** What the card keeps behind "What this allows". */
  caution: string;
  /** The main button allows the bundle at the level its installed version declares. */
  button: string;
  access: AccessLevel;
  /** For a bundle that declares write: the button that holds it to read only. */
  readOnly?: { button: string; access: "read" };
};

/**
 * The Allow card for a skills bundle: it names the bundle, its publisher, the hosts it acts as the person at and
 * the level, says that the agent can run any command in that skill's workspace as the person, and that the
 * scripts never see the value. ``asksMore`` is a bundle the person allowed before that now declares more.
 */
export function skillsAllow(
  plan: Pick<CardPlan, "title" | "consumer">, asker: SkillsAsker, asksMore = false,
): SkillsAllow {
  const bundle = consumerBundle(plan.consumer);
  const declared = declaredLevel(asker);
  const by = asker.publisher ? `, from ${asker.publisher},` : "";
  const wants = asksMore ? "now asks to act" : "would act";
  const hosts = asker.hosts ?? [];
  const more = asksMore ? " That is more than you allowed." : "";
  return {
    heading: `Let ${bundle} use your ${plan.title} account?`,
    message: `${bundle}${by} ${wants} as you${hosts.length ? ` at ${listed(hosts)}` : ""}, ${accessWords(declared)}.`
      + more,
    caution: CARD_CAUTIONS.skills,
    button: `Allow ${bundle}`,
    access: declared,
    ...(declared === "write" ? { readOnly: { button: ALLOW_AT.read, access: "read" as const } } : {}),
  };
}

/** What the card says while it does not know what a skills bundle asks: it is asking, or it could not. */
export function skillsUnknownWords(plan: Pick<CardPlan, "title" | "consumer">, asked: boolean): string {
  const bundle = consumerBundle(plan.consumer);
  return asked
    ? `Open your Lockbox to allow ${bundle} to use ${plan.title}.`
    : `Checking what ${bundle} asks for…`;
}

/**
 * What the card says once its action is done: who it connected as, where the provider named an account, or
 * that the agent's own code was given the entry, or that a schedule or a skill's bundle was allowed (at ``access``). A finished
 * sign-in made the entry and gave that code or schedule nothing: only the card's Allow or a saved token does.
 */
export function connectedWords(
  plan: Pick<CardPlan, "title" | "action" | "kind" | "consumer" | "givesCode"> & { schedule?: boolean; skills?: boolean },
  account: string, access?: AccessLevel,
): string {
  const { title, action } = plan;
  if (plan.skills && (action === "allow" || plan.kind !== "sign_in")) {
    // A skill's bundle was allowed (or a token saved for it): say what may now act as the person, and at which level.
    const level = access ? `, ${accessWords(access)}` : "";
    return `${consumerBundle(plan.consumer)}'s skills can now act as you at ${title}${level}. Ask the agent to try again.`;
  }
  if (plan.schedule && (action === "allow" || plan.kind !== "sign_in")) {
    return `This schedule's runs can now use ${title} as you, ${accessWords(access)}.`;
  }
  if (plan.givesCode && (action === "allow" || plan.kind !== "sign_in")) {
    return access === "write"
      ? `The agent's code in ${codePlace(plan.consumer)} can now read and change things on ${title} as you. Ask it to try again.`
      : `The agent's code in ${codePlace(plan.consumer)} can now use ${title} as you, read only. Ask it to try again.`;
  }
  if (action === "allow") return `${title} is allowed in this project. Retry your request.`;
  return account ? `Connected as ${account}. Retry your request.` : `${title} is connected. Retry your request.`;
}
