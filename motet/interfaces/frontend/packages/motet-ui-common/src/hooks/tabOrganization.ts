/**
 * Motet - Motet UI Common - Tab Organization
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-13
 *
 * Description:
 *     The organization a tab works in. One sign-in (``SSO_TOKEN_PREFIX``,
 *     shared by Chat Explorer and Manage) serves every organization the
 *     person belongs to: the token's ``organization`` claim lists them. The
 *     address names the tab's organization as the first path segment after
 *     the app's base (``/chat/acme``, ``/manage/acme/cost``); the tab keeps
 *     it in sessionStorage and the auth session sends it on every API
 *     request as ``X-Motet-Organization``. An address that names none takes
 *     the browser's last-used organization when the person still belongs to
 *     it, else the first one the token lists, and is rewritten to show it.
 *     An address that names an organization the token does not list is
 *     refused (``not_member``): the app shows a page, it does not pick
 *     another. Switching stores the choice and loads the address of the
 *     other organization; it never signs in again.
 *
 * Dependencies:
 *     - jwtClaims: decodeJwtPayload (the token's claims, unverified)
 *     - Browser sessionStorage (per tab), localStorage (last used), location
 *
 * Usage:
 *     enterOrganizationFromUrl("/chat", storedJwt); // main.tsx, before the first request
 *     const org = tabOrganizationFor(jwt);         // "" when the token lists none
 *     const where = resolvePathOrganization(jwt);  // named | missing | not_member | unlisted
 *     switchOrganization("demo-org");              // loads /chat/demo-org
 *
 * Notes:
 *     - Reading memberships from the token here only chooses what to send;
 *       the API checks the header against the verified token (403
 *       ``organization_not_member``).
 *     - A token without the membership claim (a single-tenant identity
 *       provider) gets no header, and its address is left as it is
 *       (``unlisted``).
 *     - An organization id is lowercase letters, digits, ``_`` and ``-``
 *       (``ORGANIZATION_ID_PATTERN``, the server's tenant id rule), so a
 *       path segment needs no encoding.
 */

import { decodeJwtPayload } from "./jwtClaims";

/** localStorage prefix of the one SSO sign-in both apps share. */
export const SSO_TOKEN_PREFIX = "motet";
export const ORGANIZATION_HEADER = "X-Motet-Organization";
/** What an organization id looks like (the server's tenant id rule). */
export const ORGANIZATION_ID_PATTERN = /^[a-z0-9][a-z0-9_-]{0,62}$/;
const TAB_ORGANIZATION_KEY = "motet_organization";
const LAST_ORGANIZATION_KEY = "motet_last_organization";

function normalize(value: unknown): string {
  return typeof value === "string" ? value.trim().toLowerCase() : "";
}

/** Every organization the token's ``organization`` claim lists, in claim order. */
export function jwtMemberships(jwt: string): string[] {
  const claim = decodeJwtPayload(jwt || "")?.organization;
  let ids: string[] = [];
  if (Array.isArray(claim)) ids = claim.map(normalize);
  else if (claim && typeof claim === "object") ids = Object.keys(claim).map(normalize);
  else ids = [normalize(claim)];
  return Array.from(new Set(ids.filter(Boolean)));
}

function read(storage: () => Storage, key: string): string {
  try {
    return normalize(storage().getItem(key));
  } catch {
    return "";
  }
}

function write(storage: () => Storage, key: string, value: string): void {
  try {
    storage().setItem(key, value);
  } catch {
    // Private mode — the choice lasts for this page only.
  }
}

/** The organization this tab chose, or "". */
export function readTabOrganization(): string {
  return read(() => sessionStorage, TAB_ORGANIZATION_KEY);
}

/** Make ``org`` this tab's organization and the browser's last used. */
export function writeTabOrganization(org: string): void {
  const value = normalize(org);
  if (!value) return;
  write(() => sessionStorage, TAB_ORGANIZATION_KEY, value);
  write(() => localStorage, LAST_ORGANIZATION_KEY, value);
}

// The app this page belongs to, set once by ``adoptOrganizationFromUrl``.
let appBase = "";
let keepPageOnSwitch = true;

function trimBase(base: string): string {
  return `/${String(base || "").replace(/^\/+|\/+$/g, "")}`.replace(/^\/$/, "");
}

function segmentsAfter(base: string, pathname: string): string[] | null {
  const root = trimBase(base);
  const path = String(pathname || "");
  if (path !== root && !path.startsWith(`${root}/`)) return null;
  return path.slice(root.length).split("/").filter(Boolean);
}

/** The organization ``pathname`` names: its first segment after ``base``; "" when there is none or it is not an id. */
export function organizationFromPath(base: string, pathname?: string): string {
  const segments = segmentsAfter(base, pathname ?? window.location.pathname);
  const value = normalize(segments?.[0]);
  return ORGANIZATION_ID_PATTERN.test(value) ? value : "";
}

/** The app's base with ``org`` after it: the address every link inside the app is relative to. */
export function organizationBasePath(base: string, org: string): string {
  const value = normalize(org);
  return value ? `${trimBase(base)}/${value}` : trimBase(base);
}

