/**
 * Motet - Chat Explorer - Thread Rows Tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-22
 *
 * Description:
 *     A reply a message joined is drawn as the reply so far, the person's
 *     bubble and the rest; the last part keeps the store row's id and
 *     status. A retry of a failed turn sends the message that joined it.
 *
 * Dependencies:
 *     - node:test
 *
 * Usage:
 *     npx tsx --test src/hooks/threadRows.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";

import { chatErrorOutput, networkError, reduceChatEvent, type ChatMessage, type ChatOutput } from "@motet/client";
import { inboxNote, threadRows } from "./threadRows";
import { planTurnRetry } from "./turnRetry";

const TABS = { message_id: "m1", sender: "person", text: "Use tabs", attachments: [], sent_at: 5 };

function reply(...events: ChatOutput[]): ChatMessage {
  return events.reduce<ChatMessage>((message, event) => reduceChatEvent(message, event).message,
    { role: "assistant", content: "", status: "loading", taskId: "t1" });
}

const token = (t: string): ChatOutput => ({ event: "token", data: { t, agent_id: "core.default" } });
const joined: ChatOutput = { event: "steered", data: { ...TABS, task_id: "t1", not_applied: [] } };
const read: ChatOutput = { event: "steer_taken", data: { messages: [TABS] } };

const drawn = (message: ChatMessage) => threadRows([
  { id: "u", message: { role: "user", content: "Hello" }, status: "success" },
  { id: "a", message, status: "updating" },
]).map(({ info, rowIndex }) => {
  const row = info as { id: string; message: ChatMessage; status: string };
  return [row.id, row.message.role, row.message.content, row.status, rowIndex];
});

test("a reply nothing joined is its store row", () => {
  const row = { id: "a", message: reply(token("Hi")), status: "updating" };
  assert.equal(threadRows([row])[0].info, row);
});

test("a message is under the reply until the agent reads it, then inside it", () => {
  const waiting = reply(token("Looking. "), joined);
  assert.deepEqual(drawn(waiting), [
    ["u", "user", "Hello", "success", 0], ["a", "assistant", "Looking. ", "updating", 1], ["a:m1", "user", "Use tabs", "success", 1],
  ]);
  const goesOn = reduceChatEvent(reduceChatEvent(waiting, read).message, token("Tabs.")).message;
  assert.deepEqual(drawn(goesOn), [
    ["u", "user", "Hello", "success", 0], ["a:0", "assistant", "Looking. ", "success", 1],
    ["a:m1", "user", "Use tabs", "success", 1], ["a", "assistant", "Tabs.", "updating", 1],
  ]);
  const parts = threadRows([{ id: "a", message: goesOn }]).map((row) => (row.info as { message: ChatMessage }).message);
  assert.equal(parts[0].meta?.agentStreams["core.default"].contentText, "Looking. ");
  assert.equal(parts[2].meta?.agentStreams["core.default"].contentText, "Tabs.");
});

test("a turn a queued message started opens with that message", () => {
  assert.deepEqual(drawn(reply(read, token("Tabs."))).slice(1).map((row) => row[2]), ["Use tabs", "Tabs."]);
});

test("what the thread says under a message", () => {
  const mark = { messageId: "m1", sentAt: 5, notApplied: [] };
  assert.equal(inboxNote(undefined), "");
  assert.equal(inboxNote({ ...mark, state: "read" }), "");
  assert.match(inboxNote({ ...mark, state: "waiting" }), /next step/);
  assert.match(inboxNote({ ...mark, state: "unanswered" }), /Not answered/);
  assert.match(inboxNote({ ...mark, state: "read", fromAgent: true }), /agent that started/);
});

test("retrying a failed turn sends the message that joined it, and keeps the reply before it", () => {
  const failed = reply(token("Looking. "), joined, read, chatErrorOutput(networkError()));
  const plan = planTurnRetry([
    { id: "u", message: { role: "user", content: "Hello" } }, { id: "a", message: failed, status: "error" },
  ]);
  assert.equal(plan?.request.messages[0].content, "Use tabs");
  assert.equal(plan?.keep.length, 2);
});
