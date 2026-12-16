/**
 * Motet - Ops Dashboard - Support request rules tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-25
 *
 * Description:
 *     The Support page's rules: a request's status in words, who may open
 *     it (nobody once another admin holds it), and the shared turns as
 *     messages. Run: npx tsx --test src/api/supportRules.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import { canOpenRequest, scopeLabel, sharedMessages, supportStatus, type SupportRequest } from "./supportRules";

const base: SupportRequest = {
  request_id: "r1", person_id: "ada", conversation_id: "c1", scope: "turn", turn_count: 1, file_count: 0,
  message: "Help", created_at: "2026-10-25T12:00:00Z", open: true, yours: false,
};

test("a request is waiting, yours, another admin's, or ended", () => {
  assert.equal(supportStatus(base), "Waiting for an admin");
  assert.equal(supportStatus({ ...base, holder_id: "me", yours: true }), "You picked it up");
  assert.equal(supportStatus({ ...base, holder_id: "lead" }, "Lee Lead"), "Picked up by Lee Lead");
  assert.equal(supportStatus({ ...base, open: false }), "Ended");
});

test("only a waiting request or the caller's own opens", () => {
  assert.equal(canOpenRequest(base), true);
  assert.equal(canOpenRequest({ ...base, holder_id: "me", yours: true }), true);
  assert.equal(canOpenRequest({ ...base, holder_id: "lead" }), false);
  assert.equal(canOpenRequest({ ...base, open: false }), false);
});

test("the shared turns become messages, in order, without empty items", () => {
  const turns = [
    [{ role: "user", content: "Q1", created_at: "t1" }, { role: "assistant", content: "", created_at: "t1a" },
      { role: "assistant", content: "A1", created_at: "t1b" }],
    [{ role: "user", content: "Q2", created_at: "t2" }],
  ];
  assert.deepEqual(sharedMessages(turns).map((m) => `${m.role}:${m.text}`), ["user:Q1", "assistant:A1", "user:Q2"]);
  assert.equal(scopeLabel("upto"), "Turns up to one");
});
