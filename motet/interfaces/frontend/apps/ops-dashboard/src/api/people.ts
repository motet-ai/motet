/**
 * Motet - Ops Dashboard - People API
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-17
 *
 * Description:
 *     The organization's people (GET /api/v1/people) for Organization ›
 *     People, its query key, giving or taking a role
 *     (PUT / DELETE /api/v1/people/{id}/roles/{role}), and removing a
 *     person or undoing that (DELETE /api/v1/people/{id}, POST
 *     .../restore), and invitations (POST /api/v1/people/invitations,
 *     POST .../{id}/resend, DELETE .../{id}), and the services each person
 *     connected in their Lockbox (GET /api/v1/people/services, read only).
 *     The types and pure rules are in ./peopleRules and re-exported here.
 *
 * Dependencies:
 *     - ./http: getJson, getAuthHeaders, readHttpError
 *     - ./scope: scopedUrl, organizationScope
 *
 * Usage:
 *     useQuery({ queryKey: peopleKeys.list(tenantId), queryFn: () => fetchPeople(scope) })
 *     await saveRoles(scope, person.principal_id, roleChanges(person.roles, wanted))
 */
import { getAuthHeaders, getJson, readHttpError } from "./http";
import type { InvitationSent, PeopleList, PeopleServices, PersonRemoval, PersonRoles } from "./peopleRules";
import { organizationScope, scopedUrl } from "./scope";
import type { Scope } from "../hooks/useScope";

export * from "./peopleRules";

export const peopleKeys = {
  list: (tenantId: string | null) => ["people", tenantId] as const,
  services: (tenantId: string | null) => ["people", tenantId, "services"] as const,
};

export const fetchPeople = (scope: Scope) => getJson<PeopleList>(scopedUrl("/api/v1/people", organizationScope(scope)));

/** Each person's connected services and their state; never a value, an account or an expiry. */
export const fetchPeopleServices = (scope: Scope) =>
  getJson<PeopleServices>(scopedUrl("/api/v1/people/services", organizationScope(scope)));

async function changeRole(scope: Scope, principalId: string, role: string, give: boolean): Promise<PersonRoles> {
  const path = `/api/v1/people/${encodeURIComponent(principalId)}/roles/${encodeURIComponent(role)}`;
  const response = await fetch(scopedUrl(path, organizationScope(scope)), {
    method: give ? "PUT" : "DELETE",
    headers: getAuthHeaders(),
  });
  if (!response.ok) throw await readHttpError(response);
  return response.json();
}

/**
 * Give then take the listed roles, one request each. Roles are given first, so
 * swapping one admin for another never leaves the organization without one.
 * Stops at the first refusal; what was already changed stays changed.
 */
export async function saveRoles(
  scope: Scope, principalId: string, changes: { give: string[]; take: string[] },
): Promise<void> {
  for (const role of changes.give) await changeRole(scope, principalId, role, true);
  for (const role of changes.take) await changeRole(scope, principalId, role, false);
}

async function personAction(scope: Scope, principalId: string, method: "DELETE" | "POST", suffix = ""): Promise<PersonRemoval> {
  const path = `/api/v1/people/${encodeURIComponent(principalId)}${suffix}`;
  const response = await fetch(scopedUrl(path, organizationScope(scope)), { method, headers: getAuthHeaders() });
  if (!response.ok) throw await readHttpError(response);
  return response.json();
}

/** Remove a person from the organization: their work there stops at once; their data stays. */
export const removePerson = (scope: Scope, principalId: string) => personAction(scope, principalId, "DELETE");

/** Undo a removal. Roles, duties and devices are not given back. */
export const restorePerson = (scope: Scope, principalId: string) => personAction(scope, principalId, "POST", "/restore");

/** What inviting several people did: who was mailed, and who was not with the reason. */
export interface InviteResult {
  sent: InvitationSent[];
  failed: { email: string; reason: string }[];
}

/** Invite each address, one request each; a refusal for one does not stop the rest. */
export async function invitePeople(scope: Scope, emails: string[], roles: string[] = []): Promise<InviteResult> {
  const result: InviteResult = { sent: [], failed: [] };
  for (const email of emails) {
    const response = await fetch(scopedUrl("/api/v1/people/invitations", organizationScope(scope)), {
      method: "POST",
      headers: { ...getAuthHeaders(), "Content-Type": "application/json" },
      body: JSON.stringify({ email, roles }),
    });
    if (response.ok) result.sent.push(await response.json());
    else result.failed.push({ email, reason: (await readHttpError(response)).message });
  }
  return result;
}

async function invitationAction(scope: Scope, invitationId: string, method: "POST" | "DELETE", suffix = ""): Promise<void> {
  const path = `/api/v1/people/invitations/${encodeURIComponent(invitationId)}${suffix}`;
  const response = await fetch(scopedUrl(path, organizationScope(scope)), { method, headers: getAuthHeaders() });
  if (!response.ok) throw await readHttpError(response);
}

/** Mail an invitation again. */
export const resendInvitation = (scope: Scope, invitationId: string) => invitationAction(scope, invitationId, "POST", "/resend");

/** Cancel an invitation; its link stops working. */
export const cancelInvitation = (scope: Scope, invitationId: string) => invitationAction(scope, invitationId, "DELETE");
