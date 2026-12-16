/**
 * Motet - Ops Dashboard - Budget Rules
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-30
 *
 * Description:
 *     The Budgets tab's form, kept apart from React so it is unit-tested:
 *     the organization's limits and each person's (people and
 *     service-account tokens alike) as the form shows them, and the body of
 *     PUT /api/v1/cost/budget from what the admin typed. An empty limit
 *     removes it (sent as 0, which the budget record stores as no limit).
 *     And the budget status as Budgets' bars and Spend's one line say it:
 *     the status word and colour, a limit's share spent, the bar's colour
 *     against the alert threshold.
 *
 * Dependencies:
 *     - ./costRules: money, the spend-total format (formatUsd)
 *
 * Usage:
 *     const body = budgetUpdate({ daily: "", monthly: "500", personDaily: "5", personMonthly: "", alertPct: "80" });
 *     budgetLine(0.5, 3.2, { daily_limit_usd: 5 })   // "Today $0.50 of $5.00 · this month $3.20 of no limit"
 */
import { money } from "./costRules";

export interface BudgetConfig {
  tenant_id: string;
  daily_limit_usd?: number | null;
  monthly_limit_usd?: number | null;
  alert_threshold_pct?: number | null;
  person_daily_limit_usd?: number | null;
  person_monthly_limit_usd?: number | null;
}

export interface BudgetForm {
  daily: string;
  monthly: string;
  personDaily: string;
  personMonthly: string;
  alertPct: string;
}

export interface BudgetUpdate {
  daily_limit_usd: number;
  monthly_limit_usd: number;
  person_daily_limit_usd: number;
  person_monthly_limit_usd: number;
  alert_threshold_pct: number;
}

export const DEFAULT_ALERT_PCT = 80;

/** The form for the stored limits; no limit shows as empty. */
export function budgetForm(config: BudgetConfig | undefined): BudgetForm {
  const text = (value?: number | null) => (value && value > 0 ? String(value) : "");
  return {
    daily: text(config?.daily_limit_usd),
    monthly: text(config?.monthly_limit_usd),
    personDaily: text(config?.person_daily_limit_usd),
    personMonthly: text(config?.person_monthly_limit_usd),
    alertPct: String(config?.alert_threshold_pct ?? DEFAULT_ALERT_PCT),
  };
}

/** What is wrong with the form, or null. */
export function budgetProblem(form: BudgetForm): string | null {
  const limits = [
    ["Daily limit", form.daily],
    ["Monthly limit", form.monthly],
    ["Daily limit per person", form.personDaily],
    ["Monthly limit per person", form.personMonthly],
  ] as const;
  for (const [label, value] of limits) {
    if (value.trim() && !(Number(value) > 0)) return `${label} must be a positive amount, or empty for no limit`;
  }
  const pct = Number(form.alertPct);
  if (!(pct > 0 && pct <= 100)) return "Alert at must be a percentage from 1 to 100";
  if (form.daily.trim() && form.monthly.trim() && Number(form.daily) > Number(form.monthly)) {
    return "The daily limit is more than the monthly limit";
  }
  if (form.personDaily.trim() && form.personMonthly.trim() && Number(form.personDaily) > Number(form.personMonthly)) {
    return "The daily limit per person is more than the monthly limit per person";
  }
  return null;
}

/** The PUT body: an empty limit is 0, which removes it. */
export function budgetUpdate(form: BudgetForm): BudgetUpdate {
  const amount = (value: string) => (value.trim() ? Number(value) : 0);
  return {
    daily_limit_usd: amount(form.daily),
    monthly_limit_usd: amount(form.monthly),
    person_daily_limit_usd: amount(form.personDaily),
    person_monthly_limit_usd: amount(form.personMonthly),
    alert_threshold_pct: Number(form.alertPct),
  };
}

/** The status word the budget tag shows; "…" while it loads, "UNKNOWN" when it could not be read. */
export function budgetStatusText(status: string, failed: boolean): string {
  if (status === "no_limit") return "NO LIMIT";
  if (status === "unknown") return failed ? "UNKNOWN" : "…";
  if (status === "not_applicable") return "N/A";
  return status.toUpperCase();
}

/** The budget tag's colour: red past a limit or at critical, orange at the alert threshold, green under it. */
export function budgetStatusColor(status: string): "error" | "warning" | "success" | "default" {
  if (status === "exceeded" || status === "critical") return "error";
  if (status === "warning") return "warning";
  if (status === "ok") return "success";
  return "default";
}

/** A limit as the page says it: "$5.00", or "no limit" when none is set. */
export function limitText(limit?: number | null): string {
  return limit && limit > 0 ? `$${limit.toFixed(2)}` : "no limit";
}

/** The share of a limit spent, as a percent capped at 100; null when there is no limit. */
export function budgetPercent(spent: number, limit?: number | null): number | null {
  return limit && limit > 0 ? Math.min((spent / limit) * 100, 100) : null;
}

/** A budget bar's colour: exception at the limit, active from the alert threshold, success under it. */
export function budgetBarStatus(percent: number, alertPct: number = DEFAULT_ALERT_PCT): "exception" | "active" | "success" {
  if (percent >= 100) return "exception";
  return percent >= alertPct ? "active" : "success";
}

/** Today's and this month's spend against their limits, on one line. */
export function budgetLine(daily: number, monthly: number, limits: { daily_limit_usd?: number | null; monthly_limit_usd?: number | null }): string {
  return `Today ${money(daily)} of ${limitText(limits.daily_limit_usd)} · this month ${money(monthly)} of ${limitText(limits.monthly_limit_usd)}`;
}
