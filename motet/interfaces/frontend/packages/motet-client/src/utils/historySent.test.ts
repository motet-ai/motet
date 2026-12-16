/**
 * Motet Client - History Sent Tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-07
 *
 * Description:
 *     Unit tests for the history-sent record: reading it from a frame or a
 *     history item, finding the newest assistant message's, and wording it
 *     as a short line ("History 24k of 80k tokens · 98% cached", the
 *     earliest turns not sent) with hover detail.
 *     Run: npx tsx --test src/utils/historySent.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import { asHistorySent, cachedPercent, describeHistorySent, latestHistorySent, shortTokens } from "./historySent.ts";

const RECORD = {
  tokens: 24_100,
  size: 80_000,
  limited_by: "setting",
  turns_sent: 12,
  turns_left_out: 0,
  prompt_tokens: 51_000,
  cache_read_tokens: 49_980,
};

test("asHistorySent: keeps known fields and needs a token count", () => {
  const { turns_sent: _dropped, ...rest } = RECORD;
  assert.deepEqual(asHistorySent({ ...RECORD, extra: "x", turns_sent: -1 }), rest);
  assert.equal(asHistorySent({ size: 80_000 }), null);
  assert.equal(asHistorySent("24k"), null);
  assert.equal(asHistorySent(null), null);
});

test("shortTokens: short counts", () => {
  assert.equal(shortTokens(900), "900");
  assert.equal(shortTokens(2_400), "2.4k");
  assert.equal(shortTokens(3_000), "3k");
  assert.equal(shortTokens(24_100), "24k");
  assert.equal(shortTokens(100_000), "100k");
  assert.equal(shortTokens(1_250_000), "1.3M");
});

test("describeHistorySent: far from the size, the line leaves the size to the hover", () => {
  const text = describeHistorySent(RECORD);
  assert.equal(text.summary, "History 24k tokens · 98% cached");
  assert.deepEqual(text.details, [
    "Sent to the model: the agent's instructions and 12 earlier turns, 24,100 tokens (estimated)",
    "No earlier turns left out",
    "The oldest turns are left out past 80,000 tokens (set by the history setting, the agent's or else the organization's)",
    "Prompt tokens this reply, all model calls: 51,000, 49,980 read from cache (98%)",
  ]);
});

test("describeHistorySent: within a fifth of the size, the line names the size", () => {
  assert.equal(describeHistorySent({ ...RECORD, tokens: 63_999 }).summary, "History 64k tokens · 98% cached");
  assert.equal(describeHistorySent({ ...RECORD, tokens: 64_000 }).summary, "History 64k of 80k tokens · 98% cached");
  assert.equal(describeHistorySent({ ...RECORD, tokens: 79_500 }).summary, "History 80k of 80k tokens · 98% cached");
});

test("describeHistorySent: names the earliest turns not sent, and the size with them", () => {
  const text = describeHistorySent({ ...RECORD, turns_left_out: 40, limited_by: "price_step" });
  assert.equal(text.summary, "History 24k of 80k tokens · 98% cached · earliest 40 turns not sent");
  assert.ok(text.details.includes(
    "The oldest turns are left out past 80,000 tokens (set by the prompt size where the model's price goes up)",
  ));
  assert.ok(text.details.includes("Earliest turns not sent: 40 (the agent does not see them this reply)"));
  assert.ok(describeHistorySent({ ...RECORD, limited_by: "ceiling" }).details
    .includes("The oldest turns are left out past 80,000 tokens (set by the organization's history ceiling)"));
  assert.ok(describeHistorySent({ ...RECORD, limited_by: "max_cost_usd" }).details
    .includes("The oldest turns are left out past 80,000 tokens (set by half the reply's cost limit, at this model's price)"));
  assert.equal(describeHistorySent({ ...RECORD, turns_left_out: 1 }).summary.endsWith("earliest turn not sent"), true);
});

test("describeHistorySent: no size, no cache reads and no earlier turns", () => {
  const record = { tokens: 1_200, turns_sent: 0, turns_left_out: 0, prompt_tokens: 1_300 };
  assert.equal(cachedPercent(record), null);
  const text = describeHistorySent(record);
  assert.equal(text.summary, "History 1.2k tokens");
  assert.deepEqual(text.details, [
    "Sent to the model: the agent's instructions and no earlier turns, 1,200 tokens (estimated)",
    "No earlier turns left out",
    "Prompt tokens this reply, all model calls: 1,300",
  ]);
  assert.equal(
    describeHistorySent({ tokens: 900, turns_sent: 1 }).details[0],
    "Sent to the model: the agent's instructions and 1 earlier turn, 900 tokens (estimated)",
  );
});

test("latestHistorySent: the newest assistant message's record, null while it has none", () => {
  const rows = [
    { message: { role: "user" } },
    { message: { role: "assistant", meta: { historySent: RECORD } } },
    { message: { role: "user" } },
  ];
  assert.deepEqual(latestHistorySent(rows), RECORD);
  assert.equal(latestHistorySent([...rows, { message: { role: "assistant", meta: {} } }]), null);
  assert.deepEqual(latestHistorySent([{ role: "assistant", meta: { historySent: RECORD } }]), RECORD);
  assert.equal(latestHistorySent([]), null);
});
