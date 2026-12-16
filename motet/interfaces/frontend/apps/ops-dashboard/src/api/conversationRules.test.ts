/**
 * Motet - Ops Dashboard - People's conversation rule tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-24
 *
 * Description:
 *     Unit tests for Manage › Conversations' rules: the page's counters
 *     over the listing or the per-person totals, the file name an export is
 *     saved as, and who said a transcript message.
 *     Run: npx tsx --test src/api/conversationRules.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import { conversationFileName, conversationTotals, transcriptSpeaker, unixTime } from "./conversationRules";

test("the counters count conversations, people and spawned ones", () => {
  assert.deepEqual(
    conversationTotals({
      mode: "conversations",
      totals: [],
      conversations: [
        { conversation_id: "c1", owner_id: "ada", owned: false },
        { conversation_id: "c2", owner_id: "ada", parent_conversation_id: "c1", owned: false },
        { conversation_id: "c3", owner_id: "bob", owned: false },
      ],
    }),
    { conversations: 3, people: 2, spawned: 1 },
  );
});

test("under off the counters sum the per-person totals", () => {
  assert.deepEqual(
    conversationTotals({
      mode: "totals",
      conversations: [],
      totals: [
        { owner_id: "ada", conversations: 4 },
        { owner_id: "bob", conversations: 1 },
      ],
    }),
    { conversations: 5, people: 2, spawned: 0 },
  );
});

test("an export is saved under the project, the conversation and the day, with unsafe characters replaced", () => {
  const exported = { exported_at: "2026-10-24T17:00:00Z", conversation: { conversation_id: "conv/1 x", history: [] } };
  assert.equal(conversationFileName(exported, "research"), "conversation-research-conv_1_x-2026-10-24.json");
  assert.equal(conversationFileName({ ...exported, exported_at: null }, null), "conversation-conv_1_x-export.json");
});

test("the person's turns carry their name, the replies the agent", () => {
  assert.equal(transcriptSpeaker({ role: "user" }, "Ada"), "Ada");
  assert.equal(transcriptSpeaker({ role: "assistant", agent_id: "core.default" }, "Ada"), "Agent (core.default)");
  assert.equal(transcriptSpeaker({ role: "assistant" }, "Ada"), "Agent");
});

test("a missing stamp reads as a dash", () => {
  assert.equal(unixTime(null), "—");
  assert.equal(unixTime(0), "—");
  assert.notEqual(unixTime(1_790_000_000), "—");
});
