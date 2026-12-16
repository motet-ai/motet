/**
 * Motet - Ops Dashboard - Organization plan rules tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-09
 *
 * Description:
 *     How the operator's plan editor on Organizations reads and changes a
 *     plan: empty fields are the tier's and show its values, the change
 *     sends only what differs, the budget's floor and help line, and the
 *     Plan column's parts (own values marked, the admin's limit).
 *     Run: npx tsx --test src/api/planRules.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import {
  budgetFloorGiB,
  budgetHelp,
  planChange,
  planFor,
  planForm,
  planParts,
  planPlaceholders,
  planSummary,
  tierValues,
  type TenantPlan,
} from "./planRules";

const PLAN: TenantPlan = {
  tenant_id: "acme",
  tier: "standard",
  seat_budget_gib: 0,
  max_size_class: "",
  max_package_seats: 3,
  applies: { tier: "standard", seat_budget_gib: 16, max_size_class: "large", max_package_seats: 3 },
  seat_budget_limit_gib: 12,
  fixed_mib: 5376,
  tiers: [
    { tier: "pro", seat_budget_gib: 64, max_size_class: "xlarge", max_package_seats: 8 },
    { tier: "standard", seat_budget_gib: 16, max_size_class: "large", max_package_seats: 4 },
  ],
  size_classes: ["small", "medium", "large", "xlarge"],
  notes: [],
};

test("the form starts from the organization's own values, empty where it has its tier's", () => {
  assert.deepEqual(planForm(PLAN), { tier: "standard", seat_budget_gib: null, max_size_class: null, max_package_seats: 3 });
});

test("an empty field shows the chosen tier's value", () => {
  assert.deepEqual(planPlaceholders(tierValues(PLAN, "pro")), {
    seat_budget_gib: "64 (pro's)", max_size_class: "xlarge (pro's)", max_package_seats: "8 (pro's)",
  });
  assert.deepEqual(tierValues(PLAN, "gold"), { tier: "gold", seat_budget_gib: 16, max_size_class: "large", max_package_seats: 4 });
});

test("the change sends only what differs, an emptied field as the tier's", () => {
  assert.equal(planChange(PLAN, planForm(PLAN)), null);
  assert.deepEqual(planChange(PLAN, { ...planForm(PLAN), seat_budget_gib: 32, max_size_class: "xlarge" }),
                   { seat_budget_gib: 32, max_size_class: "xlarge" });
  assert.deepEqual(planChange(PLAN, { tier: " pro ", max_package_seats: null }), { tier: "pro", max_package_seats: 0 });
  const own = { ...PLAN, seat_budget_gib: 24, max_size_class: "medium" };
  assert.deepEqual(planChange(own, { tier: "standard", seat_budget_gib: undefined, max_size_class: "", max_package_seats: 3 }),
                   { seat_budget_gib: 0, max_size_class: "" });
});

test("the budget's floor is what always runs, and the help names the admin's limit", () => {
  assert.equal(budgetFloorGiB(5376), 6);
  assert.equal(budgetFloorGiB(null), null);
  assert.equal(budgetHelp(PLAN),
               "Its seats that always run hold 5.25 GiB; a lower budget is refused. " +
               "Its admin limits it to 12 GiB; a plan below that clears the limit.");
  assert.equal(budgetHelp({ fixed_mib: null, seat_budget_limit_gib: 0 }),
               "What its seats that always run hold is unknown while its Valkey sleeps.");
});

test("the summary is the plan as it applies", () => {
  assert.equal(planSummary(PLAN.applies), "standard · 16 GiB · up to large · 3 seats per package");
});

test("the Plan column marks the organization's own values and names its admin's limit", () => {
  const own = { ...PLAN, seat_budget_gib: 24, applies: { ...PLAN.applies, seat_budget_gib: 24 } };
  assert.deepEqual(planParts(own).map((p) => [p.text, p.own]), [
    ["standard", false],
    ["24 GiB", true],
    ["up to large", false],
    ["3 seats per package", true],
    ["admin limit 12 GiB", false],
  ]);
  const noLimit = { ...PLAN, seat_budget_limit_gib: 0 };
  assert.equal(planParts(noLimit).some((p) => p.key === "limit"), false);
});

test("an organization missing from the list has no compute domain", () => {
  const list = { plans: [PLAN], tiers: PLAN.tiers };
  assert.equal(planFor(list, "acme")?.tenant_id, "acme");
  assert.equal(planFor(list, "initech"), null);
  assert.equal(planFor(undefined, "acme"), null);
});