export interface AdoptOrganizationOptions {
  /** The path to read (default: this page's). */
  pathname?: string;
  /** Switching keeps the page and query (Manage) or opens the other organization's start page (Chat). Default true. */
  keepPageOnSwitch?: boolean;
}

/**
 * Take the organization the address names as this tab's (call before the first request).
 * ``base`` is the app's own path (``/chat``, ``/manage``); it is remembered for ``organizationUrl``.
 */
export function adoptOrganizationFromUrl(base: string, options: AdoptOrganizationOptions = {}): string {
  appBase = trimBase(base);
  keepPageOnSwitch = options.keepPageOnSwitch !== false;
  let value = "";
  try {
    value = organizationFromPath(appBase, options.pathname);
  } catch {
    value = "";
  }
  // The tab only: it becomes the browser's last used once a token lists it.
  if (value) write(() => sessionStorage, TAB_ORGANIZATION_KEY, value);
  return value;
}

/** The membership a tab works in: its own choice, else the last used, else the first; "" with none. */
export function chooseOrganization(memberships: string[], tab: string, last: string): string {
  if (tab && memberships.includes(tab)) return tab;
  if (last && memberships.includes(last)) return last;
  return memberships[0] || "";
}

/** The organization to send with ``jwt`` from this tab; remembers the choice. "" when the token lists none. */
export function tabOrganizationFor(jwt: string): string {
  const memberships = jwtMemberships(jwt);
  const tab = readTabOrganization();
  const chosen = chooseOrganization(memberships, tab, read(() => localStorage, LAST_ORGANIZATION_KEY));
  if (chosen && chosen !== tab) write(() => sessionStorage, TAB_ORGANIZATION_KEY, chosen);
  return chosen;
}

/**
 * ``href`` (default: this page) in ``org``: the organization segment replaced, or added when the address names none.
 * ``keepPage`` false drops the rest of the path, the query and the hash.
 */
export function organizationUrl(org: string, href?: string, base: string = appBase, keepPage: boolean = keepPageOnSwitch): string {
  const url = new URL(href ?? window.location.href);
  const rest = (segmentsAfter(base, url.pathname) ?? []).slice(1);
  const root = organizationBasePath(base, org);
  if (!keepPage) {
    url.pathname = root;
    url.search = "";
    url.hash = "";
    return url.toString();
  }
  url.pathname = rest.length ? `${root}/${rest.join("/")}` : root;
  return url.toString();
}

/** Work in ``org`` in this tab: store it and load its address (never a new sign-in). */
export function switchOrganization(org: string): void {
  writeTabOrganization(org);
  window.location.assign(organizationUrl(org));
}

/**
 * The app's entry call: adopt the organization the address names. With a stored ``jwt`` and an address
 * that names none, rewrite the address to the organization the tab works in (no reload) and adopt that.
 * Returns the organization the address names afterwards, "" when it still names none (signed out).
 */
export function enterOrganizationFromUrl(base: string, jwt: string, options: AdoptOrganizationOptions = {}): string {
  const named = adoptOrganizationFromUrl(base, options);
  if (named || !jwt) return named;
  const where = resolvePathOrganization(jwt, options.pathname);
  if (where.status !== "missing" || !where.organization) return named;
  try {
    const target = new URL(organizationUrl(where.organization, undefined, base, true));
    window.history.replaceState(window.history.state, "", `${target.pathname}${target.search}${target.hash}`);
  } catch {
    return named;
  }
  return adoptOrganizationFromUrl(base, options);
}

/** Where an address stands for a token: see ``resolvePathOrganization``. */
export type PathOrganizationStatus = "named" | "missing" | "not_member" | "unlisted";

export interface PathOrganization {
  status: PathOrganizationStatus;
  /** The organization the tab works in ("" for ``not_member`` and ``unlisted``). */
  organization: string;
  /** The organization the address names, or "". */
  named: string;
  /** Every organization the token lists. */
  memberships: string[];
}

/**
 * Compare the address with what ``jwt`` lists.
 *
 * - ``named``: the address names an organization the token lists; the tab works in it.
 * - ``missing``: the address names none; ``organization`` is the one to go to (last used, else the first listed).
 * - ``not_member``: the address names an organization the token does not list.
 * - ``unlisted``: the token carries no membership claim; the address is left alone.
 */
export function resolvePathOrganization(jwt: string, pathname?: string, base: string = appBase): PathOrganization {
  const memberships = jwtMemberships(jwt);
  let named = "";
  try {
    named = organizationFromPath(base, pathname);
  } catch {
    named = "";
  }
  if (!memberships.length) return { status: "unlisted", organization: "", named, memberships };
  if (!named) {
    const organization = chooseOrganization(
      memberships, readTabOrganization(), read(() => localStorage, LAST_ORGANIZATION_KEY),
    );
    return { status: "missing", organization, named, memberships };
  }
  if (!memberships.includes(named)) return { status: "not_member", organization: "", named, memberships };
  writeTabOrganization(named);
  return { status: "named", organization: named, named, memberships };
}
