/**
 * Motet - Ops Dashboard - Cost API
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-09
 *
 * Description:
 *     The shapes of the /api/v1/cost reads and the calls Cost's tabs make:
 *     Spend (summary, usage, by person), Compute time (usage, seats),
 *     Model calls (events) and Budgets (usage). Every read names one scope
 *     (an organization, or ``ALL_TENANTS`` for the catalog's sum, which the
 *     API narrows to the caller's own organization when they lack global
 *     scope). ``costKeys`` are the query keys the tabs share, so a tab
 *     opened after another reads the cached answer.
 *
 * Usage:
 *     useQuery({ queryKey: costKeys.usage(tenantId), queryFn: () => fetchUsageSummary(tenantId) });
 *
 * Notes:
 *     - A failed read raises the API's error; the page says what could
 *       not be loaded and never shows an empty result as $0.
 */
import { getAuthHeaders, readHttpError } from "./http";
import type { PrincipalLabels } from "./principals";
import { ALL_TENANTS } from "./tenants";
import type { Scope } from "../hooks/useScope";

export interface DailyCostSummary {
  tenant_id: string;
  date: string;
  total_cost_usd: number;
  model_costs_usd: number;
  total_requests: number;
  total_prompt_tokens: number;
  total_output_tokens: number;
  total_cache_read_tokens: number;
  total_cache_creation_tokens?: number;
  total_reasoning_tokens: number;
  cache_savings_usd: number;
  aggregated_tenant_ids?: string[] | null;
}

export interface SeatTotals {
  seat_hours?: number;
  seat_gib_hours?: number;
  seat_wakes?: number;
  seat_cold_wakes?: number;
  /** Parked workspaces' held storage, in GiB-days. */
  workspace_gib_days?: number;
}

export interface KeySourceTotals {
  cost_tenant_usd?: number;
  cost_platform_usd?: number;
  cost_principal_usd?: number;
  requests_tenant?: number;
  requests_platform?: number;
  requests_principal?: number;
  billed_usd?: number;
  unpriced_requests?: number;
}

export interface UsageSummary {
  tenant_id: string;
  date: string;
  daily: SeatTotals & KeySourceTotals & {
    cost_usd?: number;
    requests?: number;
    prompt_tokens?: number;
    output_tokens?: number;
  };
  monthly: SeatTotals & KeySourceTotals & {
    cost_usd?: number;
    requests?: number;
  };
  limits: {
    daily_limit_usd?: number;
    monthly_limit_usd?: number;
    alert_threshold_pct?: number;
  };
  budget_status: string;
  aggregated_tenant_ids?: string[] | null;
}

export interface CostEvent {
  event_id: string;
  timestamp: string;
  provider: string;
  model: string;
  cost_usd: number | null;
  key_source?: string;
  billed_usd?: number | null;
  cache_savings_usd?: number | null;
  prompt_tokens: number;
  output_tokens: number;
  reasoning_tokens?: number;
  cache_read_tokens: number;
  cache_creation_tokens?: number;
  tenant_id?: string;
  task_id?: string;
  command_id?: string;
  conversation_id?: string;
  principal_id?: string;
}

export interface CostByPrincipalSummary {
  tenant_id: string;
  date: string;
  by_principal: Record<string, number>;
  principals?: PrincipalLabels;
}

export interface CostEventsResponse {
  events: CostEvent[];
  count: number;
  has_more: boolean;
  principals?: PrincipalLabels;
}

export interface SeatUsageDay extends SeatTotals {
  date: string;
  tenant_id: string;
  role: string;
}

/** What one organization's parked workspaces held on one UTC day. */
export interface WorkspaceStorageDay {
  date: string;
  tenant_id: string;
  gib_days: number;
}

/** One package's seat time over the window and what its runs used. */
export interface SeatUsagePackage {
  tenant_id: string;
  role: string;
  package: string;
  size_class: string;
  seat_hours: number;
  seat_gib_hours: number;
  runs: number;
  measured_runs: number;
  peak_mib: number | null;
  oom_kills: number;
  /** The peak against what the seat's code may use, in percent. */
  peak_percent: number | null;
  /** When its seats need a larger class. */
  suggestion: { reason: "out_of_memory" | "near_limit"; raise_to: string; percent: number | null; oom_kills: number } | null;
}

export interface SeatUsageResponse {
  tenant_id: string;
  start: string;
  days: number;
  rows: SeatUsageDay[];
  storage: WorkspaceStorageDay[];
  packages?: SeatUsagePackage[];
  totals: SeatTotals;
  aggregated_tenant_ids?: string[] | null;
}

/** The scope a Cost tab reads: the header's organization, else every organization the caller may see. */
export function costScope(scope: Scope): string {
  return scope.tenantId || ALL_TENANTS;
}

/** GET a cost endpoint for one scope; throws an HttpError the page shows, never a silent empty result. */
async function getCost<T>(path: string, tenantId: string, extra: Record<string, string | number> = {}): Promise<T> {
  const params = new URLSearchParams({ tenant_id: tenantId });
  for (const [key, value] of Object.entries(extra)) params.set(key, String(value));
  const response = await fetch(`/api/v1/cost/${path}?${params.toString()}`, { headers: getAuthHeaders() });
  if (!response.ok) throw await readHttpError(response);
  return (await response.json()) as T;
}

export const fetchCostSummary = (tenantId: string) => getCost<DailyCostSummary>("summary", tenantId);
export const fetchUsageSummary = (tenantId: string) => getCost<UsageSummary>("usage", tenantId);
export const fetchCostEvents = (tenantId: string, count: number) => getCost<CostEventsResponse>("events", tenantId, { count });
export const fetchCostByPrincipal = (tenantId: string) => getCost<CostByPrincipalSummary>("summary/by_principal", tenantId);
export const fetchSeatUsage = (tenantId: string, days: number) => getCost<SeatUsageResponse>("seats", tenantId, { days });

/** The query keys Cost's tabs share; each is also the prefix a records change invalidates. */
export const costKeys = {
  summary: (tenantId: string) => ["cost-summary", tenantId] as const,
  usage: (tenantId: string) => ["cost-usage", tenantId] as const,
  events: (tenantId: string) => ["cost-events", tenantId] as const,
  byPrincipal: (tenantId: string) => ["cost-by-principal", tenantId] as const,
  seats: (tenantId: string, days: number) => ["cost-seats", tenantId, days] as const,
};
