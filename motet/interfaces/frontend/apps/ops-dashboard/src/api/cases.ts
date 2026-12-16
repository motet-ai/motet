/**
 * Motet - Ops Dashboard - Cases API
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-25
 *
 * Description:
 *     Calls for an organization's cases (``/api/v1/cases``, its tenant
 *     admins and platform admins, in the Manage scope): list them, the open
 *     cases that cover one person (``fetchCoveringCases``, which Artifacts
 *     and Memory use to offer a case instead of asking for a reason), open,
 *     renew and close one, and search inside one (``searchCase``: the
 *     covered people's files or conversations, its holder only; the API
 *     records the query for each person searched first). Opening, renewing and closing each write an
 *     Audit row before the change; a refusal (403 not an admin, not the
 *     holder, or the setting is off; 409 not open; 422 invalid) or a row
 *     that cannot be written (503) is raised as an ``HttpError`` carrying
 *     the API's message.
 *
 *     The case shapes and the pure rules are in ``adminAccessRules.ts`` and
 *     ``caseSearchRules.ts``, both re-exported here. A refusal carries the
 *     API's ``code`` on the ``HttpError`` (``admin_access_off`` when the
 *     setting is off).
 *
 * Usage:
 *     const { cases, admin_data_access } = await fetchCases(scope);
 *     const covering = coveringCase((await fetchCoveringCases(scope, personId)).cases);
 *
 * Notes:
 *     - The scope's organization and project are sent as ``tenant_id`` /
 *       ``project_id``; a project case covers only that project.
 */
import { getAuthHeaders, readHttpError } from "./http";
import { scopedUrl } from "./scope";
import type { Scope } from "../hooks/useScope";
import type { CaseList, CaseOpenRequest, CaseView } from "./adminAccessRules";
import type { CaseSearchRequest, CaseSearchResponse } from "./caseSearchRules";

export * from "./adminAccessRules";
export * from "./caseSearchRules";

const BASE = "/api/v1/cases";

async function call<T>(url: string, method = "GET", body?: unknown): Promise<T> {
  const response = await fetch(url, {
    method,
    headers: body === undefined ? getAuthHeaders() : { ...getAuthHeaders(), "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (!response.ok) throw await readHttpError(response);
  return response.json() as Promise<T>;
}

/** The organization's open cases, then those ended in the last 30 days. */
export function fetchCases(scope: Scope): Promise<CaseList> {
  return call(scopedUrl(BASE, scope, { include_ended: true }));
}

/** The open cases that cover one person (in the scope's project, for a project case), and the setting. */
export function fetchCoveringCases(scope: Scope, personId: string): Promise<CaseList> {
  return call(scopedUrl(BASE, scope, { subject_id: personId }));
}

export function openCase(scope: Scope, body: CaseOpenRequest): Promise<CaseView> {
  return call(scopedUrl(BASE, scope), "POST", body);
}

/** Move an open case's end to ``days`` from now; only its holder may. */
export function renewCase(scope: Scope, caseId: string, days: number): Promise<CaseView> {
  return call(scopedUrl(`${BASE}/${encodeURIComponent(caseId)}/renew`, scope), "POST", { days });
}

/** End an open case now. */
export function closeCase(scope: Scope, caseId: string): Promise<CaseView> {
  return call(scopedUrl(`${BASE}/${encodeURIComponent(caseId)}/close`, scope), "POST", {});
}

/** Add a diagnostics part to an open case, or renew it, for ``hours`` from now; only its holder may. */
export function renewDiagnostics(scope: Scope, caseId: string, hours: number): Promise<CaseView> {
  return call(scopedUrl(`${BASE}/${encodeURIComponent(caseId)}/diagnostics`, scope), "POST", { hours });
}

/** End a case's diagnostics part now; any admin may. */
export function endDiagnostics(scope: Scope, caseId: string): Promise<CaseView> {
  return call(scopedUrl(`${BASE}/${encodeURIComponent(caseId)}/diagnostics/end`, scope), "POST", {});
}

/** Search the content of the people an open case of the caller's covers; never snippets, passages or titles. */
export function searchCase(scope: Scope, caseId: string, body: CaseSearchRequest): Promise<CaseSearchResponse> {
  return call(scopedUrl(`${BASE}/${encodeURIComponent(caseId)}/search`, scope), "POST", body);
}

/** The React Query key of a person's covering cases, so a case change can refresh every dialog. */
export function coveringCasesKey(scope: Scope, personId: string | null | undefined) {
  return ["cases", "covering", scope.tenantId, scope.projectId, personId] as const;
}
