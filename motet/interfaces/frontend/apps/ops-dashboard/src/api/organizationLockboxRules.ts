/**
 * Motet - Ops Dashboard - Organization lockbox rules
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-23
 *
 * Description:
 *     The types of GET /api/v1/lockbox/organization and every word
 *     Credentials › Organization accounts shows: the Credentials tabs'
 *     names and order, the tab's one-sentence intro and what its info icon
 *     adds, who an account acts as and its token's last four, the facts
 *     behind its info icon (where it serves, its expiry, who saved it),
 *     whose name each server acts in and what it does with the account,
 *     who it is shared with, what needs the admin, which names a share can
 *     be given, and the project note (only for a project other than the
 *     default one). Also the one line Tool and skill secrets says. Pure:
 *     no fetch, no React, so the words have their own test.
 *
 * Usage:
 *     accountLine(row)           // "As acme-bot · token ending 4f2a"
 *     accountMore(row)           // ["All projects", "Saved by ada"]
 *     usePill(use, "acme-bot")   // "As acme-bot", or "Shared names only"
 *     projectNote("research")    // "Uses and shares are for the project research."
 *     needsYouLine(need)         // "triage/bot (from triage) ran GitHub in default and was refused: …"
 *     shareable(body, row)       // the declared names this entry is not shared with yet
 *     shareChangedLine(share, t) // a share made for an earlier version of the service: Share again
 *
 * Notes:
 *     - Nothing here holds a value: the API returns none.
 *     - A declared name with a ``*`` is a pattern, not a principal: it is
 *       never offered as a share, and its bundle is named in the hint.
 */

export type OrgEntryState = "connected" | "needs_connection" | "needs_reconnect";

export interface OrgEntryUse {
  consumer: string;
  server_id: string;
  title: string;
  /** organization: reads the entry itself; caller: uses it only for a service principal it is shared with. */
  acts_as: "organization" | "caller";
  on: boolean;
  recorded: boolean;
  /** The admin who last switched it in this project. */
  by?: string;
  /** Allowed before the organization changed where its own service sends the credential: it uses nothing until an
   *  admin allows it again. */
  service_changed?: boolean;
}

export interface OrgEntryShare {
  principal: string;
  project_id: string;
  bundle: string;
  by: string;
  since: number;
  /** Made for an earlier version of the organization's own service, or for none: it gives nothing until an admin
   *  shares it again. */
  service_changed?: boolean;
}

export interface OrgEntryRow {
  entry: string;
  title: string;
  source: string;
  state: OrgEntryState;
  kind: string;
  scope: "" | "organization" | "project";
  project_id: string | null;
  account: string;
  last4: string;
  expires_at: string | null;
  checked_at: string | null;
  reconnect_reason: string;
  made_by: string;
  made_at: string | null;
  used_by: OrgEntryUse[];
  shared_with: OrgEntryShare[];
  replaces: { account: string; last4: string; state: string } | null;
}

export interface ServerKeyRow {
  entry: string;
  server_id: string;
  title: string;
  used_by: string[];
}

export interface NeedsYouRow {
  what: "reconnect" | "share";
  entry: string;
  title: string;
  principal: string;
  bundle: string;
  consumer: string;
  project_id: string;
  at: number;
  reason: string;
}

export interface ServicePrincipalRow {
  principal: string;
  bundle: string;
}

export interface AddableService {
  entry: string;
  title: string;
  help: string;
  source: string;
}

export interface OrganizationLockbox {
  tenant_id: string;
  project_id: string;
  entries: OrgEntryRow[];
  server_keys: ServerKeyRow[];
  needs_you: NeedsYouRow[];
  service_principals: ServicePrincipalRow[];
  services: AddableService[];
}

/** The Credentials page's tabs, in their order. */
export const CREDENTIALS_TABS = {
  lockbox: "Your lockbox",
  organization: "Organization accounts",
  tools: "Tool and skill secrets",
  stored: "All stored credentials",
} as const;

/** What Tool and skill secrets says in one line; the rest is behind its info icon. */
export const TOOL_SECRETS_INTRO = "Secrets each installed tool or skill keeps, for the organization or for one person.";
export const TOOL_SECRETS_MORE =
  "A bundle keeps values for this organization (organization scope) or for one person (user scope), and the secrets "
  + "set on it. They are read only here: set a bundle's secrets in its drawer under Tools and skills › Bundles. "
  + "Remove deletes a row; uninstalling a bundle deletes its whole space.";

/** What Organization accounts says in one sentence; the rest is behind its info icon (``ORG_LOCKBOX_MORE``). */
export const ORG_LOCKBOX_INTRO =
  "Accounts your organization owns, such as a bot or team account, for tools that act as the organization and for "
  + "work no person runs.";

export const ORG_LOCKBOX_MORE =
  "Servers you install to act as the organization use them, and so does work with no person behind it, such as a "
  + "bundle's nightly job, once you share an account with the name it runs as. A person's own calls never use them. "
  + "Once a token is saved nobody sees it again, you included.";

/** The line under an account's name: who it acts as and the token's last four ("acme-bot · token ending 4f2a"). */
export function accountLine(row: Pick<OrgEntryRow, "account" | "last4" | "kind">): string {
  if (!row.kind) return "";
  return [row.account ? `As ${row.account}` : "", row.last4 ? `token ending ${row.last4}` : "token"]
    .filter(Boolean).join(" · ").replace(/^token/, "Token");
}

/** The facts behind an account's info icon: where it serves, when it expires and who saved it. */
export function accountMore(row: Pick<OrgEntryRow, "scope" | "made_by" | "expires_at">): string[] {
  const facts: string[] = [];
  if (row.scope) facts.push(row.scope === "project" ? "Only this project" : "All projects");
  if (row.expires_at) facts.push(`Expires ${row.expires_at.slice(0, 10)}`);
  if (row.made_by) facts.push(`Saved by ${row.made_by}`);
  return facts;
}

