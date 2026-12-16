/**
 * Motet - Ops Dashboard - Activity Time Range Tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-27
 *
 * Description:
 *     Unit tests for Activity's shared time range: presets and links, each
 *     page's bounds, and what a tab change carries.
 *     Run: npx tsx --test src/api/activityRange.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import { activityRange, logsBounds, rangeFallback, rangeId, rangeParams, runsBounds } from "./activityRange";

const now = Date.parse("2026-10-27T12:00:30Z");
const p = (s: string) => new URLSearchParams(s);

test("a preset counts back from now, rounded to the minute; the default is 24 hours", () => {
  assert.deepEqual(activityRange(p(""), now), { key: "24h", label: "Last 24 hours", since: "2026-10-26T12:00:00.000Z" });
  assert.equal(activityRange(p("range=1h"), now).since, "2026-10-27T11:00:00.000Z");
  assert.deepEqual(activityRange(p("range=all"), now), { key: "all", label: "Any time", since: undefined });
  assert.equal(activityRange(p("range=bogus"), now).key, "24h");
  assert.equal(activityRange(p(""), now, "all").key, "all", "a page linked to one task opens on any time");
  assert.deepEqual(activityRange(p(""), now + 20_000), activityRange(p(""), now), "stable within the minute");
});

test("since and until from a link win over a preset", () => {
  const range = activityRange(p("range=7d&since=2026-10-20T00:00:00Z&until=2026-10-21T00:00:00Z"), now);
  assert.deepEqual(range, { key: "link", label: "From the link", since: "2026-10-20T00:00:00Z", until: "2026-10-21T00:00:00Z" });
});

test("each page's bounds", () => {
  assert.deepEqual(runsBounds(activityRange(p("range=all"), now)), { since: "1970-01-01T00:00:00.000Z", until: undefined });
  const week = logsBounds(activityRange(p("range=7d"), now), now);
  assert.equal(week.clamped, false);
  const month = logsBounds(activityRange(p("range=30d"), now), now);
  assert.equal(month.clamped, true);
  assert.equal(month.since, new Date(now - 7 * 86400_000).toISOString(), "logs read 7 days at most");
  assert.equal(logsBounds(activityRange(p("range=all"), now), now).clamped, true);
});

test("a tab change carries the range and nothing else", () => {
  assert.equal(rangeParams("?range=7d&taskId=t1&tenant=acme").toString(), "range=7d");
  assert.equal(rangeParams("since=a&until=b&view=access").toString(), "since=a&until=b");
});

test("a tab's own default, and a range's name for query keys", () => {
  assert.equal(rangeFallback("/activity/logs"), "1h");
  assert.equal(rangeFallback("/activity/runs"), "24h");
  assert.equal(rangeFallback(null), "24h");
  assert.equal(rangeId(activityRange(p("range=7d"), now)), "7d");
  assert.equal(rangeId(activityRange(p("range=7d"), now + 3_600_000)), "7d", "a preset keeps its name as the clock moves");
  assert.equal(rangeId(activityRange(p("since=a&until=b"), now)), "link:a:b");
});
