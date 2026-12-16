/**
 * Motet Client - Lockbox API Client
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-07
 *
 * Description:
 *     The signed-in person's lockbox, over /api/v1/lockbox: the accounts
 *     and tokens agents and tools use for them. The list (every service in
 *     the organization a person can have an entry for, with the entry their
 *     project uses), one entry, saving a token, removing an entry, and
 *     allowing something to use one: a tool, a bundle, or the agent's own
 *     code in a chat or a workspace, at an access level. Signing in is the sign-in flow of
 *     /api/v1/oauth: Connect in a popup, and a sign-in's refresh. Chat
 *     Explorer's Lockbox and Manage's Credentials both use it.
 *
 * Dependencies:
 *     - ./access: AccessSource and the one request sender
 *
 * Usage:
 *     const rows = await listEntries(access);
 *     const { project_id, entries, agent_accounts } = await listLockbox(access);   // with the list's project and its setting
 *     rows.filter(acceptsSignIn)                    // the services a person signs in to
 *     connectInPopup(access, "linear", onError);   // inside the click
 *     await saveToken(access, "github", token, { everyProject: true, allow: "mcp:github" });
 *     await setUse(access, "github", "mcp:github", true);
 *     await removeEntry(access, "linear");
 *     await forgetUse(access, "github", "mcp:linear");   // a use of a server that is gone
 *     const stop = onLockboxChange(reload);         // after this page saves, allows or removes
 *     entryState(row)                               // "connected" | "needs reconnect" | "not connected"
 *
 * Notes:
 *     - No value ever reaches the page: the API stores a token or a sign-in
 *       and answers only what describes it (the account it acts as, a
 *       token's last four characters, its expiry).
 *     - ``saveToken`` sends the token once, in the request body.
 *     - ``saveToken``, ``setUse``, ``forgetUse`` and ``removeEntry`` tell ``onLockboxChange``
 *       listeners once the API has answered, so a view that lists the
 *       lockbox reloads when another part of the page changed it.
 *     - Failures throw ``MotetApiError`` (user-safe message, code, retry hint).
 */

import { apiJson, jsonHeaders, type AccessSource } from "./access.ts";
import { openPopupWindow } from "./oauthPopup.ts";

export type EntryKind = "sign_in" | "token";

/** What the agent's own code may do with an entry: read, or read and change. */
export type AccessLevel = "read" | "write";

/** One tool's use of an entry in one project. */
export type LockboxUse = {
  /**
   * What uses the entry: an MCP server (``mcp:{server}``), a bundle (``bundle:{bundle}``: a tools bundle's code
   * or a skills bundle's scripts), or the
   * agent's own code in one chat (``conversation:{id}``), in one of the person's own workspaces
   * (``workspace:{id}``) or in all their chats in the project (``conversations``).
   */
  consumer: string;
  project_id: string;
  allowed: boolean;
  on: boolean;
  since?: number;
  /** A sign-in's own server, allowed by the sign-in itself. */
  implied?: boolean;
  /**
   * The access level of a use by the agent's own code, or the level the person allowed a skills bundle; empty
   * for a server or a tools bundle.
   */
  access?: AccessLevel | "";
  /** For a skills bundle: the level its installed version declared when the person answered. */
  asked?: AccessLevel | "";
  /**
   * For one of the person's schedules: true when the schedule runs something else than the person approved.
   * Its runs use no account, whatever ``on`` says, until the person approves it again.
   */
  stale?: boolean;
  /**
   * For a service the organization defined: true when this use was allowed before the organization changed where
   * the service sends the credential. It uses nothing until the person allows it again.
   */
  service_changed?: boolean;
  /**
   * For a use with a level (the agent's own code, a skills bundle, a schedule): the level the server uses it at now,
   * after what the installed version declares, the organization's narrowing and a changed service or schedule; ""
   * when it is not used now. Screens show this level and never work it out again; absent (or null in the answer to
   * a switch, which does not judge it) when the server did not say.
   */
  in_force?: AccessLevel | "" | null;
};

