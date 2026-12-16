/**
 * Motet - Chat Explorer - Send to support wording tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-08
 *
 * Description:
 *     What Send to support's confirmation says is shared.
 *     Run: npx tsx --test src/api/support.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import { shareSummary } from "./support";

test("the confirmation says what is shared, that it is a snapshot, recorded and can be withdrawn", () => {
  const text = shareSummary(2, 1);
  assert.match(text, /2 turns of this conversation and 1 file/);
  assert.match(text, /later turns are not added/);
  assert.match(text, /recorded/);
  assert.match(text, /withdraw/);
  assert.match(shareSummary(1, 0), /1 turn of this conversation and no files/);
});
