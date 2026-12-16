/**
 * Motet - Ops Dashboard - People's files API
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-24
 *
 * Description:
 *     Calls for Manage › Artifacts, an admin's view of the uploads in a
 *     project:
 *
 *     - ``fetchPeopleFiles``: every upload in the Manage scope's project
 *       with name, owner, kind, size, date and shared state, searchable by
 *       name and filterable by owner; per-person totals only when the
 *       organization's admin data access is off.
 *     - ``openPersonFile``: open one through the access check (the
 *       caller's own, a file shared with the project, or another person's
 *       inside a case that covers them or with a reason); the API writes the
 *       access row first and returns the metadata and a short-lived content
 *       link.
 *     - ``adminDeleteFile``: delete one under the same rule.
 *     - ``stopSharingFile``: take a file out of the project.
 *     - ``uploadProjectFile``: upload a file as the caller's own and share
 *       it with the caller's project.
 *     - ``fetchIndexingStatus`` / ``reindexFile``: the derived-text chunk
 *       index of each file, for platform admins.
 *
 *     Failures are ``HttpError`` with the API's message and code (403
 *     ``reason_needed``: a case or a reason is needed; 403
 *     ``admin_access_off``: the setting is off; 503 when the Audit row
 *     cannot be written and nothing happened).
 *
 *     Shapes and pure helpers are in ``peopleFileRules.ts`` and re-exported.
 *
 * Usage:
 *     const listing = await fetchPeopleFiles(scope, { q: "contract" });
 *     const opened = await openPersonFile(scope, id, { reason: "HR ticket 88" });
 *
 * Notes:
 *     - Sharing, upload, indexing status and reindex take the
 *       organization and project override only from a platform admin; a
 *       tenant admin's call acts in its own project (``platformScope``).
 */
import { getAuthHeaders, readHttpError } from "./http";
import { scopedUrl } from "./scope";
import type { Scope } from "../hooks/useScope";
import type { FileOpenResponse, PeopleFileSource, PeopleFilesResponse } from "./peopleFileRules";

export * from "./peopleFileRules";

const BASE = "/api/v1/artifacts";
const NO_SCOPE: Scope = { tenantId: null, projectId: null };

async function call<T>(url: string, method = "GET", body?: unknown): Promise<T> {
  const response = await fetch(url, {
    method,
    headers: body === undefined ? getAuthHeaders() : { ...getAuthHeaders(), "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (!response.ok) throw await readHttpError(response);
  return response.json() as Promise<T>;
}

/** The scope a call that takes only a platform admin's override should send. */
export function platformScope(scope: Scope, platformAdmin: boolean): Scope {
  return platformAdmin ? scope : NO_SCOPE;
}

export function fetchPeopleFiles(
  scope: Scope,
  filters: { q?: string; ownerId?: string | null; source?: PeopleFileSource | null } = {},
): Promise<PeopleFilesResponse> {
  return call(scopedUrl(`${BASE}/people-files`, scope, {
    q: filters.q?.trim() || undefined, owner_id: filters.ownerId, source: filters.source,
  }));
}

export function openPersonFile(scope: Scope, artifactId: string, body: { reason?: string }): Promise<FileOpenResponse> {
  return call(scopedUrl(`${BASE}/${encodeURIComponent(artifactId)}/open`, scope), "POST", body);
}

export function adminDeleteFile(scope: Scope, artifactId: string, body: { reason?: string }): Promise<unknown> {
  return call(scopedUrl(`${BASE}/${encodeURIComponent(artifactId)}/admin-delete`, scope), "POST", body);
}

export function stopSharingFile(scope: Scope, artifactId: string): Promise<unknown> {
  return call(scopedUrl(`${BASE}/${encodeURIComponent(artifactId)}/share`, scope), "POST", { shared: false });
}

/** Upload ``file`` as the caller's own and share it with the caller's project; the new artifact id. */
export async function uploadProjectFile(file: File): Promise<string> {
  const form = new FormData();
  form.append("file", file);
  const response = await fetch(`${BASE}?kind=user_upload`, { method: "POST", headers: getAuthHeaders(), body: form });
  if (!response.ok) throw await readHttpError(response);
  const created = (await response.json()) as { artifact_id: string };
  await call(`${BASE}/${encodeURIComponent(created.artifact_id)}/share`, "POST", { shared: true });
  return created.artifact_id;
}

export interface IndexingStatus {
  artifact_id: string;
  artifact_rag_globally_enabled: boolean;
  index_role: string;
  indexing_enabled: boolean;
  chunks_indexed: number;
  summary: string;
  detail?: string;
}

const INDEXING_STATUS_MAX_IDS = 80;

/** Each file's derived-text chunk index (platform admins: the scope override). */
export async function fetchIndexingStatus(scope: Scope, artifactIds: string[]): Promise<Map<string, IndexingStatus>> {
  const byId = new Map<string, IndexingStatus>();
  for (let i = 0; i < artifactIds.length; i += INDEXING_STATUS_MAX_IDS) {
    const params = new URLSearchParams();
    if (scope.tenantId) params.set("tenant_id", scope.tenantId);
    if (scope.projectId) params.set("project_id", scope.projectId);
    for (const id of artifactIds.slice(i, i + INDEXING_STATUS_MAX_IDS)) params.append("artifact_id", id);
    const body = await call<{ items: IndexingStatus[] }>(`${BASE}/indexing-status?${params}`);
    for (const item of body.items || []) byId.set(item.artifact_id, item);
  }
  return byId;
}

/** Why a file cannot be reindexed now, or null. */
export function reindexSkipReason(status?: IndexingStatus): string | null {
  if (!status) return null;
  if (!status.indexing_enabled) return "indexing disabled";
  if (status.summary === "awaiting_derivation") return "awaiting derived text";
  if (status.summary === "index_unavailable") return "index unavailable";
  if (status.summary === "unsupported_kind") return "unsupported kind";
  if (status.summary === "missing_source_link") return "missing source link";
  return null;
}

export function reindexFile(scope: Scope, artifactId: string): Promise<{ status: string }> {
  return call(scopedUrl(`${BASE}/${encodeURIComponent(artifactId)}/reindex`, scope), "POST");
}
