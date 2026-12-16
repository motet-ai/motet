/**
 * Motet - Ops Dashboard - Manage-app scope query helper
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-27
 *
 * Description:
 *     Shared tenant/project query-string helpers for manage-app fetches.
 *     Null scope fields mean "All organizations" / "All projects" and are omitted.
 *     ``scopedPath`` builds an in-app link that keeps the page's scope
 *     (``tenant`` / ``project`` in the URL), so the header selectors do not
 *     drop to "All organizations" on the page it opens.
 */
import type { Scope } from "../hooks/useScope";
import { withScopeParams } from "../components/scopeRules";

/** The scope's organization only: for organization-wide reads the project filter does not apply to. */
export function organizationScope(scope: Scope): Scope {
  return { tenantId: scope.tenantId, projectId: null };
}

export function applyScopeParams(params: URLSearchParams, scope: Scope): void {
  if (scope.tenantId) params.set("tenant_id", scope.tenantId);
  if (scope.projectId) params.set("project_id", scope.projectId);
}

export function scopedUrl(
  path: string,
  scope: Scope,
  extra?: Record<string, string | number | boolean | null | undefined>,
): string {
  const params = new URLSearchParams();
  applyScopeParams(params, scope);
  if (extra) {
    for (const [key, value] of Object.entries(extra)) {
      if (value === undefined || value === null || value === "") {
        continue;
      }
      params.set(key, String(value));
    }
  }
  const qs = params.toString();
  if (!qs) {
    return path;
  }
  return path.includes("?") ? `${path}&${qs}` : `${path}?${qs}`;
}

/** An in-app path with ``params`` and the current scope (``tenant``, ``project``) in its query string. */
export function scopedPath(path: string, scope: Scope, params: Record<string, string | null | undefined> = {}): string {
  const query = new URLSearchParams(withScopeParams("", scope));
  for (const [key, value] of Object.entries(params)) {
    if (value) query.set(key, value);
  }
  const qs = query.toString();
  return qs ? `${path}?${qs}` : path;
}
