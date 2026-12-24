/**
 * Motet - Chat Explorer - Offered Models Tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-23
 *
 * Description:
 *     Unit tests for which models the composer's select offers.
 *     Run: npx tsx --test src/utils/offeredModels.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import { isOfferedModel } from "./offeredModels";

test("isOfferedModel: a model the API cannot serve is not offered", () => {
  assert.equal(isOfferedModel({ provider: "meta", available: false }), false);
  assert.equal(isOfferedModel({ provider: "local", available: false }), false);
  assert.equal(isOfferedModel({ provider: "openai", available: true }), true);
});

test("isOfferedModel: the mock test model is not offered", () => {
  assert.equal(isOfferedModel({ provider: "mock", available: true }), false);
});
