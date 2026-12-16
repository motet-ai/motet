/**
 * Motet - Ops Dashboard - Surfaces Catalog API client
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Description:
 *     Fetch helpers for an organization's surface catalog (/api/v1/surfaces)
 *     and its agents' surface allow-list overrides. Every call names the
 *     selected organization (``tenant_id``); with none, the API answers for
 *     the caller's own.
 *
 * Last Modified: 2026-10-27
 */
import { getAuthHeaders } from "./http";
import { organizationScope, scopedUrl } from "./scope";
import type { Scope } from "../hooks/useScope";

export const SURFACES_CATALOG_QUERY_KEY = ["surfaces"] as const;

/** The query key for one organization's catalog (invalidate SURFACES_CATALOG_QUERY_KEY for all). */
export function surfacesQueryKey(scope: Scope) {
  return [...SURFACES_CATALOG_QUERY_KEY, scope.tenantId] as const;
}

/** The organization's URL: surfaces are an organization's, so the project filter is left out. */
function tenantUrl(path: string, scope: Scope): string {
  return scopedUrl(path, organizationScope(scope));
}

export interface SurfaceInfo {
  id: string;
  display_name: string;
  description?: string | null;
  builtin: boolean;
  /** builtin, tenant (the organization's admin made it) or bundle:<id> */
  source: string;
  /** The bundle that declares it; it follows that bundle's install */
  bundle_id?: string | null;
  created_at: string;
  updated_at: string;
  created_by?: string | null;
}

export interface SurfacesListResponse {
  surfaces: SurfaceInfo[];
  total: number;
  tenant_id: string;
  can_manage: boolean;
}

async function parseError(response: Response): Promise<string> {
  try {
    const body = await response.json();
    if (typeof body?.detail === "string") return body.detail;
    return JSON.stringify(body?.detail ?? body);
  } catch {
    return `${response.status} ${response.statusText}`;
  }
}

export async function fetchSurfaces(scope: Scope): Promise<SurfacesListResponse> {
  const response = await fetch(tenantUrl("/api/v1/surfaces", scope), { headers: getAuthHeaders() });
  if (!response.ok) throw new Error(await parseError(response));
  const data = await response.json();
  return {
    surfaces: Array.isArray(data?.surfaces) ? data.surfaces : [],
    total: Number(data?.total ?? 0),
    tenant_id: String(data?.tenant_id ?? ""),
    can_manage: Boolean(data?.can_manage),
  };
}

export async function createSurface(
  scope: Scope,
  input: { id: string; display_name?: string; description?: string },
): Promise<SurfaceInfo> {
  const response = await fetch(tenantUrl("/api/v1/surfaces", scope), {
    method: "POST",
    headers: { ...getAuthHeaders(), "Content-Type": "application/json" },
    body: JSON.stringify(input),
  });
  if (!response.ok) throw new Error(await parseError(response));
  return response.json();
}

export async function updateSurface(
  scope: Scope,
  surfaceId: string,
  input: { display_name?: string; description?: string },
): Promise<SurfaceInfo> {
  const response = await fetch(tenantUrl(`/api/v1/surfaces/${encodeURIComponent(surfaceId)}`, scope), {
    method: "PATCH",
    headers: { ...getAuthHeaders(), "Content-Type": "application/json" },
    body: JSON.stringify(input),
  });
  if (!response.ok) throw new Error(await parseError(response));
  return response.json();
}

export async function deleteSurface(scope: Scope, surfaceId: string): Promise<void> {
  const response = await fetch(tenantUrl(`/api/v1/surfaces/${encodeURIComponent(surfaceId)}`, scope), {
    method: "DELETE",
    headers: getAuthHeaders(),
  });
  if (!response.ok) throw new Error(await parseError(response));
}

export async function putAgentSurfaces(
  scope: Scope,
  qualifiedId: string,
  body: { allowed_surface_ids?: string[] | null; clear?: boolean },
): Promise<{ qualified_id: string; allowed_surface_ids: string[] | null }> {
  const response = await fetch(
    tenantUrl(`/api/v1/agents/${encodeURIComponent(qualifiedId)}/surfaces`, scope),
    {
      method: "PUT",
      headers: { ...getAuthHeaders(), "Content-Type": "application/json" },
      body: JSON.stringify(body),
    },
  );
  if (!response.ok) throw new Error(await parseError(response));
  return response.json();
}
