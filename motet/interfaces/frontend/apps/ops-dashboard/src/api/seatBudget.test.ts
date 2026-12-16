/**
 * Motet - Ops Dashboard - Seat budget rules tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-15
 *
 * Description:
 *     How Seats reads an organization's seat budget: the memory format,
 *     the warning level, the percent held, where the budget comes from, the
 *     Valkey note and the order of what holds it; the limits an admin may
 *     set and why one would be refused.
 *     Run: npx tsx --test src/api/seatBudget.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import { budgetLevel, budgetPercent, budgetSource, holders, limitBounds, limitProblem, valkeyNote } from "./seatBudget";
import { fmtMiB } from "./sizeClasses";

test("memory reads short", () => {
  assert.equal(fmtMiB(512), "512 MiB");
  assert.equal(fmtMiB(2048), "2 GiB");
  assert.equal(fmtMiB(7424), "7.25 GiB");
  assert.equal(fmtMiB(null), "—");
});

test("the budget is full when no small seat fits, near at 80%", () => {
  assert.equal(budgetLevel({ budget_mib: 8192, held_mib: 7800 }), "full");
  assert.equal(budgetLevel({ budget_mib: 8192, held_mib: 7424 }), "near");
  assert.equal(budgetLevel({ budget_mib: 8192, held_mib: 6600 }), "near");
  assert.equal(budgetLevel({ budget_mib: 16384, held_mib: 5376 }), "ok");
  assert.equal(budgetLevel(undefined), "ok");
  assert.equal(budgetPercent({ budget_mib: 8192, held_mib: 9472 }), 100);
  assert.equal(budgetPercent({ budget_mib: 16384, held_mib: 4096 }), 25);
});

test("the source names the admin's limit beside the plan", () => {
  assert.equal(budgetSource({ plan_gib: 16, limit_gib: 0 }), "your plan");
  assert.equal(budgetSource({ plan_gib: 16, limit_gib: 12 }), "your admin's limit (plan 16 GiB)");
});

test("the Valkey is named only once it has grown", () => {
  assert.equal(valkeyNote("xsmall"), null);
  assert.equal(valkeyNote("medium"), "Its Valkey has grown to medium (1 GiB) and counts in the budget.");
});

test("what holds the budget is largest first", () => {
  assert.deepEqual(holders({ mcp_server: 1024, worker: 4096, valkey: 256 }, (k) => k.toUpperCase()).map((h) => h.label),
                   ["WORKER", "MCP_SERVER", "VALKEY"]);
});

test("the limit is between what the seats that always run hold (rounded up) and the plan", () => {
  assert.deepEqual(limitBounds({ plan_gib: 16, fixed_mib: 3328 }), { min: 4, max: 16 });
  assert.deepEqual(limitBounds({ plan_gib: 16, fixed_mib: 4096 }), { min: 4, max: 16 });
  // While the Valkey sleeps the seats that always run are not counted; the API still checks them.
  assert.deepEqual(limitBounds({ plan_gib: 8, fixed_mib: null }), { min: 1, max: 8 });
});

test("a limit above the plan or under the seats that always run is refused before the API is asked", () => {
  const budget = { plan_gib: 16, fixed_mib: 6400 };
  assert.equal(limitProblem(0, budget), null);
  assert.equal(limitProblem(12, budget), null);
  assert.equal(limitProblem(16, budget), null);
  assert.match(limitProblem(24, budget) ?? "", /at most the plan's 16 GiB/);
  assert.match(limitProblem(6, budget) ?? "", /Seats that always run hold 6\.25 GiB; a 6 GiB budget/);
  assert.equal(limitProblem(7, budget), null);
  assert.match(limitProblem(2.5, budget) ?? "", /whole number/);
  assert.match(limitProblem(-1, budget) ?? "", /whole number/);
  assert.equal(limitProblem(1, { plan_gib: 16, fixed_mib: null }), null);
});
