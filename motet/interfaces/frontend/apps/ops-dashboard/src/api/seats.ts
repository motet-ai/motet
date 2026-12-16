/**
 * Motet - Ops Dashboard - Seat hosts and snapshots API
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-23
 *
 * Description:
 *     The query options for GET /api/v1/seats/hosts and
 *     /api/v1/seats/snapshots/summary (platform admins), and an
 *     organization's seat budget (``seatBudgetQuery``) and its own limit on
 *     it (``setSeatBudgetLimit``). One cache key each,
 *     so Seats' host banner and the Hosts tab read the same answer. The
 *     shapes and rules are in ``seatRules.ts``. An organization's
 *     workspaces kept running (``keptRunningQuery``) and an admin's Stop
 *     (``stopKeptRunning``); their wording is in ``keptRunningRules.ts``.
 *
 * Usage:
 *     const hosts = useQuery(hostsQuery(15_000));
 *     const kept = useQuery(keptRunningQuery("acme"));
 */
import { getAuthHeaders, getJson, readHttpError } from "./http";
import type { KeptRunning } from "./keptRunningRules";
import type { PrincipalLabels } from "./principals";
import type { SeatBudget } from "./seatBudget";
import type { HostRow, SnapshotSummary } from "./seatRules";

/** The seat hosts, polled every ``every`` ms (false: not polled). */
export function hostsQuery(every: number | false) {
  return {
    queryKey: ["seat-hosts"],
    queryFn: () => getJson<{ hosts: HostRow[] }>("/api/v1/seats/hosts"),
    refetchInterval: every,
  };
}

/** The snapshot inventory, polled every ``every`` ms (false: not polled). */
export function snapshotsQuery(every: number | false) {
  return {
    queryKey: ["seat-snapshots-summary"],
    queryFn: () => getJson<SnapshotSummary>("/api/v1/seats/snapshots/summary"),
    refetchInterval: every,
  };
}

/** An organization's seat budget (GET /api/v1/tenants/{id}/seats/budget), polled every ``every`` ms (false: not polled). */
export function seatBudgetQuery(tenantId: string, every: number | false = 10_000) {
  return {
    queryKey: ["seat-budget", tenantId],
    queryFn: () => getJson<SeatBudget>(`/api/v1/tenants/${encodeURIComponent(tenantId)}/seats/budget`),
    refetchInterval: every,
  };
}

/** An organization's workspaces kept running (GET /api/v1/workspaces/keep-awake), polled every ``every`` ms. */
export function keptRunningQuery(tenantId: string, every: number | false = 15_000) {
  return {
    queryKey: ["kept-running", tenantId],
    queryFn: () => getJson<{ tenant_id: string; kept: KeptRunning[]; principals?: PrincipalLabels }>(
      `/api/v1/workspaces/keep-awake?tenant_id=${encodeURIComponent(tenantId)}`),
    refetchInterval: every,
  };
}

/** DELETE /api/v1/workspaces/keep-awake/{seat_id}: an admin stops keeping one running; a refusal is raised. */
export async function stopKeptRunning(tenantId: string, seatId: string): Promise<void> {
  const response = await fetch(
    `/api/v1/workspaces/keep-awake/${encodeURIComponent(seatId)}?tenant_id=${encodeURIComponent(tenantId)}`,
    { method: "DELETE", headers: getAuthHeaders() },
  );
  if (!response.ok) throw await readHttpError(response);
}

/** PUT /api/v1/tenants/{id}/seat-budget: the organization's own limit in GiB (0 for its plan); a refusal is raised. */
export async function setSeatBudgetLimit(tenantId: string, limitGib: number): Promise<void> {
  const response = await fetch(`/api/v1/tenants/${encodeURIComponent(tenantId)}/seat-budget`, {
    method: "PUT",
    headers: { ...getAuthHeaders(), "Content-Type": "application/json" },
    body: JSON.stringify({ limit_gib: limitGib }),
  });
  if (!response.ok) throw await readHttpError(response);
}
