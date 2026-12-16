/**
 * Motet Client - Cost Client Tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-07
 *
 * Description:
 *     Unit tests for pricing a stopped turn from conversation rollups taken
 *     before and after the stop.
 *     Run: npx tsx --test src/api/cost.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import { settleStoppedTurnCost, turnCostFromSummaries, type ConversationCostSummary } from "./cost.ts";

const noSleep = async () => undefined;

function closeTo(actual: number | null, expected: number): void {
  assert.ok(actual != null && Math.abs(actual - expected) < 1e-9, `${actual} != ${expected}`);
}

test("turnCostFromSummaries: delta once a new call is recorded", () => {
  closeTo(turnCostFromSummaries({ eventCount: 2, costUsd: 0.003 }, { eventCount: 3, costUsd: 0.0041 }), 0.0011);
  assert.equal(turnCostFromSummaries({ eventCount: 2, costUsd: 0.003 }, { eventCount: 2, costUsd: 0.003 }), null);
});

test("turnCostFromSummaries: a conversation with no calls starts at zero", () => {
  closeTo(turnCostFromSummaries({ eventCount: 0, costUsd: null }, { eventCount: 1, costUsd: 0.0016 }), 0.0016);
});

test("turnCostFromSummaries: unknown baseline or unpriced rollup gives null", () => {
  assert.equal(turnCostFromSummaries(null, { eventCount: 1, costUsd: 0.001 }), null);
  assert.equal(turnCostFromSummaries({ eventCount: 2, costUsd: null }, { eventCount: 3, costUsd: 0.001 }), null);
  assert.equal(turnCostFromSummaries({ eventCount: 0, costUsd: null }, { eventCount: 1, costUsd: null }), null);
});

test("settleStoppedTurnCost: waits until the call count stops growing", async () => {
  const rollups: ConversationCostSummary[] = [
    { eventCount: 1, costUsd: 0.001 },
    { eventCount: 2, costUsd: 0.002 },
    { eventCount: 3, costUsd: 0.0035 },
    { eventCount: 3, costUsd: 0.0035 },
  ];
  let calls = 0;
  const seen: number[] = [];
  const cost = await settleStoppedTurnCost({
    baseline: { eventCount: 1, costUsd: 0.001 },
    fetchSummary: async () => rollups[Math.min(calls++, rollups.length - 1)],
    onSummary: (summary) => seen.push(summary.eventCount),
    sleep: noSleep,
  });
  closeTo(cost, 0.0025);
  assert.deepEqual(seen, [1, 2, 3, 3]);
});

test("settleStoppedTurnCost: gives up with the last delta, or null", async () => {
  let count = 1;
  const growing = await settleStoppedTurnCost({
    baseline: { eventCount: 1, costUsd: 0.001 },
    fetchSummary: async () => ({ eventCount: ++count, costUsd: 0.001 * count }),
    maxPolls: 3,
    sleep: noSleep,
  });
  closeTo(growing, 0.003);

  const never = await settleStoppedTurnCost({
    baseline: { eventCount: 1, costUsd: 0.001 },
    fetchSummary: async () => ({ eventCount: 1, costUsd: 0.001 }),
    maxPolls: 3,
    sleep: noSleep,
  });
  assert.equal(never, null);
});

test("settleStoppedTurnCost: stops when cancelled", async () => {
  let fetched = 0;
  const cost = await settleStoppedTurnCost({
    baseline: { eventCount: 0, costUsd: null },
    fetchSummary: async () => {
      fetched += 1;
      return { eventCount: 1, costUsd: 0.001 };
    },
    isCancelled: () => true,
    sleep: noSleep,
  });
  assert.equal(cost, null);
  assert.equal(fetched, 0);
});
