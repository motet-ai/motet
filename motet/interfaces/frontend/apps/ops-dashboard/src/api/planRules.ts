/**
 * Motet - Ops Dashboard - Organization plan rules
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-09
 *
 * Description:
 *     The operator's plan editor on Organizations: an organization's tier,
 *     seat budget, largest size class and seats per package
 *     (GET / PATCH /api/v1/tenants/{id}/plan). A field left empty takes
 *     its tier's value, which the editor shows as the field's placeholder.
 *     The rules here are pure (the form's starting values, each
 *     placeholder, the least budget allowed, the change to send) so they
 *     are tested without a browser; the fetches are ``fetchTenantPlans``,
 *     ``fetchTenantPlan`` and ``changeTenantPlan`` in ``tenants.ts``. The
 *     page's Plan column shows each organization's plan before the editor
 *     is opened (``planParts``).
 *
 * Usage:
 *     planForm(plan)                       // the form's starting values
 *     tierValues(plan, "pro")              // what the pro tier gives
 *     planChange(plan, values)             // only what changed, or null
 *     planParts(summary)                   // the Plan column's parts, own values marked
 *
 * Notes:
 *     - Empty means the tier's: the API stores 0 or "" for it.
 *     - Run: npx tsx --test src/api/planRules.test.ts
 */
import { fmtMiB } from "./sizeClasses";

/** A plan's values as they apply (a tier's, or an organization's with its own values). */
export interface PlanValues {
  tier: string;
  seat_budget_gib: number;
  max_size_class: string;
  max_package_seats: number;
}

/** An organization's plan as the Organizations page lists it (GET /api/v1/tenants/plans). */
export interface TenantPlanSummary {
  tenant_id: string;
  tier: string;
  /** Its own seat budget in GiB; 0 is its tier's. */
  seat_budget_gib: number;
  /** Its own largest class; "" is its tier's. */
  max_size_class: string;
  /** Its own most seats per package; 0 is its tier's. */
  max_package_seats: number;
  applies: PlanValues;
  seat_budget_limit_gib: number;
}

export interface TenantPlanList {
  plans: TenantPlanSummary[];
  tiers: PlanValues[];
}

export interface TenantPlan extends TenantPlanSummary {
  /** MiB its seats that always run hold; absent while its Valkey sleeps. */
  fixed_mib?: number | null;
  tiers: PlanValues[];
  size_classes: string[];
  notes: string[];
}

export interface PlanChangeRequest {
  tier?: string;
  seat_budget_gib?: number;
  max_size_class?: string;
  max_package_seats?: number;
}

/** The editor's fields: a number or class left empty (null, "" or undefined) is the tier's. */
export interface PlanFormValues {
  tier: string;
  seat_budget_gib?: number | null;
  max_size_class?: string | null;
  max_package_seats?: number | null;
}

/** The values the platform gives a tier no plan setting names (the API's defaults). */
export const PLATFORM_PLAN: Omit<PlanValues, "tier"> = { seat_budget_gib: 16, max_size_class: "large", max_package_seats: 4 };

/** What a tier gives: its row in the plan's tiers, else the platform's values. */
export function tierValues(plan: Pick<TenantPlan, "tiers">, tier: string): PlanValues {
  return plan.tiers.find((t) => t.tier === tier) ?? { tier, ...PLATFORM_PLAN };
}

/** The form's starting values: the organization's own values, empty where it has its tier's. */
export function planForm(plan: TenantPlan): PlanFormValues {
  return {
    tier: plan.tier,
    seat_budget_gib: plan.seat_budget_gib > 0 ? plan.seat_budget_gib : null,
    max_size_class: plan.max_size_class || null,
    max_package_seats: plan.max_package_seats > 0 ? plan.max_package_seats : null,
  };
}

