/**
 * Motet - Ops Dashboard - Action record API
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-27
 *
 * Description:
 *     Calls for the action record (``/api/v1/action-record``): where it is
 *     on and for how long (list, turn on, turn off), its reviewers (list,
 *     assign, remove), its entries (metadata, newest first) and opening one
 *     with its content (a read through the access check; every read but the
 *     person's own is recorded). A refusal (403, 404, 409, 422) is raised as
 *     an ``HttpError`` carrying the API's message.
 *
 *     The shapes and the pure rules are in ``actionRecordRules.ts``,
 *     re-exported here.
 *
 * Usage:
 *     const { scopes } = await fetchRecordScopes(scope);
 *     const { entries } = await fetchActionEntries(scope, { principalId: "ada" });
 *
 * Notes:
 *     - Settings and reviewers take the Manage scope's organization; the
 *       entries also take its project.
 */
import { getAuthHeaders, readHttpError } from "./http";
import { organizationScope, scopedUrl } from "./scope";
import type { Scope } from "../hooks/useScope";
import type {
  ActionEntryDetail,
  ActionEntryList,
  RecordScope,
  RecordScopeList,
  Reviewer,
  ReviewerList,
} from "./actionRecordRules";

export * from "./actionRecordRules";

const BASE = "/api/v1/action-record";

async function call<T>(url: string, method = "GET", body?: unknown): Promise<T> {
  const response = await fetch(url, {
    method,
    headers: body === undefined ? getAuthHeaders() : { ...getAuthHeaders(), "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (!response.ok) throw await readHttpError(response);
  return response.json() as Promise<T>;
}

export function fetchRecordScopes(scope: Scope): Promise<RecordScopeList> {
  return call(scopedUrl(`${BASE}/scopes`, organizationScope(scope)));
}

export function addRecordScope(
  scope: Scope,
  body: { project_id?: string | null; agent_id?: string | null; retention_days: number },
): Promise<RecordScope> {
  return call(scopedUrl(`${BASE}/scopes`, organizationScope(scope)), "POST", body);
}

export function removeRecordScope(scope: Scope, scopeId: string): Promise<RecordScope> {
  return call(scopedUrl(`${BASE}/scopes/${encodeURIComponent(scopeId)}`, organizationScope(scope)), "DELETE");
}

export function fetchReviewers(scope: Scope): Promise<ReviewerList> {
  return call(scopedUrl(`${BASE}/reviewers`, organizationScope(scope)));
}

export function assignReviewer(
  scope: Scope,
  body: { principal_id: string; project_id?: string | null; agent_id?: string | null },
): Promise<Reviewer> {
  return call(scopedUrl(`${BASE}/reviewers`, organizationScope(scope)), "POST", body);
}

export function removeReviewer(scope: Scope, grantId: string): Promise<Reviewer> {
  return call(scopedUrl(`${BASE}/reviewers/${encodeURIComponent(grantId)}`, organizationScope(scope)), "DELETE");
}

export interface EntryFilters {
  principalId?: string | null;
  conversationId?: string | null;
  agentId?: string | null;
  before?: string | null;
  /** Only entries at or after this time (ISO 8601). */
  since?: string | null;
  limit?: number;
}

/** Entries' metadata: an admin's are the organization's, a reviewer's those they review. */
export function fetchActionEntries(scope: Scope, filters: EntryFilters = {}): Promise<ActionEntryList> {
  const params = new URLSearchParams();
  if (filters.principalId) params.set("principal_id", filters.principalId);
  if (filters.agentId) params.set("agent_id", filters.agentId);
  if (filters.conversationId) params.set("conversation_id", filters.conversationId);
  if (filters.before) params.set("before", filters.before);
  if (filters.since) params.set("since", filters.since);
  params.set("limit", String(filters.limit ?? 50));
  const url = scopedUrl(`${BASE}/entries`, scope);
  return call(`${url}${url.includes("?") ? "&" : "?"}${params.toString()}`);
}

/** Open an entry with its content; a reviewer's or an admin's read is recorded (an admin without a case gives a reason). */
export function openActionEntry(scope: Scope, entryId: string, reason?: string): Promise<ActionEntryDetail> {
  return call(scopedUrl(`${BASE}/entries/${encodeURIComponent(entryId)}/open`, organizationScope(scope)), "POST", {
    reason: reason || null,
  });
}
