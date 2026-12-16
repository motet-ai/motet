/**
 * Motet - Chat Explorer - Conversation tree tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-02
 *
 * Description:
 *     Sub-agent chats sit under the chat that started them: the rows the
 *     list shows collapsed, expanded and while searching titles, and the
 *     path above a chat.
 *     Run: npx tsx --test src/utils/conversationTree.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import { ancestorsOf, nestConversations } from "./conversationTree";

// Newest first, as the list comes: the parent's sub-agent chats are newer than it.
const list = [
  { key: "child-b", timestamp: 40, parent_conversation_id: "parent", label: "fetch bbc" },
  { key: "child-a", timestamp: 30, parent_conversation_id: "parent", label: "fetch cnn" },
  { key: "solo", timestamp: 20, parent_conversation_id: null, label: "prime numbers" },
  { key: "parent", timestamp: 10, label: "browse two sites" },
  { key: "grandchild", timestamp: 50, parent_conversation_id: "child-a", label: "read headline" },
  { key: "orphan", timestamp: 5, parent_conversation_id: "deleted", label: "left behind" },
];

const view = (rows: ReturnType<typeof nestConversations<(typeof list)[number]>>) =>
  rows.map((r) => `${"  ".repeat(r.depth)}${r.conversation.key}${r.childCount ? ` (${r.childCount}${r.expanded ? " open" : ""})` : ""}`);

test("collapsed, the list shows top-level chats in its own order, an orphan among them", () => {
  assert.deepEqual(view(nestConversations(list, { expanded: new Set() })), ["solo", "parent (2)", "orphan"]);
});

test("an expanded parent shows its sub-agent chats under it, oldest first", () => {
  assert.deepEqual(view(nestConversations(list, { expanded: new Set(["parent"]) })), [
    "solo",
    "parent (2 open)",
    "  child-a (1)",
    "  child-b",
    "orphan",
  ]);
  assert.deepEqual(view(nestConversations(list, { expanded: new Set(["parent", "child-a"]) })).slice(1, 4), [
    "parent (2 open)",
    "  child-a (1 open)",
    "    grandchild",
  ]);
});

test("searching shows a match with the chats above it opened, and nothing else", () => {
  const match = (c: { label: string }) => c.label.includes("headline");
  assert.deepEqual(view(nestConversations(list, { expanded: new Set(), match })), [
    "parent (2 open)",
    "  child-a (1 open)",
    "    grandchild",
  ]);
  const parentOnly = (c: { label: string }) => c.label.includes("browse");
  assert.deepEqual(view(nestConversations(list, { expanded: new Set(), match: parentOnly })), ["parent (2)"]);
});

test("the path above a chat is its parent, then that chat's parent", () => {
  assert.deepEqual(ancestorsOf(list, "grandchild"), ["child-a", "parent"]);
  assert.deepEqual(ancestorsOf(list, "solo"), []);
  assert.deepEqual(ancestorsOf(list, "orphan"), []);
  assert.deepEqual(ancestorsOf(list, "unknown"), []);
});

test("a loop of parent links hides no chat and shows each once", () => {
  const loop = [
    { key: "x", parent_conversation_id: "y" },
    { key: "y", parent_conversation_id: "x" },
    { key: "z" },
  ];
  assert.deepEqual(nestConversations(loop, { expanded: new Set() }).map((r) => r.conversation.key), ["x", "y", "z"]);
  const open = nestConversations(loop, { expanded: new Set(["x", "y"]) });
  assert.deepEqual(open.map((r) => r.conversation.key).sort(), ["x", "y", "z"]);
  assert.deepEqual(ancestorsOf(loop, "x"), ["y", "x"]);
});
