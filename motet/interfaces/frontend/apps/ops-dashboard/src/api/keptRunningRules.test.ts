/**
 * Motet - Ops Dashboard - Kept running rules tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-23
 *
 * Description:
 *     How Seats names a workspace kept running (by its skill, never its
 *     package), the choice it was kept running for, its times with the day
 *     when not today, who keeps it running, and a long conversation id
 *     shortened.
 *     Run: npx tsx --test src/api/keptRunningRules.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import { choiceWords, clockText, keptWorkspace, shortConversation, whoText } from "./keptRunningRules";

test("a workspace reads as the agent's own code or its skill, never its package", () => {
  assert.equal(keptWorkspace({ skill_name: "" }), "The agent's own code");
  assert.equal(keptWorkspace({ skill_name: "pdf" }), "Skill pdf");
});

test("the choice reads in hours, or as until it finishes", () => {
  assert.equal(choiceWords("1h"), "1 hour");
  assert.equal(choiceWords("4h"), "4 hours");
  assert.equal(choiceWords("until_finished"), "Until it finishes");
  assert.equal(choiceWords("7200s"), "2 hours");
  assert.equal(choiceWords("5400s"), "90 minutes");
  assert.equal(choiceWords(""), "—");
});

test("a time names the day only when it is not today", () => {
  const now = new Date(2026, 10, 23, 12, 0);
  assert.match(clockText(new Date(2026, 10, 23, 16, 30).getTime() / 1000, now), /^4:30.*PM$/);
  assert.match(clockText(new Date(2026, 10, 24, 2, 0).getTime() / 1000, now), /^2:00.*AM, /);
});

test("who reads as the person's name, else their email, else the id", () => {
  assert.equal(whoText("ada", { ada: { display_name: "Ada Lovelace", email: "ada@acme.test" } }), "Ada Lovelace");
  assert.equal(whoText("ada", { ada: { email: "ada@acme.test" } }), "ada@acme.test");
  assert.equal(whoText("ada", {}), "ada");
});

test("a long conversation id is shortened", () => {
  assert.equal(shortConversation("c1"), "c1");
  assert.equal(shortConversation("conv-0123456789abcdef"), "conv-0123456…");
});
