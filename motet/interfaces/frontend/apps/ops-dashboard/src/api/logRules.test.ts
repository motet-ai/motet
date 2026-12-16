/**
 * Motet - Ops Dashboard - Logs page rule tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-24
 *
 * Description:
 *     Unit tests for Manage › Logs' content rule helpers: the held-back
 *     note in words (off, one command, a window), when a reason is
 *     offered, and the reason's length check.
 *     Run: npx tsx --test src/api/logRules.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import { reasonOffered, reasonProblem, withheldNote } from "./logRules";

test("nothing held back says nothing", () => {
  assert.equal(withheldNote(0, null, false), null);
});

test("the note says what was held back and what the admin can do", () => {
  assert.match(withheldNote(1, "reason_needed", false) ?? "", /^1 line of other people's commands .* is their content/);
  assert.match(withheldNote(3, "reason_needed", false) ?? "", /filter to one command and give a reason/);
  assert.match(withheldNote(3, "reason_needed", true) ?? "", /give a reason to read this command's lines/);
  assert.match(withheldNote(2, "admin_access_off", true) ?? "", /admin data access is off/);
});

test("a reason is offered only for one command and only when a case or reason would open it", () => {
  assert.equal(reasonOffered(2, "reason_needed", "cmd-1"), true);
  assert.equal(reasonOffered(2, "reason_needed", undefined), false);
  assert.equal(reasonOffered(2, "admin_access_off", "cmd-1"), false);
  assert.equal(reasonOffered(0, "reason_needed", "cmd-1"), false);
});

test("a reason is 5 to 500 characters once trimmed", () => {
  assert.match(reasonProblem("  hi  ") ?? "", /5 to 500/);
  assert.equal(reasonProblem("Customer ticket 91"), null);
  assert.match(reasonProblem("x".repeat(501)) ?? "", /5 to 500/);
});
