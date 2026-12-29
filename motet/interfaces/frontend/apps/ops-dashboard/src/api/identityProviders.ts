/**
 * Motet - Ops Dashboard - App sign-ins API client
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-28
 *
 * Description:
 *     Calls for Organization › App sign-ins: an organization's identity
 *     providers (GET / POST /api/v1/identity-providers, PATCH / DELETE
 *     .../{id}), a page of the people one has signed in (GET
 *     .../{id}/people), and cutting one of those people off: disable,
 *     enable and sign out (POST /api/v1/grants/principals/{id}/disable,
 *     /enable, /sign-out) with the list of who is disabled (GET
 *     /api/v1/grants/principals/disabled). The types and pure rules are in
 *     ./identityProviderRules and re-exported here.
 *
 * Dependencies:
 *     - ./http: getJson, getAuthHeaders, readHttpError
 *     - ./scope: scopedUrl, organizationScope
 *
 * Usage:
 *     useQuery({ queryKey: providerKeys.list(tenantId), queryFn: () => fetchProviders(scope) })
 *     await changeProvider(scope, "portal", { disabled: true })
 */
import { getAuthHeaders, getJson, readHttpError } from "./http";
import type { IdentityProvider, IdentityProviderList, ProviderBody, ProviderPeoplePage } from "./identityProviderRules";
import { PEOPLE_PAGE_SIZE } from "./identityProviderRules";
import { organizationScope, scopedUrl } from "./scope";
import type { Scope } from "../hooks/useScope";

export * from "./identityProviderRules";

const BASE = "/api/v1/identity-providers";
const PRINCIPALS = "/api/v1/grants/principals";

export const providerKeys = {
  list: (tenantId: string | null) => ["identity-providers", tenantId] as const,
  people: (tenantId: string | null, providerId: string) => ["identity-providers", tenantId, providerId, "people"] as const,
  disabled: (tenantId: string | null) => ["identity-providers", tenantId, "disabled"] as const,
};

const url = (path: string, scope: Scope, extra?: Record<string, string | number | null | undefined>) =>
  scopedUrl(path, organizationScope(scope), extra);

async function send<T>(target: string, method: "POST" | "PATCH" | "DELETE", body?: unknown): Promise<T> {
  const response = await fetch(target, {
    method,
    headers: body === undefined ? getAuthHeaders() : { ...getAuthHeaders(), "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (!response.ok) throw await readHttpError(response);
  return (response.status === 204 ? undefined : await response.json()) as T;
}

export const fetchProviders = (scope: Scope) => getJson<IdentityProviderList>(url(BASE, scope));

/** Add a provider; its keys are read once before it is stored, so one whose keys cannot be read is refused. */
export const createProvider = (scope: Scope, body: ProviderBody) => send<IdentityProvider>(url(BASE, scope), "POST", body);

/** Change the fields given, or disable or enable the provider (``disabled``). */
export const changeProvider = (scope: Scope, providerId: string, body: ProviderBody) =>
  send<IdentityProvider>(url(`${BASE}/${encodeURIComponent(providerId)}`, scope), "PATCH", body);

/** Delete a disabled provider. What its people made stays. */
export const deleteProvider = (scope: Scope, providerId: string) =>
  send<void>(url(`${BASE}/${encodeURIComponent(providerId)}`, scope), "DELETE");

/** One page of the people a provider signed in, most recently seen first. */
export const fetchProviderPeople = (scope: Scope, providerId: string, cursor?: string | null) =>
  getJson<ProviderPeoplePage>(
    url(`${BASE}/${encodeURIComponent(providerId)}/people`, scope, { limit: PEOPLE_PAGE_SIZE, cursor }));

/** The ids of the organization's disabled principals. */
export async function fetchDisabledPrincipals(scope: Scope): Promise<string[]> {
  const listed = await getJson<{ principals?: string[] }>(url(`${PRINCIPALS}/disabled`, scope));
  return listed.principals ?? [];
}

const principalAction = (scope: Scope, principalId: string, action: "disable" | "enable" | "sign-out") =>
  send<unknown>(url(`${PRINCIPALS}/${encodeURIComponent(principalId)}/${action}`, scope), "POST");

/** Refuse the person on every route within 5 seconds, whatever token they hold. */
export const disablePerson = (scope: Scope, principalId: string) => principalAction(scope, principalId, "disable");

/** Accept the person again; a token issued before now stays refused. */
export const enablePerson = (scope: Scope, principalId: string) => principalAction(scope, principalId, "enable");

/** Refuse every token issued to the person before now; they stay enabled. */
export const signOutPerson = (scope: Scope, principalId: string) => principalAction(scope, principalId, "sign-out");
