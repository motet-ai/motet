/**
 * Motet - Ops Dashboard - Organization / Project Catalog API Client
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Description:
 *     Fetch helpers for /api/v1/tenants (the organization and project
 *     catalog) used by ScopeSelector, OrganizationsPage and
 *     OrganizationSettingsPage. The API's word is "tenant"; the UI says
 *     "organization". ``setAdminDataAccess`` changes whether the
 *     organization's admins may read members' private data (with a reason,
 *     recorded in Audit first). ``fetchTenantPlans`` lists every
 *     organization's plan; ``fetchTenantPlan`` / ``changeTenantPlan``
 *     read and change an organization's plan (the platform role; rules in
 *     ``planRules.ts``). ``deleteProject`` deletes a disabled project and
 *     purges what it holds, answering what is left when a step failed
 *     (``projectDeleteOutcome`` in words).
 *
 * Last Modified: 2026-11-30
 */
import { getAuthHeaders } from "./http";
import type { PlanChangeRequest, TenantPlan, TenantPlanList } from "./planRules";

/**
 * Sentinel meaning "every tenant the caller may see". Scope state still uses
 * null for that case; this value is only sent to APIs that can aggregate, so
 * they can tell "all tenants" apart from "the caller's own tenant".
 */
export const ALL_TENANTS = "__all__";

export interface ProjectInfo {
  id: string;
  name: string;
  tenant_id: string;
  status?: string;
  description?: string | null;
  created_at?: string;
  updated_at?: string;
  /** Who may share a file with the project: members, admins or off. */
  file_sharing?: "members" | "admins" | "off" | string;
  /** Who may share an authored workflow with the project: members, admins or off. */
  workflow_sharing?: "members" | "admins" | "off" | string;
  /** Whether members may give the agent's own code in a workspace their accounts. Off unless an admin turns it on. */
  agent_accounts?: boolean;
}

export interface TenantInfo {
  id: string;
  name: string;
  status?: string;
  description?: string | null;
  created_at?: string;
  updated_at?: string;
  /** Whether admins read members' private data inside a case or with a reason (with_reason) or not at all (off). */
  admin_data_access?: "with_reason" | "off" | string;
  projects?: ProjectInfo[];
}

