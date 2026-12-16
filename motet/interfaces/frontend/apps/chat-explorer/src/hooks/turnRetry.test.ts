/**
 * Motet - Chat Explorer - Turn Retry Tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-09
 *
 * Description:
 *     Unit tests for planTurnRetry / lastTurnFailed: Retry is offered only
 *     for the newest failed turn, drops the failed exchange, and resends the
 *     last user message (with attachments, and continue_after_budget for
 *     the Continue text).
 *     Run: npx tsx --test src/hooks/turnRetry.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import { CONTINUE_AFTER_BUDGET_USER_MESSAGE } from "@motet/client";
import { lastTurnFailed, planTurnRetry } from "./turnRetry";

const failure = {
  code: "service_recovering",
  message: "The service is recovering.",
  retryable: true,
  retryAfterSeconds: null,
};

function row(id: string, message: Record<string, unknown>) {
  return { id, message, status: "success" };
}

test("lastTurnFailed: only when the newest visible row is a failed assistant", () => {
  const ok = [
    row("u1", { role: "user", content: "hi" }),
    row("a1", { role: "assistant", content: "hello" }),
  ];
  assert.equal(lastTurnFailed(ok), false);

  const failed = [
    row("u1", { role: "user", content: "hi" }),
    row("a1", { role: "assistant", content: "", status: "error", meta: { error: failure } }),
  ];
  assert.equal(lastTurnFailed(failed), true);

  const failedThenNew = [...failed, row("u2", { role: "user", content: "again" })];
  assert.equal(lastTurnFailed(failedThenNew), false);

});

test("planTurnRetry: drops the failed exchange and resends the user message", () => {
  const rows = [
    row("u0", { role: "user", content: "first" }),
    row("a0", { role: "assistant", content: "answer" }),
    row("u1", {
      role: "user",
      content: "look at this",
      attachments: [{ artifact_id: "art-1", filename: "a.png", content_type: "image/png", bytes: 10 }],
    }),
    row("a1", { role: "assistant", content: "partial", status: "error", meta: { error: failure } }),
  ];
  const plan = planTurnRetry(rows);
  assert.ok(plan);
  assert.deepEqual(plan.keep.map((r) => (r as { id: string }).id), ["u0", "a0"]);
  assert.deepEqual(plan.request.messages, [
    {
      role: "user",
      content: "look at this",
      attachments: [{ artifact_id: "art-1", filename: "a.png", content_type: "image/png", bytes: 10 }],
    },
  ]);
  assert.equal(plan.request.continue_after_budget, undefined);
});

test("planTurnRetry: Continue text keeps continue_after_budget", () => {
  const rows = [
    row("u1", { role: "user", content: CONTINUE_AFTER_BUDGET_USER_MESSAGE }),
    row("a1", { role: "assistant", content: "", meta: { error: failure } }),
  ];
  assert.equal(planTurnRetry(rows)?.request.continue_after_budget, true);
});

test("planTurnRetry: null without a failed turn or a user message", () => {
  assert.equal(planTurnRetry([row("a1", { role: "assistant", content: "hi" })]), null);
  assert.equal(planTurnRetry([row("a1", { role: "assistant", content: "", meta: { error: failure } })]), null);
  assert.equal(planTurnRetry([]), null);
});