/**
 * An MCP server or a bundle the organization installed that asks for an entry: what a person can allow to use
 * it. A tools bundle's code receives the value; a skills bundle's scripts never hold it.
 */
export type LockboxAsker = {
  /** The use's name, ``mcp:{server}`` or ``bundle:{bundle}``. */
  consumer: string;
  /** An MCP server's id; empty for a bundle. */
  server_id?: string;
  title: string;
  /** A bundle's name; empty for an MCP server. */
  bundle_id?: string;
  /** ``tools``: its code receives the value. ``skills``: its scripts never hold it. Empty for an MCP server. */
  bundle_type?: "tools" | "skills" | "";
  /** For a skills bundle: the level its installed version declares. A person allows it at that level or below. */
  access?: AccessLevel | "";
  /** The organization that published the bundle. */
  publisher?: string;
  /**
   * The hosts a tools bundle's code may reach: where it can send the entry's value. For a skills bundle, the
   * hosts the entry is sent to for it.
   */
  hosts?: string[];
};

/** The person's entry for every project, when their project uses its own in its place. It holds no value. */
export type LockboxReplacedEntry = {
  state: "connected" | "needs_reconnect";
  kind: EntryKind;
  account: string;
  last4: string;
  expires_at?: string | null;
  reconnect_reason: string;
};

/** A service the person can have an entry for, and the entry their project uses. It holds no value. */
export type LockboxEntry = {
  entry: string;
  title: string;
  description: string;
  /** Whose service it is: ``platform`` or ``organization`` (one the organization defined, a remote server's sign-in included). */
  source?: string;
  /** For a service the organization defined: the organization that added it. */
  added_by?: string;
  /** For a service the organization defined: the hosts a person's token or access for it is sent to, and nowhere
   *  else. */
  sent_to?: string[];
  /** For a sign-in the organization defined with its own client: the host a person signs in at. */
  signs_in_at?: string;
  /** For a sign-in the organization defined with its own client: the host its codes and refresh tokens go to. */
  tokens_at?: string;
  /** What the organization does not allow with the service; every switch off when it allows what the platform does. */
  narrowed?: LockboxNarrowing;
  /** How an entry is made for the service. */
  kinds: EntryKind[];
  /** How to make a token, for a service that takes one. */
  help: string;
  state: "connected" | "needs_connection" | "needs_reconnect";
  /** The stored entry's kind; empty with no entry. */
  kind: EntryKind | "";
  /** ``organization``: it serves every project. ``project``: this project's own. */
  scope: "organization" | "project" | "";
  project_id?: string | null;
  /** The account the entry acts as, where the provider names one. */
  account: string;
  last4: string;
  expires_at?: string | null;
  checked_at?: string | null;
  reconnect_reason: string;
  uses: LockboxUse[];
  /** The servers in the organization that ask for this entry; only these can be allowed to use it. */
  asked_by?: LockboxAsker[];
  /** The entry for every project, when this project uses its own in its place. */
  replaces?: LockboxReplacedEntry | null;
  /**
   * Whether the person's lockbox lists the service: they have an entry for it, or something the organization
   * installed asks for it. Any other service is one they can add.
   */
  listed?: boolean;
  /**
   * What the agent's own code reaches with the entry from a workspace ("`gh` and `git` to github.com"); empty
   * for a service no workspace proxy can add.
   */
  code_reaches?: string;
  /**
   * For a service whose sign-in is an app's (GitHub's): what a sign-in reaches, which the screens say before and
   * after signing in. Empty for any other service.
   */
  sign_in_reach?: string;
  /** Where the person installs that app on another account or organization; empty when there is no link. */
  install_url?: string;
  /**
   * Where the person's connected sign-in reaches now, asked of the provider for this answer: each account the app
   * is installed on that the sign-in can use. Null when it is no app's sign-in or the provider did not answer.
   */
  installations?: LockboxInstallation[] | null;
};

