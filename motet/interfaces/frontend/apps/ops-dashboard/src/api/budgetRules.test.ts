/**
 * Motet - Ops Dashboard - Budget Rules Tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-30
 *
 * Description:
 *     Unit tests for the Budgets tab's form: stored limits shown, what the
 *     admin typed checked, and an empty limit sent as 0 (no limit). The
 *     status as Budgets' bars and Spend's line say it.
 *     Run: npx tsx --test src/api/budgetRules.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import {
  budgetBarStatus, budgetForm, budgetLine, budgetPercent, budgetProblem, budgetStatusColor, budgetStatusText, budgetUpdate, limitText,
} from "./budgetRules";

test("no limit shows as empty, and the alert defaults to 80%", () => {
  assert.deepEqual(budgetForm(undefined), { daily: "", monthly: "", personDaily: "", personMonthly: "", alertPct: "80" });
  assert.deepEqual(
    budgetForm({ tenant_id: "acme", daily_limit_usd: 0, monthly_limit_usd: 500, alert_threshold_pct: 90,
                 person_daily_limit_usd: 5, person_monthly_limit_usd: null }),
    { daily: "", monthly: "500", personDaily: "5", personMonthly: "", alertPct: "90" });
});

test("an empty limit is sent as 0, which removes it", () => {
  assert.deepEqual(budgetUpdate({ daily: " ", monthly: "500", personDaily: "", personMonthly: "", alertPct: "75" }),
    { daily_limit_usd: 0, monthly_limit_usd: 500, person_daily_limit_usd: 0, person_monthly_limit_usd: 0,
      alert_threshold_pct: 75 });
});

test("what the admin typed is checked before it is sent", () => {
  assert.equal(budgetProblem({ daily: "", monthly: "", personDaily: "", personMonthly: "", alertPct: "80" }), null);
  assert.match(budgetProblem({ daily: "-5", monthly: "", personDaily: "", personMonthly: "", alertPct: "80" }) ?? "", /Daily limit/);
  assert.match(budgetProblem({ daily: "", monthly: "abc", personDaily: "", personMonthly: "", alertPct: "80" }) ?? "", /Monthly limit/);
  assert.match(budgetProblem({ daily: "", monthly: "", personDaily: "", personMonthly: "", alertPct: "120" }) ?? "", /percentage/);
  assert.match(budgetProblem({ daily: "50", monthly: "20", personDaily: "", personMonthly: "", alertPct: "80" }) ?? "", /more than the monthly/);
  assert.match(budgetProblem({ daily: "", monthly: "", personDaily: "0", personMonthly: "", alertPct: "80" }) ?? "", /per person/);
  assert.match(budgetProblem({ daily: "", monthly: "", personDaily: "9", personMonthly: "3", alertPct: "80" }) ?? "",
    /daily limit per person is more/);
});

test("the status reads plainly, and unknown is not ok", () => {
  assert.equal(budgetStatusText("no_limit", false), "NO LIMIT");
  assert.equal(budgetStatusText("unknown", false), "…");
  assert.equal(budgetStatusText("unknown", true), "UNKNOWN");
  assert.equal(budgetStatusText("not_applicable", false), "N/A");
  assert.equal(budgetStatusText("warning", false), "WARNING");
  assert.equal(budgetStatusColor("exceeded"), "error");
  assert.equal(budgetStatusColor("warning"), "warning");
  assert.equal(budgetStatusColor("ok"), "success");
  assert.equal(budgetStatusColor("unknown"), "default");
});

test("a limit's share and bar follow the alert threshold; no limit has no bar", () => {
  assert.equal(budgetPercent(2, 4), 50);
  assert.equal(budgetPercent(9, 4), 100);
  assert.equal(budgetPercent(2, null), null);
  assert.equal(budgetBarStatus(100), "exception");
  assert.equal(budgetBarStatus(85), "active");
  assert.equal(budgetBarStatus(85, 90), "success");
  assert.equal(limitText(0), "no limit");
  assert.equal(budgetLine(0.5, 3.2, { daily_limit_usd: 5 }), "Today $0.50 of $5.00 · this month $3.20 of no limit");
});
