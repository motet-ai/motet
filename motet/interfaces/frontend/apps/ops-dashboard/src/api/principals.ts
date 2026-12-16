/**
 * Motet - Ops Dashboard - Principal names
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-08
 *
 * Description:
 *     The audit and cost APIs name people by principal id and return a
 *     ``principals`` map (id to display name and email) beside their rows.
 *     ``principalText`` picks what to show for an id; ``searchPrincipals``
 *     finds people by name, email or id for the Audit filter
 *     (GET /api/v1/audit/principals).
 *
 * Notes:
 *     An id the directory does not know shows as a shortened id; the full
 *     id is always in the tooltip (``PrincipalName``).
 */
import { getAuthHeaders, readHttpError } from "./http";
import { scopedUrl } from "./scope";
import type { Scope } from "../hooks/useScope";

export interface PrincipalLabel {
  principal_id: string;
  display_name?: string | null;
  email?: string | null;
  last_seen_at?: string | null;
}

export type PrincipalLabels = Record<string, PrincipalLabel>;

/** What to show for a principal id: its name, else its email, else the id shortened. */
export function principalText(id: string, labels?: PrincipalLabels | null): string {
  const label = labels?.[id];
  if (label?.display_name) return label.display_name;
  if (label?.email) return label.email;
  return id.length > 13 ? `${id.slice(0, 8)}…` : id;
}

/** "Name <email>" for a picker option; the id when the directory knows neither. */
export function principalOptionLabel(label: PrincipalLabel): string {
  if (label.display_name && label.email) return `${label.display_name} <${label.email}>`;
  return label.display_name || label.email || label.principal_id;
}

interface PrincipalList {
  principals: PrincipalLabel[];
  count: number;
}

export async function searchPrincipals(scope: Scope, query: string): Promise<PrincipalLabel[]> {
  const response = await fetch(scopedUrl("/api/v1/audit/principals", scope, { q: query, limit: 20 }), {
    headers: getAuthHeaders(),
  });
  if (!response.ok) throw await readHttpError(response);
  const body = (await response.json()) as PrincipalList;
  return body.principals;
}
