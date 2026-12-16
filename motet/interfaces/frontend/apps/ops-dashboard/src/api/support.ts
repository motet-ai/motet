/**
 * Motet - Ops Dashboard - Support requests API
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-25
 *
 * Description:
 *     Calls for the organization's support requests (``/api/v1/support``,
 *     its own tenant admins only): the queue, open one (the first admin to
 *     open a request picks it up and only they read it; each read is
 *     recorded) and close one. A shared file opens through
 *     ``openPersonFile`` (``../api/peopleFiles``) with no reason: the share
 *     covers it. A refusal (403 not one of the organization's admins, 409
 *     another admin holds it or it ended) is raised as an ``HttpError``
 *     carrying the API's message.
 *
 *     The shapes and the pure rules are in ``supportRules.ts``,
 *     re-exported here.
 *
 * Usage:
 *     const { requests, principals } = await fetchSupportRequests();
 *     const detail = await openSupportRequest(requestId);
 *
 * Notes:
 *     - No organization is sent: the API answers for the caller's own.
 */
import { getAuthHeaders, readHttpError } from "./http";
import type { SupportRequest, SupportRequestDetail, SupportRequestList } from "./supportRules";

export * from "./supportRules";

const BASE = "/api/v1/support/requests";

async function call<T>(url: string, method = "GET"): Promise<T> {
  const response = await fetch(url, { method, headers: getAuthHeaders() });
  if (!response.ok) throw await readHttpError(response);
  return response.json() as Promise<T>;
}

/** The organization's open requests, then those ended in the last 30 days. */
export function fetchSupportRequests(): Promise<SupportRequestList> {
  return call(BASE);
}

/** Open a request: picks it up when nobody holds it; the shared turns and files. */
export function openSupportRequest(requestId: string): Promise<SupportRequestDetail> {
  return call(`${BASE}/${encodeURIComponent(requestId)}`);
}

/** Close a request now; any of the organization's admins may. */
export function closeSupportRequest(requestId: string): Promise<SupportRequest> {
  return call(`${BASE}/${encodeURIComponent(requestId)}/close`, "POST");
}
