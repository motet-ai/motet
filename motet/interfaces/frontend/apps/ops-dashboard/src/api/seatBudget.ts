/**
 * Motet - Ops Dashboard - Seat budget rules
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-09
 *
 * Description:
 *     An organization's seat budget as Seats shows it: the class memory its
 *     running seats may hold at once (GET /api/v1/tenants/{id}/seats/budget),
 *     what holds it now by role and by package, and the seats refused at it
 *     this week. The shapes and rules here are pure (the warning
 *     level, the line under the bar) so they are tested without a browser;
 *     the query is ``seatBudgetQuery`` in ``seats.ts``.
 *
 *     The organization's own limit on it (PUT /api/v1/tenants/{id}/seat-budget,
 *     ``setSeatBudgetLimit`` in ``seats.ts``) is between what its seats that
 *     always run hold and its plan, or 0 for the plan: ``limitBounds`` and
 *     ``limitProblem`` say so before the API is asked, which decides.
 *
 * Usage:
 *     budgetLevel(budget)   // "ok" | "near" | "full"
 *     limitProblem(12, budget)   // null, or why the API would refuse 12 GiB
 *
 * Notes:
 *     - Class memory and its formatter are ``sizeClasses.ts`` (``CLASS_MIB``, ``fmtMiB``).
 */
import { CLASS_MIB, SMALLEST_SEAT_CLASS, fmtMiB } from "./sizeClasses";

export interface SeatBudgetRefusal {
  at: number;
  role: string;
  what: string;
  size_class: string;
  need_mib: number;
  held_mib: number;
  budget_mib: number;
  valkey_class: string;
}

export interface SeatBudget {
  tenant_id: string;
  budget_mib: number;
  plan_gib: number;
  limit_gib: number;
  held_mib: number;
  fixed_mib: number | null;
  fixed: Record<string, number> | null;
  valkey_class: string;
  by_role: Record<string, number>;
  by_package: Record<string, number>;
  refusals_7d: number;
  refusals: SeatBudgetRefusal[];
}

/** How full the budget is: ``full`` when another seat of the smallest class would not fit, ``near`` at 80%. */
export function budgetLevel(budget: Pick<SeatBudget, "budget_mib" | "held_mib"> | undefined): "ok" | "near" | "full" {
  if (!budget || budget.budget_mib <= 0) return "ok";
  if (budget.held_mib + CLASS_MIB[SMALLEST_SEAT_CLASS] > budget.budget_mib) return "full";
  return budget.held_mib >= 0.8 * budget.budget_mib ? "near" : "ok";
}

/** Percent of the budget held, 0-100 (a budget passed by seats that always run reads 100). */
export function budgetPercent(budget: Pick<SeatBudget, "budget_mib" | "held_mib"> | undefined): number {
  if (!budget || budget.budget_mib <= 0) return 0;
  return Math.min(100, Math.round((100 * budget.held_mib) / budget.budget_mib));
}

/** Where the budget comes from: the plan, or the admin's lower limit with the plan beside it. */
export function budgetSource(budget: Pick<SeatBudget, "plan_gib" | "limit_gib">): string {
  return budget.limit_gib > 0 ? `your admin's limit (plan ${budget.plan_gib} GiB)` : "your plan";
}

/** The limits an admin may set, in GiB: at least what the seats that always run hold (rounded up; 1 while they
 *  are not counted) and at most the plan. */
export function limitBounds(budget: Pick<SeatBudget, "plan_gib" | "fixed_mib">): { min: number; max: number } {
  const min = budget.fixed_mib == null ? 1 : Math.max(1, Math.ceil(budget.fixed_mib / 1024));
  return { min, max: budget.plan_gib };
}

/** Why the API would refuse ``gib`` as the organization's limit, or null; 0 is the plan and always allowed. */
export function limitProblem(gib: number, budget: Pick<SeatBudget, "plan_gib" | "fixed_mib">): string | null {
  if (!Number.isInteger(gib) || gib < 0) return "The limit is a whole number of GiB.";
  if (gib === 0) return null;
  if (gib > budget.plan_gib) return `The limit is at most the plan's ${budget.plan_gib} GiB; the operator raises the plan.`;
  if (budget.fixed_mib != null && budget.fixed_mib > gib * 1024) {
    return `Seats that always run hold ${fmtMiB(budget.fixed_mib)}; a ${gib} GiB budget would refuse every seat started on demand.`;
  }
  return null;
}

/** The Valkey note: said only when it has grown past its smallest class, since it then takes room from other seats. */
export function valkeyNote(valkeyClass: string, mibByClass: Record<string, number> = CLASS_MIB): string | null {
  if (!valkeyClass || valkeyClass === "xsmall") return null;
  const mib = mibByClass[valkeyClass];
  return `Its Valkey has grown to ${valkeyClass}${mib ? ` (${fmtMiB(mib)})` : ""} and counts in the budget.`;
}

/** Rows of "what holds it", largest first: roles labelled, packages by name. */
export function holders(byKey: Record<string, number>, label: (key: string) => string = (k) => k): { key: string; label: string; mib: number }[] {
  return Object.entries(byKey)
    .map(([key, mib]) => ({ key, label: label(key), mib }))
    .sort((a, b) => b.mib - a.mib || a.label.localeCompare(b.label));
}
