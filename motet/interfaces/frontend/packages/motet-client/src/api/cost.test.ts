/**
 * Motet Client - Cost Client Tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-28
 *
 * Description:
 *     Unit tests for pricing a stopped turn from conversation rollups taken
 *     before and after the stop, and for the per-person cost read: its
 *     query string and a refusal as an error.
 *     Run: npx tsx --test src/api/cost.test.ts
 */
import assert from "node:assert/strict";
import { afterEach, test } from "node:test";
import { getPeopleCost, settleStoppedTurnCost, turnCostFromSummaries, type ConversationCostSummary } from "./cost.ts";
import { MotetApiError } from "./errors.ts";

const realFetch = globalThis.fetch;
afterEach(() => {
  globalThis.fetch = realFetch;
});

test("getPeopleCost sends only what was asked and returns the page", async () => {
  const urls: string[] = [];
  const page = { tenant_id: "acme", from: "2026-12-01", to: "2026-12-31", people: [], total_people: 0,
                 total_cost_usd: 0, total_requests: 0, total_tokens: 0, next_cursor: null };
  globalThis.fetch = (async (url: string) => {
    urls.push(url);
    return new Response(JSON.stringify(page), { status: 200, headers: { "Content-Type": "application/json" } });
  }) as typeof fetch;
  const access = { headers: { Authorization: "Bearer sa_x" } };
  assert.deepEqual(await getPeopleCost(access), page);
  await getPeopleCost(access, { from: "2026-12-01", to: "2026-12-31", provider: "portal",
                                principalId: "idp:portal:u 1", limit: 50, cursor: "abc" });
  assert.deepEqual(urls, [
    "/api/v1/cost/people",
    "/api/v1/cost/people?from=2026-12-01&to=2026-12-31&provider=portal&principal_id=idp%3Aportal%3Au+1&limit=50&cursor=abc",
  ]);
});

test("getPeopleCost: a refusal is an error with the API's message", async () => {
  globalThis.fetch = (async () => new Response(JSON.stringify({ detail: "access_denied" }), {
    status: 403, headers: { "Content-Type": "application/json" } })) as typeof fetch;
  await assert.rejects(getPeopleCost({ headers: {} }), (error: unknown) => error instanceof MotetApiError);
});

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
