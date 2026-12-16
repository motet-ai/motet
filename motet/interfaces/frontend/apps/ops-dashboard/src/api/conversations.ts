/**
 * Motet - Ops Dashboard - People's conversations API
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-24
 *
 * Description:
 *     Calls for Manage › Conversations, an admin's view of the
 *     conversations in a project (the Manage scope's organization and
 *     project, the caller's own project under "All projects"):
 *
 *     - ``fetchPeopleConversations``: every conversation with its owner,
 *       agent, start and last activity, never its title (GET
 *       /api/v1/conversations/people); per-person totals under the
 *       organization's ``off`` setting. Filter by owner.
 *     - ``adminOpenConversation`` / ``adminExportConversation``: one
 *       conversation's title and transcript, read only, inside an open
 *       case of the caller's that covers the owner or with a reason; the
 *       API writes the access row first.
 *     - ``adminDeleteConversation``: delete one under the same rule.
 *
 *     A refusal is an ``HttpError`` carrying the API's ``code``
 *     (``reason_needed`` or ``admin_access_off``, 403); 404 when the
 *     conversation is not in the project; 503 when the Audit row cannot be
 *     written and nothing was read.
 *
 *     Shapes and pure helpers are in ``conversationRules.ts`` and
 *     re-exported.
 *
 * Usage:
 *     const listing = await fetchPeopleConversations(scope, { ownerId });
 *     const opened = await adminOpenConversation(scope, id, accessBody(need, reason));
 *
 * Notes:
 *     - The transcript is never cached: callers keep it in component state.
 */
import { getAuthHeaders, readHttpError } from "./http";
import { scopedUrl } from "./scope";
import type { Scope } from "../hooks/useScope";
import type { AdminConversationResponse, PeopleConversationsResponse } from "./conversationRules";

export * from "./conversationRules";

const BASE = "/api/v1/conversations";

async function call<T>(url: string, method = "GET", body?: unknown): Promise<T> {
  const response = await fetch(url, {
    method,
    headers: body === undefined ? getAuthHeaders() : { ...getAuthHeaders(), "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (!response.ok) throw await readHttpError(response);
  return response.json() as Promise<T>;
}

export function fetchPeopleConversations(scope: Scope, filters: { ownerId?: string | null } = {}): Promise<PeopleConversationsResponse> {
  return call(scopedUrl(`${BASE}/people`, scope, { owner_id: filters.ownerId }));
}

function adminUrl(scope: Scope, conversationId: string, action: string): string {
  return scopedUrl(`${BASE}/${encodeURIComponent(conversationId)}/${action}`, scope);
}

export function adminOpenConversation(scope: Scope, conversationId: string, body: { reason?: string }): Promise<AdminConversationResponse> {
  return call(adminUrl(scope, conversationId, "admin-open"), "POST", body);
}

export function adminExportConversation(scope: Scope, conversationId: string, body: { reason?: string }): Promise<AdminConversationResponse> {
  return call(adminUrl(scope, conversationId, "admin-export"), "POST", body);
}

export function adminDeleteConversation(scope: Scope, conversationId: string, body: { reason?: string }): Promise<unknown> {
  return call(adminUrl(scope, conversationId, "admin-delete"), "POST", body);
}