/** An organization's four switches for a platform service. Each only narrows. */
export type LockboxNarrowing = {
  not_offered: boolean;
  read_only: boolean;
  not_for_agent_code: boolean;
  not_for_skills_bundles: boolean;
};

/** One account or organization an app's sign-in reaches. */
export type LockboxInstallation = {
  account: string;
  /** ``all`` repositories there, the ``selected`` ones, or "" when the provider does not say. */
  repositories: "all" | "selected" | "";
};

/** One entry, with what a sign-in's provider says about it. */
export type LockboxEntryDetail = LockboxEntry & {
  scopes: string[];
  has_refresh_token?: boolean | null;
  validated: boolean;
};

/** An installed MCP server that acts as the organization, whoever calls it, and the account it acts as here. */
export type OrganizationServer = {
  server_id: string;
  title: string;
  /** The service of the organization's entry it reads. */
  entry: string;
  service_title: string;
  /** The organization's account at the service; empty while it has no working entry. */
  account: string;
};

export type EntryState = "connected" | "needs reconnect" | "not connected";

const entryUrl = (id: string) => `/api/v1/lockbox/entries/${encodeURIComponent(id)}`;
const signIn = (id: string, action: string) => `/api/v1/oauth/${encodeURIComponent(id)}/${action}`;

/**
 * The person's lockbox as the API lists it: the project the list is for, every service's row, and whether
 * the project lets its members give the agent's own code their accounts.
 */
export async function listLockbox(
  access: AccessSource,
): Promise<{
  project_id: string; entries: LockboxEntry[]; agent_accounts: boolean; organization_servers: OrganizationServer[];
}> {
  const found = await apiJson<{
    project_id?: string; entries?: LockboxEntry[]; agent_accounts?: boolean; organization_servers?: OrganizationServer[];
  }>(access, "/api/v1/lockbox/entries");
  return {
    project_id: found.project_id ?? "", entries: found.entries ?? [], agent_accounts: found.agent_accounts === true,
    organization_servers: found.organization_servers ?? [],
  };
}

/** Every service the person can have an entry for, with the entry the request's project uses. */
export async function listEntries(access: AccessSource): Promise<LockboxEntry[]> {
  return (await listLockbox(access)).entries;
}

/** One entry; a sign-in's token is checked with its provider where it can be. */
export function showEntry(access: AccessSource, entry: string): Promise<LockboxEntryDetail> {
  return apiJson<LockboxEntryDetail>(access, entryUrl(entry));
}

/** A service the person connects by signing in. */
export function acceptsSignIn(row: Pick<LockboxEntry, "kinds">): boolean {
  return row.kinds.includes("sign_in");
}

/** The person's state for one service, in words; a reconnect first. */
export function entryState(row: Pick<LockboxEntry, "state">): EntryState {
  if (row.state === "needs_reconnect") return "needs reconnect";
  return row.state === "connected" ? "connected" : "not connected";
}

/**
 * Connect one service in a popup: the window opens inside the click (the browser blocks one opened
 * after an await) and goes to the authorization URL once the API answers. ``everyProject`` says
 * whether the sign-in serves every project of the organization or is this project's own.
 */
export function connectInPopup(
  access: AccessSource,
  serviceId: string,
  onError: (error: unknown) => void,
  options: { everyProject?: boolean } = {},
): void {
  const popup = openPopupWindow(`connect_${serviceId}`);
  if (!popup) {
    onError(new Error("The browser blocked the sign-in window: allow popups for this site and try again"));
    return;
  }
  // Unsaid, the API decides: every project, unless this project already has its own sign-in.
  const scope = options.everyProject === undefined ? "" : `?every_project=${options.everyProject}`;
  apiJson<{ authorization_url: string }>(access, `${signIn(serviceId, "initiate")}${scope}`, { method: "POST" })
    .then((found) => {
      popup.location.href = found.authorization_url;
    })
    .catch((error: unknown) => {
      popup.close();
      onError(error);
    });
}

