/**
 * Motet - Ops Dashboard - Organization lockbox API
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-23
 *
 * Description:
 *     The organization's own lockbox for Credentials › Organization accounts
 *     (GET /api/v1/lockbox/organization), its query key, and the admin's
 *     changes: save a token, check it, remove it, switch a server's use and
 *     share an entry with a service principal. Uses and shares are for the
 *     page's project. The types and words are in ./organizationLockboxRules
 *     and re-exported here.
 *
 * Dependencies:
 *     - ./http: getJson, getAuthHeaders, readHttpError
 *     - ./scope: scopedUrl
 *
 * Usage:
 *     useQuery({ queryKey: organizationLockboxKeys.list(scope), queryFn: () => fetchOrganizationLockbox(scope) })
 *     await saveOrganizationToken(scope, "github", token, true)
 *     await shareOrganizationEntry(scope, "github", "triage/bot", true)
 */
import { getAuthHeaders, getJson, readHttpError } from "./http";
import { scopedUrl } from "./scope";
import type { Scope } from "../hooks/useScope";
import type { OrgEntryRow, OrganizationLockbox } from "./organizationLockboxRules";

export * from "./organizationLockboxRules";

const BASE = "/api/v1/lockbox/organization";
const entryPath = (entry: string) => `${BASE}/entries/${encodeURIComponent(entry)}`;

export const organizationLockboxKeys = {
  list: (scope: Scope) => ["organization-lockbox", scope.tenantId, scope.projectId] as const,
};

/** The organization's entries for the page's project, its server keys and what needs the admin; never a value. */
export const fetchOrganizationLockbox = (scope: Scope) => getJson<OrganizationLockbox>(scopedUrl(BASE, scope));

async function send<T>(scope: Scope, method: string, path: string, body?: unknown,
                       extra?: Record<string, string>): Promise<T> {
  const response = await fetch(scopedUrl(path, scope, extra), {
    method,
    headers: { ...getAuthHeaders(), ...(body === undefined ? {} : { "Content-Type": "application/json" }) },
    ...(body === undefined ? {} : { body: JSON.stringify(body) }),
  });
  if (!response.ok) throw await readHttpError(response);
  return response.json();
}

/** Save the organization's token for a service; checked with the service first and never returned. */
export const saveOrganizationToken = (scope: Scope, entry: string, token: string, everyProject: boolean) =>
  send<OrgEntryRow>(scope, "PUT", entryPath(entry), { token, every_project: everyProject });

/** Ask the service whether the organization's token still works. */
export const checkOrganizationEntry = (scope: Scope, entry: string) =>
  send<{ outcome: string; account: string; detail: string }>(scope, "POST", `${entryPath(entry)}/check`);

/** Remove the organization's entry the project uses (or the one ``which`` names). */
export const removeOrganizationEntry = (scope: Scope, entry: string, which?: "project" | "organization") =>
  send<{ removed: boolean }>(scope, "DELETE", entryPath(entry), undefined, which ? { scope: which } : undefined);

/** Switch an installed server's use of the organization's entry in the page's project. ``approveChanged`` allows a
 *  use again after the organization changed where its service sends the credential; a switch never does. */
export const setOrganizationUse = (scope: Scope, entry: string, consumer: string, on: boolean, approveChanged = false) =>
  send<OrgEntryRow>(scope, "PUT", `${entryPath(entry)}/uses/${encodeURIComponent(consumer)}`,
                    approveChanged ? { on, approve_changed: true } : { on });

/** Share the organization's entry with a service principal in the page's project, or stop. */
export const shareOrganizationEntry = (scope: Scope, entry: string, principal: string, shared: boolean) =>
  send<{ shared: boolean }>(scope, "PUT", `${entryPath(entry)}/shares`, { principal, shared });
