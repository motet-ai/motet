/**
 * Motet - Ops Dashboard - Schedules API
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-22
 *
 * Description:
 *     The schedules list (GET /api/v1/schedules/) and its query key, shared
 *     by Automations › Schedules and Workflows' "Run by", so both read one
 *     cached list: the schedules and ``principals``, the names of the people
 *     they run as. A failed read raises the API's error.
 *
 * Usage:
 *     const list = useQuery({ queryKey: schedulesKey(scope), queryFn: () => fetchSchedules(scope) });
 *     list.data?.schedules; list.data?.principals;
 */
import { getAuthHeaders, readHttpError } from "./http";
import { scopedUrl } from "./scope";
import type { PrincipalLabels } from "./principals";
import type { Scope } from "../hooks/useScope";

export function schedulesKey(scope: Scope): unknown[] {
  return ["schedules", scope.tenantId, scope.projectId];
}

export interface ScheduleList<T> {
  schedules: T[];
  /** Names of the people the schedules run as, by principal id. */
  principals: PrincipalLabels;
}

export async function fetchSchedules<T = Record<string, unknown>>(scope: Scope): Promise<ScheduleList<T>> {
  const response = await fetch(scopedUrl("/api/v1/schedules/", scope), { headers: getAuthHeaders() });
  if (!response.ok) throw await readHttpError(response);
  const data = await response.json();
  return { schedules: data.schedules ?? [], principals: data.principals ?? {} };
}
