/**
 * Motet Client - Joined Messages Tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-22
 *
 * Description:
 *     A message the person sent to a running sub-agent comes on its
 *     parent's stream. It splits the sub-agent's reply in the sub-agent's
 *     conversation and leaves the parent's alone. A sub-agent's
 *     conversation that runs a turn of its own shows that one.
 *
 * Dependencies:
 *     - node:test
 *
 * Usage:
 *     npx tsx --test src/utils/joinedMessages.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";

import type { ChatOutput } from "../api/chat.ts";
import { replyParts } from "./joinedMessages.ts";
import { LiveTurnRegistry } from "./liveTurns.ts";

const CHILD = "core.default.spawn-1";
const token = (t: string, agent_id: string): ChatOutput => ({ event: "token", data: { t, agent_id } });
const EU = { message_id: "m1", sender: "person", text: "Only the EU", attachments: [], sent_at: 5 };

function parentTurn(): LiveTurnRegistry {
  const turns = new LiveTurnRegistry();
  turns.start("parent");
  const events: ChatOutput[] = [
    { event: "task_created", data: { task_id: "t1" } },
    token("Splitting the work. ", "core.default"),
    { event: "reasoning_step", data: {
      agent_id: "core.default", action: "spawn_agents",
      spawn_children: [{ child_conversation_id: "child", agent_id: CHILD, title: "Prices" }],
    } },
    token("All prices. ", CHILD),
    { event: "steered", data: { ...EU, task_id: "t1", conversation_id: "child", not_applied: [] } },
    { event: "steer_taken", data: { conversation_id: "child", messages: [EU], agent_id: CHILD } },
    token("EU prices.", CHILD),
  ];
  for (const event of events) turns.applyChunk("parent", event);
  return turns;
}

test("a message to a running sub-agent is shown in the sub-agent's conversation only", () => {
  const turns = parentTurn();
  const child = turns.overlayFor("child");
  assert.ok(child);
  assert.deepEqual(replyParts(child).map((m) => [m.role, m.content]),
    [["assistant", "All prices. "], ["user", "Only the EU"], ["assistant", "EU prices."]]);
  assert.deepEqual(replyParts(child).map((m) => m.meta?.agentStreams?.[CHILD]?.contentText),
    ["All prices. ", undefined, "EU prices."]);
  const parent = turns.overlayFor("parent");
  assert.ok(parent);
  assert.deepEqual(replyParts(parent), [parent]);
});

test("what the parent agent told a sub-agent is marked as the agent's, not the person's", () => {
  const turns = parentTurn();
  const told = { ...EU, message_id: "m2", sender: "parent", text: "Prices are enough" };
  turns.applyChunk("parent", { event: "steer_taken", data: { conversation_id: "child", messages: [told], agent_id: CHILD } });
  const child = turns.overlayFor("child");
  assert.ok(child);
  assert.deepEqual(replyParts(child).filter((m) => m.role === "user").map((m) => [m.content, m.meta?.inbox?.fromAgent]),
    [["Only the EU", undefined], ["Prices are enough", true]]);
});

test("a finished sub-agent's follow-up is shown while its parent still works", () => {
  const turns = parentTurn();
  turns.start("child");
  turns.applyChunk("child", token("Follow-up", "core.subagent"));
  assert.equal(turns.overlayFor("child")?.content, "Follow-up");
});
