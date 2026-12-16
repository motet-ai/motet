/**
 * Motet - Ops Dashboard - Command content rule tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-25
 *
 * Description:
 *     Unit tests for "Show inputs and result": the note for each source
 *     (working state says nothing, the activity record says until when,
 *     none says why it is gone), parts that did not open, and the refusal
 *     notes by code.
 *     Run: npx tsx --test src/api/commandContentRules.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import { contentNote, refusalNote, type CommandContent } from "./commandContentRules";

const base: CommandContent = { command_id: "c1", source: "working_state", read_errors: {}, access_basis: "owner" };

test("working state needs no note; parts that did not open are named", () => {
  assert.equal(contentNote(base), null);
  assert.match(contentNote({ ...base, read_errors: { result: "record_unreadable" } }) ?? "", /could not be opened: result/);
});

test("the activity record says it came from diagnostics and until when it is kept", () => {
  const note = contentNote({ ...base, source: "activity_record", kept_until: "2026-11-01T10:00:00Z" }) ?? "";
  assert.match(note, /activity record/);
  assert.match(note, /kept until/);
});

test("none says why it is gone", () => {
  assert.match(contentNote({ ...base, source: "none" }) ?? "", /a few minutes after it runs/);
});

test("refusals read by code", () => {
  assert.match(refusalNote("reason_needed") ?? "", /open a case covering them, or give a reason/);
  assert.match(refusalNote("admin_access_off") ?? "", /admin data access is off/);
  assert.equal(refusalNote("not_found"), null);
});