const changeListeners = new Set<() => void>();

/** Call ``listener`` after this page changes the lockbox (a saved token, a use, a removed entry); returns the unsubscribe. */
export function onLockboxChange(listener: () => void): () => void {
  changeListeners.add(listener);
  return () => { changeListeners.delete(listener); };
}

async function changing<T>(request: Promise<T>): Promise<T> {
  const answer = await request;
  changeListeners.forEach((listener) => listener());
  return answer;
}

/** Refresh the person's sign-in for one service now. */
export function refreshEntry(access: AccessSource, serviceId: string): Promise<unknown> {
  return apiJson(access, signIn(serviceId, "refresh"), { method: "POST" });
}

/**
 * Save a token as the person's entry: for every project (the default) or the request's project only.
 * The API checks it with its provider first; ``allow`` names a consumer to allow in the same call.
 * ``approveChanged`` says the person approves what the schedule ``allow`` names runs now, which the API asks
 * for when that is something else than they approved before.
 */
export function saveToken(
  access: AccessSource,
  entry: string,
  token: string,
  options: { everyProject?: boolean; allow?: string; approveChanged?: boolean } = {},
): Promise<LockboxEntry> {
  const body: Record<string, unknown> = { token, every_project: options.everyProject ?? true };
  if (options.allow) body.allow = options.allow;
  if (options.approveChanged) body.approve_changed = true;
  return changing(apiJson<LockboxEntry>(access, entryUrl(entry), { method: "PUT", headers: jsonHeaders(), body: JSON.stringify(body) }));
}

/**
 * Allow something to use an entry in the request's project, or switch that use on or off: a tool
 * (``mcp:{server}``), a bundle, or the agent's own code in a chat, a workspace or all chats. ``level`` sets
 * the level of a use by the agent's own code; unsaid, a new one is read only and an existing one keeps its own.
 * For a skills bundle it is the person's answer, at the level the bundle declares or below; unsaid, a new use
 * starts at the declared level and an existing one keeps its own. ``approveChanged`` says the person approves
 * what a schedule runs now: the API refuses to switch on, or change the level of, a use given for something
 * else the schedule ran unless the request says so.
 */
export async function setUse(
  access: AccessSource,
  entry: string,
  consumer: string,
  on: boolean,
  level?: AccessLevel,
  options: { approveChanged?: boolean } = {},
): Promise<LockboxUse> {
  const body = { on, ...(level ? { access: level } : {}), ...(options.approveChanged ? { approve_changed: true } : {}) };
  const found = await changing(apiJson<{ use: LockboxUse }>(access, `${entryUrl(entry)}/uses/${encodeURIComponent(consumer)}`, {
    method: "PUT", headers: jsonHeaders(), body: JSON.stringify(body),
  }));
  return found.use;
}

/**
 * Forget the person's use of an entry by one consumer in the request's project, as if it was never given: for a
 * server or a bundle that is no longer installed, whose switch serves nothing.
 */
export function forgetUse(
  access: AccessSource, entry: string, consumer: string,
): Promise<{ entry: string; consumer: string; forgotten: boolean }> {
  return changing(apiJson(access, `${entryUrl(entry)}/uses/${encodeURIComponent(consumer)}`, { method: "DELETE" }));
}

/**
 * Remove the person's entry: the one their project uses, or the one ``scope`` names. A sign-in is
 * revoked at its provider when it can be.
 */
export function removeEntry(
  access: AccessSource,
  entry: string,
  scope?: "project" | "organization",
): Promise<unknown> {
  return changing(apiJson(access, `${entryUrl(entry)}${scope ? `?scope=${scope}` : ""}`, { method: "DELETE" }));
}
