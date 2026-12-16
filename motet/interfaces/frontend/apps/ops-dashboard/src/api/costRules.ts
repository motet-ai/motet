/**
 * Motet - Ops Dashboard - Cost rules
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-20
 *
 * Description:
 *     The formats Cost's tabs share: a time in UTC (the days the API
 *     counts and budgets reset on), money and counts that show "—" for a
 *     value the API did not send (unknown, never $0), the sum of the
 *     values it did send, and the organizations of a seat usage window
 *     ranked by the memory their seats held (rankOrganizations).
 *
 * Usage:
 *     formatUtc("2026-10-08T01:43:12Z")   // "Oct 8, 01:43:12 UTC"
 *     money(undefined)                    // "—"
 *     money(0.4213)                       // "$0.42"
 *     rankOrganizations(seats.rows, seats.storage, windowHours(seats.start, seats.days, Date.now()))
 *
 * Notes:
 *     - Run: npx tsx --test src/api/costRules.test.ts
 */
import { formatUsd } from "@motet/client";
import type { SeatUsageDay, WorkspaceStorageDay } from "./cost";

/** A time in UTC, as the page's days are counted: "Oct 8, 01:43:12 UTC" (in the reader's locale unless one is named). */
export function formatUtc(value: string | number | Date, withDate = true, locale?: string): string {
  const text = new Date(value).toLocaleString(locale, {
    timeZone: "UTC",
    ...(withDate ? { month: "short", day: "numeric" } : {}),
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  });
  return `${text} UTC`;
}

/** A spend total (formatUsd: four decimals under a cent, two from a cent up, $0.00 for zero), or "—" when unknown. */
export const money = (value?: number | null) => formatUsd(value) ?? "—";
export const count = (value?: number | null) => (value == null ? "—" : value.toLocaleString());

/** The sum of the values the API sent; undefined when it sent none (unknown, not zero). */
export function sumKnown(...values: (number | undefined)[]): number | undefined {
  const known = values.filter((v): v is number => typeof v === "number");
  return known.length ? known.reduce((a, b) => a + b, 0) : undefined;
}

/** One organization's seat time and kept storage over a window, and its part of the whole. */
export interface OrganizationSeatCost {
  tenant_id: string;
  seat_hours: number;
  seat_gib_hours: number;
  seat_wakes: number;
  seat_cold_wakes: number;
  workspace_gib_days: number;
  /** GiB-hours over the window's hours: the memory its seats held on average. */
  average_gib: number;
  /** Its GiB-hours as a percent of every organization's. */
  share_percent: number;
}

/** The hours of a window of ``days`` UTC days from ``start`` that have passed by ``now`` (its last day is still running). */
export function windowHours(start: string, days: number, now: number): number {
  const elapsed = (now - Date.parse(`${start}T00:00:00Z`)) / 3_600_000;
  return Math.max(0, Math.min(days * 24, elapsed));
}

/** A window's seat usage and kept workspace storage per organization, the one whose seats held the most memory first. */
export function rankOrganizations(
  rows: readonly SeatUsageDay[], storage: readonly WorkspaceStorageDay[], hours: number,
): OrganizationSeatCost[] {
  const byTenant = new Map<string, OrganizationSeatCost>();
  const entry = (tenantId: string): OrganizationSeatCost => {
    let found = byTenant.get(tenantId);
    if (!found) {
      found = { tenant_id: tenantId, seat_hours: 0, seat_gib_hours: 0, seat_wakes: 0, seat_cold_wakes: 0,
                workspace_gib_days: 0, average_gib: 0, share_percent: 0 };
      byTenant.set(tenantId, found);
    }
    return found;
  };
  for (const row of rows) {
    const e = entry(row.tenant_id);
    e.seat_hours += row.seat_hours || 0;
    e.seat_gib_hours += row.seat_gib_hours || 0;
    e.seat_wakes += row.seat_wakes || 0;
    e.seat_cold_wakes += row.seat_cold_wakes || 0;
  }
  for (const row of storage) entry(row.tenant_id).workspace_gib_days += row.gib_days || 0;
  const ranked = [...byTenant.values()];
  const total = ranked.reduce((sum, e) => sum + e.seat_gib_hours, 0);
  for (const e of ranked) {
    e.average_gib = hours > 0 ? e.seat_gib_hours / hours : 0;
    e.share_percent = total > 0 ? (e.seat_gib_hours / total) * 100 : 0;
  }
  return ranked.sort((a, b) => b.seat_gib_hours - a.seat_gib_hours || b.seat_hours - a.seat_hours
    || a.tenant_id.localeCompare(b.tenant_id));
}
