/**
 * Motet - Ops Dashboard - Action record rules tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-25
 *
 * Description:
 *     Retention bounds, what an entry was in words, and the next page's
 *     cursor.
 *     Run: npx tsx --test src/api/actionRecordRules.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import { entryWhat, nextBefore, retentionProblem } from "./actionRecordRules";

test("entries are kept 7 to 365 whole days", () => {
  for (const ok of [7, 90, 365]) assert.equal(retentionProblem(ok), null);
  for (const bad of [6, 366, 30.5, null]) assert.ok(retentionProblem(bad));
});

test("a tool call names its tool and system; a turn is a turn", () => {
  assert.equal(entryWhat({ tool_name: "mcp.shop.refund", target: "mcp.shop" }), "mcp.shop.refund on mcp.shop");
  assert.equal(entryWhat({ tool_name: "web_search", target: "" }), "web_search");
  assert.equal(entryWhat({ tool_name: "", target: "" }), "Turn");
});

test("a full page pages back from its oldest entry", () => {
  const page = [{ created_at: "2026-10-25T10:00:00Z" }, { created_at: "2026-10-25T09:00:00Z" }];
  assert.equal(nextBefore(page, 2), "2026-10-25T09:00:00Z");
  assert.equal(nextBefore(page, 50), null);
  assert.equal(nextBefore([], 50), null);
});