/** Each field's placeholder: the chosen tier's value, which an empty field takes. */
export function planPlaceholders(values: PlanValues): { seat_budget_gib: string; max_size_class: string; max_package_seats: string } {
  const from = `${values.tier}'s`;
  return {
    seat_budget_gib: `${values.seat_budget_gib} (${from})`,
    max_size_class: `${values.max_size_class} (${from})`,
    max_package_seats: `${values.max_package_seats} (${from})`,
  };
}

/** The least seat budget the API takes when it lowers one, in whole GiB: what the seats that always run hold. */
export function budgetFloorGiB(fixedMiB: number | null | undefined): number | null {
  if (fixedMiB == null || fixedMiB <= 0) return null;
  return Math.ceil(fixedMiB / 1024);
}

/** The line under the seat budget: what always runs, and the admin's limit when there is one. */
export function budgetHelp(plan: Pick<TenantPlan, "fixed_mib" | "seat_budget_limit_gib">): string {
  const parts: string[] = [];
  parts.push(
    plan.fixed_mib == null
      ? "What its seats that always run hold is unknown while its Valkey sleeps."
      : `Its seats that always run hold ${fmtMiB(plan.fixed_mib)}; a lower budget is refused.`,
  );
  if (plan.seat_budget_limit_gib > 0) {
    parts.push(`Its admin limits it to ${plan.seat_budget_limit_gib} GiB; a plan below that clears the limit.`);
  }
  return parts.join(" ");
}

/** The change to send: only the fields that differ from the organization's own values; null when nothing does. */
export function planChange(plan: TenantPlan, values: PlanFormValues): PlanChangeRequest | null {
  const change: PlanChangeRequest = {};
  const tier = (values.tier ?? "").trim();
  if (tier && tier !== plan.tier) change.tier = tier;
  const budget = values.seat_budget_gib ?? 0;
  if (budget !== plan.seat_budget_gib) change.seat_budget_gib = budget;
  const size = values.max_size_class ?? "";
  if (size !== plan.max_size_class) change.max_size_class = size;
  const seats = values.max_package_seats ?? 0;
  if (seats !== plan.max_package_seats) change.max_package_seats = seats;
  return Object.keys(change).length ? change : null;
}

/** One part of the Plan column: its text, and whether it is the organization's own value rather than its tier's. */
export interface PlanPart {
  key: "tier" | "seat_budget_gib" | "max_size_class" | "max_package_seats" | "limit";
  text: string;
  own: boolean;
}

/**
 * The Plan column's parts: the tier, then each value as it applies, marked ``own`` when the organization has its own;
 * then its admin's seat budget limit when it has one (what its seats actually get).
 */
export function planParts(plan: TenantPlanSummary): PlanPart[] {
  const parts: PlanPart[] = [
    { key: "tier", text: plan.applies.tier, own: false },
    { key: "seat_budget_gib", text: `${plan.applies.seat_budget_gib} GiB`, own: plan.seat_budget_gib > 0 },
    { key: "max_size_class", text: `up to ${plan.applies.max_size_class}`, own: !!plan.max_size_class },
    { key: "max_package_seats", text: `${plan.applies.max_package_seats} seats per package`, own: plan.max_package_seats > 0 },
  ];
  if (plan.seat_budget_limit_gib > 0 && plan.seat_budget_limit_gib < plan.applies.seat_budget_gib) {
    parts.push({ key: "limit", text: `admin limit ${plan.seat_budget_limit_gib} GiB`, own: false });
  }
  return parts;
}

/** The plan of ``tenantId`` from the list, or null when it has no compute domain. */
export function planFor(list: TenantPlanList | undefined, tenantId: string): TenantPlanSummary | null {
  return list?.plans.find((p) => p.tenant_id === tenantId) ?? null;
}

/** One line for the Plan column: the plan as it applies. */
export function planSummary(applies: PlanValues): string {
  return `${applies.tier} · ${applies.seat_budget_gib} GiB · up to ${applies.max_size_class} · ${applies.max_package_seats} seats per package`;
}