/** The project uses and shares are for, said only when it is not the organization's default project. */
export function projectNote(projectId: string): string {
  return projectId && projectId !== "default" ? `Uses and shares are for the project ${projectId}.` : "";
}

/** The pill beside a server under Used by: whose name it acts in. */
export function usePill(use: Pick<OrgEntryUse, "acts_as">, account: string): string {
  return use.acts_as === "organization" ? `As ${account || "the organization"}` : "Shared names only";
}

export const STATE_WORDS: Record<OrgEntryState, string> = {
  connected: "Connected",
  needs_reconnect: "Needs a new token",
  needs_connection: "Not set up",
};

export const STATE_COLOR: Record<OrgEntryState, string> = {
  connected: "success",
  needs_reconnect: "warning",
  needs_connection: "default",
};

const REASON_WORDS: Record<string, string> = {
  check_failed: "the service refused it",
  expired: "it expired",
  unreadable: "it can't be read",
  organization_changed_service: "your organization changed the service since it was saved",
};

/** Why an entry needs a new token, in words. */
export function reconnectWords(reason: string): string {
  return REASON_WORDS[reason] ?? (reason ? reason.replace(/_/g, " ") : "it stopped working");
}

/** What a server's row says when it was allowed before the organization changed its service (no switch follows,
 *  only Allow again). */
export function useChangedLine(serviceTitle: string): string {
  return `Your organization changed where ${serviceTitle} is sent since this was switched on, so it uses nothing `
    + "until you allow it again.";
}

/** The button that allows such a use again. */
export const ALLOW_USE_AGAIN = "Allow again";

/** What a server does with the organization's entry, beside its switch. */
export function useLine(use: Pick<OrgEntryUse, "acts_as" | "title" | "on" | "recorded">, account: string): string {
  const who = account || "the organization's account";
  if (use.acts_as === "organization") {
    return use.on
      ? `Acts as ${who} for everyone who uses it in this project.`
      : `Would act as ${who} for everyone who uses it in this project. Off until you switch it on.`;
  }
  return use.on
    ? "Acts as each person. It uses this entry only for the names it is shared with below."
    : "Acts as each person. Off: the names it is shared with below can't use this entry through it until you "
      + "switch it on.";
}

/** What "Shared with" says of sharing, above its list. */
export function sharingNote(account: string): string {
  return "Schedules and event handlers of installed bundles run as names of their own. Share this entry with one, "
    + `and its runs in this project act as ${account || "the organization's account"} through each server under `
    + "Used by that you switch on. Sharing switches no server on.";
}

/** The "Shared with" line for one share. */
export function shareLine(share: Pick<OrgEntryShare, "principal" | "bundle">): string {
  return share.bundle
    ? `Runs of ${share.principal}, declared by the ${share.bundle} bundle, use this entry.`
    : `${share.principal}: no installed bundle declares it now, so nothing uses this entry as it.`;
}

/** The "Shared with" line for a share made before the organization made its service again (Share again follows). */
export function shareChangedLine(share: Pick<OrgEntryShare, "principal">, serviceTitle: string): string {
  return `Your organization made ${serviceTitle} again since this was shared, so runs of ${share.principal} use `
    + "nothing until you share it again.";
}

/** The button that shares such an entry again. */
export const SHARE_AGAIN = "Share again";

/** One "Needs you" row in words. */
export function needsYouLine(need: NeedsYouRow, project: string): string {
  if (need.what === "reconnect") {
    return `The ${need.title} token needs replacing: ${reconnectWords(need.reason)}. Until then, nothing uses it.`;
  }
  const from = need.bundle ? ` (from the ${need.bundle} bundle)` : "";
  const where = need.project_id && need.project_id !== project ? ` in ${need.project_id}` : "";
  const server = need.consumer.replace(/^mcp:/, "");
  return `Work that runs as ${need.principal}${from} called ${server}${where} and was refused: no ${need.title} entry `
    + "is shared with it.";
}

/** The declared names a share can be given for this entry: no pattern, and none it is shared with already. */
export function shareable(body: Pick<OrganizationLockbox, "service_principals">,
                          row: Pick<OrgEntryRow, "shared_with">): ServicePrincipalRow[] {
  const taken = new Set(row.shared_with.map((s) => s.principal));
  return body.service_principals.filter((p) => !p.principal.includes("*") && !taken.has(p.principal));
}

/** The declared patterns (``triage/jobs/*``), named so the admin can type a name they cover. */
export function patternHint(body: Pick<OrganizationLockbox, "service_principals">): string {
  const patterns = body.service_principals.filter((p) => p.principal.includes("*"));
  if (!patterns.length) return "";
  return "Also any name these cover: " + patterns.map((p) => `${p.principal} (${p.bundle})`).join(", ") + ".";
}

/** What removing an entry does, said before it is done. */
export function removeWarning(row: Pick<OrgEntryRow, "title" | "used_by" | "shared_with" | "scope">): string {
  const servers = row.used_by.filter((u) => u.on).length;
  const shares = row.shared_with.length;
  const parts = [`Removes the organization's ${row.title} token`];
  parts.push(row.scope === "project" ? "for this project" : "for all projects");
  let text = parts.join(" ") + ".";
  if (servers) text += ` ${servers === 1 ? "The server that uses it stops" : `The ${servers} servers that use it stop`} at once.`;
  if (shares) text += ` What it is shared with is forgotten where no other token takes its place.`;
  return text + " This can't be undone.";
}
