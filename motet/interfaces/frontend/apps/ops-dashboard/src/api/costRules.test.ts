/**
 * Motet - Ops Dashboard - Cost rules tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-11
 *
 * Description:
 *     Times read in UTC, and a value the API did not send reads as
 *     unknown, never as zero. Organizations rank by the memory their
 *     seats held over the window.
 *     Run: npx tsx --test src/api/costRules.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import { count, formatUtc, money, rankOrganizations, sumKnown, windowHours } from "./costRules";

test("times are UTC and say so", () => {
  assert.equal(formatUtc("2026-10-08T01:43:12Z", true, "en-US"), "Oct 8, 01:43:12 UTC");
  assert.equal(formatUtc("2026-10-08T01:43:12Z", false, "en-US"), "01:43:12 UTC");
});

test("what the API did not send is unknown, not zero", () => {
  assert.equal(money(undefined), "—");
  assert.equal(money(0), "$0.00");
  assert.equal(money(0.0064), "$0.0064");
  assert.equal(money(0.4213), "$0.42");
  assert.equal(money(12.3456), "$12.35");
  assert.equal(count(null), "—");
  assert.equal(count(12), "12");
  assert.equal(sumKnown(undefined, undefined), undefined);
  assert.equal(sumKnown(1, undefined, 2), 3);
});

test("a window's hours stop at now while its last day runs", () => {
  assert.equal(windowHours("2026-11-05", 7, Date.parse("2026-11-11T12:00:00Z")), 156);
  assert.equal(windowHours("2026-11-01", 7, Date.parse("2026-11-11T12:00:00Z")), 168);
  assert.equal(windowHours("2026-11-12", 7, Date.parse("2026-11-11T12:00:00Z")), 0);
});

test("organizations rank by the memory their seats held", () => {
  const rows = [
    { date: "2026-11-10", tenant_id: "acme", role: "tenant", seat_hours: 10, seat_gib_hours: 5, seat_wakes: 4, seat_cold_wakes: 1 },
    { date: "2026-11-11", tenant_id: "acme", role: "mcp_server", seat_hours: 1, seat_gib_hours: 2, seat_wakes: 2 },
    { date: "2026-11-11", tenant_id: "demo-org", role: "mcp_server", seat_hours: 6, seat_gib_hours: 21, seat_wakes: 3, seat_cold_wakes: 3 },
  ];
  const storage = [
    { date: "2026-11-10", tenant_id: "acme", gib_days: 0.5 },
    { date: "2026-11-11", tenant_id: "idle-org", gib_days: 2 },
  ];
  const ranked = rankOrganizations(rows, storage, 7);
  assert.deepEqual(ranked.map((r) => r.tenant_id), ["demo-org", "acme", "idle-org"]);
  assert.deepEqual(ranked[0], { tenant_id: "demo-org", seat_hours: 6, seat_gib_hours: 21, seat_wakes: 3, seat_cold_wakes: 3,
                                workspace_gib_days: 0, average_gib: 3, share_percent: 75 });
  assert.deepEqual(ranked[1], { tenant_id: "acme", seat_hours: 11, seat_gib_hours: 7, seat_wakes: 6, seat_cold_wakes: 1,
                                workspace_gib_days: 0.5, average_gib: 1, share_percent: 25 });
  assert.equal(ranked[2].workspace_gib_days, 2);
  assert.equal(ranked[2].share_percent, 0);
});

test("an empty window ranks nothing and divides by nothing", () => {
  assert.deepEqual(rankOrganizations([], [], 0), []);
  const [only] = rankOrganizations([{ date: "2026-11-11", tenant_id: "acme", role: "tenant" }], [], 0);
  assert.equal(only.average_gib, 0);
  assert.equal(only.share_percent, 0);
});
