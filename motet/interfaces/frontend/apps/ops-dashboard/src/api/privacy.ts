/**
 * Motet - Ops Dashboard - Privacy API
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-07
 *
 * Description:
 *     Calls for Manage › Privacy, for the organization's admins (the
 *     Manage scope's organization and project, the caller's own project
 *     under "All projects"):
 *
 *     - ``fetchRetention``: how long each kind of record is kept and who
 *       sets it (GET /api/v1/privacy/retention).
 *     - ``setAuditRetention``: the days the organization's audit rows are
 *       kept, 30 to the platform's maximum, or 0 for the platform's default
 *       (PUT /api/v1/tenants/{id}/audit-retention; Audit row first, 503 and
 *       nothing changed when it cannot be written).
 *     - ``deletePersonData``: delete all of one person's files,
 *       conversations, memory facts and connected accounts in the project, and replace their
 *       id on the project's Audit rows with a one-way stand-in, as chosen, with a
 *       reason (POST /api/v1/privacy/people/{id}/delete-all). The API
 *       records the deletion first (503 and nothing deleted when it
 *       cannot) and answers with the counts; it works under either admin
 *       data access setting.
 *
 *     Failures are ``HttpError`` with the API's message.
 *
 *     Shapes and pure helpers are in ``privacyRules.ts`` and re-exported.
 *
 * Usage:
 *     const { items } = await fetchRetention(scope);
 *     const counts = await deletePersonData(scope, personId, deleteAllBody(choice, reason));
 */
import { getAuthHeaders, readHttpError } from "./http";
import { scopedUrl } from "./scope";
import type { Scope } from "../hooks/useScope";
import type { PersonDataDeleteRequest, PersonDataDeleteResponse, RetentionResponse } from "./privacyRules";

export * from "./privacyRules";

const BASE = "/api/v1/privacy";

async function call<T>(url: string, method = "GET", body?: unknown): Promise<T> {
  const response = await fetch(url, {
    method,
    headers: body === undefined ? getAuthHeaders() : { ...getAuthHeaders(), "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (!response.ok) throw await readHttpError(response);
  return response.json() as Promise<T>;
}

export function fetchRetention(scope: Scope): Promise<RetentionResponse> {
  return call(scopedUrl(`${BASE}/retention`, scope));
}

export function setAuditRetention(tenantId: string, days: number): Promise<{ audit_retention_days?: number }> {
  return call(`/api/v1/tenants/${encodeURIComponent(tenantId)}/audit-retention`, "PUT", { days });
}

export function deletePersonData(scope: Scope, personId: string, body: PersonDataDeleteRequest): Promise<PersonDataDeleteResponse> {
  return call(scopedUrl(`${BASE}/people/${encodeURIComponent(personId)}/delete-all`, scope), "POST", body);
}
