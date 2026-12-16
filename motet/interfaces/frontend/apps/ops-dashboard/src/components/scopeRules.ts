/**
 * Motet - Ops Dashboard - Organization / Project Scope Rules
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-08
 *
 * Description:
 *     Pure rules behind Manage's header and Organization settings, kept
 *     apart from React so they are unit-tested:
 *
 *     - ``manageRole``: what the signed-in principal gets in Manage
 *       (``platform``: every organization; ``tenant``: its own
 *       organization; ``none``: the not-an-administrator page).
 *     - ``showsProjectPicker``: a platform admin always has the project
 *       selector; a tenant admin only when the organization has more than
 *       one active project.
 *     - ``viewingLabel``: the platform admin's "Viewing:" chip text.
 *     - ``projectIdFromName``: the id suggested for a new project.
 *     - ``withProject``: an organization with a project the API just
 *       returned put in its list (Organization settings shows a created or
 *       changed project at once, before the re-fetch lands).
 *     - ``scopeFromUrl`` / ``withScopeParams``: the shell holds the
 *       organization and project once. A location that names them (a link,
 *       the selectors) sets them; one that names neither (a menu click, a
 *       link from a page that did not carry them) keeps what the shell holds,
 *       and the URL is given it back.
 *
 * Dependencies:
 *     - ../api/tenants: catalog types (type-only)
 *     - @motet/ui-common: Authority (type-only)
 *
 * Usage:
 *     const role = manageRole(authority);
 *     if (showsProjectPicker(role, activeProjects(tenant))) { ... }
 *
 * Notes:
 *     - The server decides what each role may do; these rules only shape
 *       what Manage shows.
 *     - Project ids follow the catalog's slug rule
 *       (``^[a-z0-9][a-z0-9_-]{0,62}$``).
 */
import { readTabOrganization } from "@motet/ui-common/hooks/tabOrganization";
import type { Authority } from "@motet/ui-common";
import type { ProjectInfo, TenantInfo } from "../api/tenants";
import type { Scope } from "../hooks/useScope";

export type ManageRole = "platform" | "tenant" | "none";

export function manageRole(authority: Pick<Authority, "platformAdmin" | "tenantAdmin">): ManageRole {
  if (authority.platformAdmin) return "platform";
  if (authority.tenantAdmin) return "tenant";
  return "none";
}

/** Active projects of one organization, in catalog order. */
export function activeProjects(tenant: TenantInfo | undefined): ProjectInfo[] {
  if (!tenant) return [];
  return (tenant.projects ?? [])
    .filter((p) => p.status !== "disabled")
    .map((p) => ({ ...p, tenant_id: p.tenant_id || tenant.id }));
}

export function showsProjectPicker(role: ManageRole, projects: ProjectInfo[]): boolean {
  if (role === "platform") return true;
  if (role === "tenant") return projects.length > 1;
  return false;
}

/** "Acme" alone when the name is the id, else "Acme Corp (acme)". */
export function organizationOptionLabel(tenant: Pick<TenantInfo, "id" | "name">): string {
  const name = (tenant.name || "").trim();
  if (!name || name === tenant.id) return tenant.id;
  return `${name} (${tenant.id})`;
}

/** The platform admin's "Viewing:" text: the organization (and project) the pages act on. */
export function viewingLabel(
  scope: { tenantId: string | null; projectId: string | null },
  tenants: TenantInfo[],
): string {
  if (!scope.tenantId) return "All organizations";
  const tenant = tenants.find((t) => t.id === scope.tenantId);
  const organization = (tenant?.name || "").trim() || scope.tenantId;
  if (!scope.projectId) return organization;
  const project = tenant?.projects?.find((p) => p.id === scope.projectId);
  return `${organization} / ${(project?.name || "").trim() || scope.projectId}`;
}

/** A catalog slug from a display name: "Research US" → "research-us"; "" when nothing usable is left. */
export function projectIdFromName(name: string): string {
  return (name || "")
    .toLowerCase()
    .normalize("NFKD")
    .replace(/[̀-ͯ]/g, "")
    .replace(/[^a-z0-9_-]+/g, "-")
    .replace(/-{2,}/g, "-")
    .replace(/^[-_]+/, "")
    .slice(0, 63)
    .replace(/[-_]+$/, "");
}

export const PROJECT_ID_PATTERN = /^[a-z0-9][a-z0-9_-]{0,62}$/;

/** ``organization`` with ``project`` in its list (replacing the row with its id), ordered by id as the API lists them. */
export function withProject(organization: TenantInfo | undefined, project: ProjectInfo): TenantInfo | undefined {
  if (!organization) return organization;
  const others = (organization.projects ?? []).filter((existing) => existing.id !== project.id);
  const projects = [...others, project].sort((a, b) => (a.id < b.id ? -1 : a.id > b.id ? 1 : 0));
  return { ...organization, projects };
}

/**
 * The scope a location names (``tenant`` / ``project`` in its query), or null when it names neither.
 * A location that names a project and no organization means ``home``, the organization in the address's path.
 */
export function scopeFromUrl(search: string | URLSearchParams, home: string = readTabOrganization()): Scope | null {
  const params = typeof search === "string" ? new URLSearchParams(search) : search;
  const tenantId = params.get("tenant");
  const projectId = params.get("project");
  if (tenantId === null && projectId === null) return null;
  return { tenantId: tenantId || home || null, projectId: projectId || null };
}

/**
 * ``search`` with ``scope`` in ``tenant`` / ``project`` (other parameters kept), as a query string without "?".
 * ``tenant`` is left out when it is ``home``, the organization the address's path already names.
 */
export function withScopeParams(
  search: string | URLSearchParams,
  scope: Scope,
  home: string = readTabOrganization(),
): string {
  const params = new URLSearchParams(search);
  params.delete("tenant");
  params.delete("project");
  if (scope.tenantId && scope.tenantId !== home) params.set("tenant", scope.tenantId);
  if (scope.projectId) params.set("project", scope.projectId);
  return params.toString();
}