export interface TenantListResponse {
  tenants: TenantInfo[];
  is_platform_admin: boolean;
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

export async function fetchTenantCatalog(
  includeProjects = true
): Promise<TenantListResponse> {
  const params = new URLSearchParams();
  if (includeProjects) params.set("include_projects", "true");
  const response = await fetch(`/api/v1/tenants?${params}`, {
    headers: getAuthHeaders(),
  });
  if (!response.ok) {
    throw new Error(await parseError(response));
  }
  return response.json();
}

/** One organization, with its projects when ``includeProjects``. */
export async function fetchTenant(tenantId: string, includeProjects = true): Promise<TenantInfo> {
  const params = new URLSearchParams();
  if (includeProjects) params.set("include_projects", "true");
  const response = await fetch(`/api/v1/tenants/${encodeURIComponent(tenantId)}?${params}`, {
    headers: getAuthHeaders(),
  });
  if (!response.ok) {
    throw new Error(await parseError(response));
  }
  return response.json();
}

export async function ensureTenantDefaults(): Promise<{ created: Record<string, number> }> {
  const response = await fetch("/api/v1/tenants/ensure-defaults", {
    method: "POST",
    headers: getAuthHeaders(),
  });
  if (!response.ok) {
    throw new Error(await parseError(response));
  }
  return response.json();
}

/**
 * What to tell the operator about a new organization's sign-in side, or "" when there is nothing to add: its
 * organization in the identity provider was not created, or its first admin's invitation was not sent.
 */
export function newOrganizationPeopleNote(created: {
  identity_organization?: string | null;
  admin_invitation?: string | null;
}): string {
  const notes: string[] = [];
  const organization = created.identity_organization ?? "";
  if (organization === "not configured") notes.push("its sign-in organization is not set up on this stack");
  else if (organization.startsWith("failed")) notes.push(`its sign-in organization was not created (${organization.slice(8)})`);
  const invitation = created.admin_invitation ?? "";
  if (invitation.startsWith("not sent")) notes.push(`the admin's invitation was not sent (${invitation.slice(10)})`);
  return notes.join("; ");
}

/** The operator's MCP servers a new organization starts with (installed with their first review). */
export const STARTER_SERVERS = [
  { id: "google_workspace", label: "Google Workspace" },
  { id: "playwright", label: "Playwright (a browser)" },
] as const;

export async function createTenant(payload: {
  id: string;
  name?: string;
  description?: string;
  status?: string;
  starter_servers?: string[];
  /** The organization's first admin: invited, and made its admin on accepting. */
  admin_email?: string;
}): Promise<TenantInfo & {
  starter_servers?: Record<string, string> | null;
  identity_organization?: string | null;
  admin_invitation?: string | null;
}> {
  const response = await fetch("/api/v1/tenants", {
    method: "POST",
    headers: { ...getAuthHeaders(), "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!response.ok) {
    throw new Error(await parseError(response));
  }
  return response.json();
}

export async function updateTenant(
  tenantId: string,
  payload: { name?: string; description?: string; status?: string }
): Promise<TenantInfo> {
  const response = await fetch(`/api/v1/tenants/${encodeURIComponent(tenantId)}`, {
    method: "PATCH",
    headers: { ...getAuthHeaders(), "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!response.ok) {
    throw new Error(await parseError(response));
  }
  return response.json();
}

export interface TenantDeleteReport {
  tenant_id: string;
  catalog_rows: Record<string, number>;
  vault_rows: number;
  errors: string[];
  note: string;
}

/** Delete a disabled tenant everywhere (refused with 409 while it is active). */
export async function deleteTenant(tenantId: string): Promise<TenantDeleteReport> {
  const response = await fetch(`/api/v1/tenants/${encodeURIComponent(tenantId)}`, {
    method: "DELETE",
    headers: getAuthHeaders(),
  });
  if (!response.ok) {
    throw new Error(await parseError(response));
  }
  return response.json();
}

export async function createProject(
  tenantId: string,
  payload: { id: string; name?: string; description?: string; status?: string }
): Promise<ProjectInfo> {
  const response = await fetch(
    `/api/v1/tenants/${encodeURIComponent(tenantId)}/projects`,
    {
      method: "POST",
      headers: { ...getAuthHeaders(), "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    }
  );
  if (!response.ok) {
    throw new Error(await parseError(response));
  }
  return response.json();
}

export async function updateProject(
  tenantId: string,
  projectId: string,
  payload: {
    name?: string; description?: string; status?: string; file_sharing?: string; workflow_sharing?: string;
    agent_accounts?: boolean;
  }
): Promise<ProjectInfo> {
  const response = await fetch(
    `/api/v1/tenants/${encodeURIComponent(tenantId)}/projects/${encodeURIComponent(projectId)}`,
    {
      method: "PATCH",
      headers: { ...getAuthHeaders(), "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    }
  );
  if (!response.ok) {
    throw new Error(await parseError(response));
  }
  return response.json();
}

/**
 * Change the organization's admin data access (``with_reason`` or ``off``) with a reason of 5 to 500
 * characters. The API writes the Audit row first; when it cannot, it answers 503 and nothing changes.
 */
export async function setAdminDataAccess(
  tenantId: string,
  adminDataAccess: "with_reason" | "off",
  reason: string,
): Promise<TenantInfo> {
  const response = await fetch(`/api/v1/tenants/${encodeURIComponent(tenantId)}/admin-data-access`, {
    method: "PUT",
    headers: { ...getAuthHeaders(), "Content-Type": "application/json" },
    body: JSON.stringify({ admin_data_access: adminDataAccess, reason: reason.trim() }),
  });
  if (!response.ok) {
    throw new Error(await parseError(response));
  }
  return response.json();
}

export const TENANT_PLANS_QUERY_KEY = ["tenants", "plans"] as const;

/** Every organization's plan that has a compute domain, and each tier's values (the platform role). */
export async function fetchTenantPlans(): Promise<TenantPlanList> {
  const response = await fetch("/api/v1/tenants/plans", { headers: getAuthHeaders() });
  if (!response.ok) {
    throw new Error(await parseError(response));
  }
  return response.json();
}

/** The organization's plan, its tier's values and every tier's (404 when it has no compute domain). */
export async function fetchTenantPlan(tenantId: string): Promise<TenantPlan> {
  const response = await fetch(`/api/v1/tenants/${encodeURIComponent(tenantId)}/plan`, {
    headers: getAuthHeaders(),
  });
  if (!response.ok) {
    throw new Error(await parseError(response));
  }
  return response.json();
}

/** Change only the plan values given (0 or "" for the tier's); nothing else on the compute domain moves. */
export async function changeTenantPlan(tenantId: string, change: PlanChangeRequest): Promise<TenantPlan> {
  const response = await fetch(`/api/v1/tenants/${encodeURIComponent(tenantId)}/plan`, {
    method: "PATCH",
    headers: { ...getAuthHeaders(), "Content-Type": "application/json" },
    body: JSON.stringify(change),
  });
  if (!response.ok) {
    throw new Error(await parseError(response));
  }
  return response.json();
}

/** What a project delete removed; ``deleted`` is false while a step is left (``errors``): delete it again. */
export interface ProjectDeleteReport {
  tenant_id: string;
  project_id: string;
  deleted: boolean;
  errors: string[];
}

/** The project delete's outcome in words: gone, or the steps left and that running it again finishes them. */
export function projectDeleteOutcome(report: ProjectDeleteReport): { ok: boolean; text: string } {
  if (report.deleted) return { ok: true, text: `Project ${report.project_id} and everything it held are deleted` };
  const left = report.errors.length ? `: ${report.errors.join("; ")}` : "";
  return { ok: false, text: `Project ${report.project_id} is not fully deleted yet${left}. Delete it again to finish.` };
}

/** Delete a disabled project and purge what it holds (the organization's admin or the platform). It cannot be undone. */
export async function deleteProject(tenantId: string, projectId: string): Promise<ProjectDeleteReport> {
  const response = await fetch(
    `/api/v1/tenants/${encodeURIComponent(tenantId)}/projects/${encodeURIComponent(projectId)}`,
    {
      method: "DELETE",
      headers: getAuthHeaders(),
    }
  );
  if (!response.ok) {
    throw new Error(await parseError(response));
  }
  return response.json();
}

export const TENANTS_CATALOG_QUERY_KEY = ["tenants", "catalog"] as const;
