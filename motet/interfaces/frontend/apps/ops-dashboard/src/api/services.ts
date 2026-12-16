/**
 * Motet - Ops Dashboard - Services API
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-20
 *
 * Description:
 *     The organization's Lockbox services for Credentials › Services
 *     (GET /api/v1/services), its query key, and setting what the
 *     organization does not allow with a service
 *     (PUT /api/v1/services/{service}/narrowing), and adding, changing and
 *     removing a token service of the organization's own (POST, PUT and
 *     DELETE /api/v1/services, GET .../removal first), and adding and
 *     changing a sign-in of its own (POST /api/v1/services/sign-ins, PUT
 *     .../{service}/sign-in). The types and pure
 *     rules are in ./servicesRules and re-exported here.
 *
 * Dependencies:
 *     - ./http: getJson, getAuthHeaders, readHttpError
 *     - ./scope: scopedUrl, organizationScope
 *
 * Usage:
 *     useQuery({ queryKey: servicesKeys.list(tenantId), queryFn: () => fetchServices(scope) })
 *     await saveNarrowing(scope, "github", { ...row.narrowed, read_only: true })
 *     await addService(scope, { ...EMPTY_FORM, title: "Acme CRM", hosts: ["api.crm.example"] })
 *     const removal = await fetchRemoval(scope, "org_acme_crm"); await removeService(scope, removal.service, removal.people)
 */
import { getAuthHeaders, getJson, readHttpError } from "./http";
import type {
  ServiceNarrowing, ServiceRemoval, ServiceRow, ServicesList, SignInServiceForm, TokenServiceForm,
} from "./servicesRules";
import { organizationScope, scopedUrl } from "./scope";
import type { Scope } from "../hooks/useScope";

export * from "./servicesRules";

export const servicesKeys = {
  list: (tenantId: string | null) => ["services", tenantId] as const,
};

/** Every service the organization's people can connect, with what reaches it; never a value or an account. */
export const fetchServices = (scope: Scope) => getJson<ServicesList>(scopedUrl("/api/v1/services", organizationScope(scope)));

async function send<T>(scope: Scope, method: string, path: string, body?: unknown, query = ""): Promise<T> {
  const url = scopedUrl(path, organizationScope(scope));
  const response = await fetch(query ? `${url}${url.includes("?") ? "&" : "?"}${query}` : url, {
    method,
    headers: { ...getAuthHeaders(), ...(body === undefined ? {} : { "Content-Type": "application/json" }) },
    ...(body === undefined ? {} : { body: JSON.stringify(body) }),
  });
  if (!response.ok) throw await readHttpError(response);
  return response.json();
}

const servicePath = (service: string) => `/api/v1/services/${encodeURIComponent(service)}`;

/** Add a token service of the organization's own (``org_<id>``); its row. */
export const addService = (scope: Scope, form: TokenServiceForm) =>
  send<ServiceRow>(scope, "POST", "/api/v1/services", form);

/** Change a token service the organization added; its row, with its revision raised when where it goes moved. */
export const changeService = (scope: Scope, service: string, form: TokenServiceForm) =>
  send<ServiceRow>(scope, "PUT", servicePath(service), form);

/** Add a sign-in of the organization's own with its OAuth client; its row, with the callback to register. */
export const addSignIn = (scope: Scope, form: SignInServiceForm) =>
  send<ServiceRow>(scope, "POST", "/api/v1/services/sign-ins", form);

/** Change a sign-in the organization added; an empty client secret keeps the stored one. */
export const changeSignIn = (scope: Scope, service: string, form: SignInServiceForm) =>
  send<ServiceRow>(scope, "PUT", `${servicePath(service)}/sign-in`, form);

/** What saving a changed form would do, by the server's own rule: whether each person is asked again. */
export interface ServiceChangePreview {
  service: string;
  revision: number;
  next_revision: number;
  asks_again: boolean;
  connected: number;
}

/** Ask the server whether saving this token service form asks each person again; nothing is saved. */
export const previewService = (scope: Scope, service: string, form: TokenServiceForm) =>
  send<ServiceChangePreview>(scope, "POST", `${servicePath(service)}/preview`, form);

/** Ask the server whether saving this sign-in form makes each person sign in again; nothing is saved. */
export const previewSignIn = (scope: Scope, service: string, form: SignInServiceForm) =>
  send<ServiceChangePreview>(scope, "POST", `${servicePath(service)}/sign-in/preview`, form);

/** How many people lose their connection if the service is removed. */
export const fetchRemoval = (scope: Scope, service: string) =>
  getJson<ServiceRemoval>(scopedUrl(`${servicePath(service)}/removal`, organizationScope(scope)));

/** Remove the service with every person's connection to it; ``people`` is the count the admin was shown. */
export const removeService = (scope: Scope, service: string, people: number) =>
  send<ServiceRemoval>(scope, "DELETE", servicePath(service), undefined, `people=${people}`);

/** Set the organization's four switches for a platform service; the service's row as it is now. */
export async function saveNarrowing(scope: Scope, service: string, narrowing: ServiceNarrowing): Promise<ServiceRow> {
  const path = `/api/v1/services/${encodeURIComponent(service)}/narrowing`;
  const response = await fetch(scopedUrl(path, organizationScope(scope)), {
    method: "PUT",
    headers: { ...getAuthHeaders(), "Content-Type": "application/json" },
    body: JSON.stringify(narrowing),
  });
  if (!response.ok) throw await readHttpError(response);
  return response.json();
}
