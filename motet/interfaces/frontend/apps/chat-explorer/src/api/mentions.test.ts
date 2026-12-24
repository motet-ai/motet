/**
 * Motet - Chat Explorer - Mention helper tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-23
 */

import assert from "node:assert/strict";
import { test } from "node:test";

import { mentionQuery, mentionable, mentionsIn, mentionsLast, withMention } from "./mentions.ts";

const rows = [
  { key: "here", label: "This chat" },
  { key: "a", label: "Quarterly numbers" },
  { key: "b", label: "Quarterly plan" },
  { key: "child", label: "Quarterly helper", parent_conversation_id: "a" },
  { key: "off", label: "Quarterly secret", memory_extraction: false },
  { key: "new", label: "New Chat" },
];

test("an @ at the end of the text is being typed; an address or a finished word is not", () => {
  assert.equal(mentionQuery("ask @"), "");
  assert.equal(mentionQuery("ask @quar"), "quar");
  assert.equal(mentionQuery("@quar"), "quar");
  assert.equal(mentionQuery("mail sam@example"), null);
  assert.equal(mentionQuery("ask @quar "), null);
});

test("offers other top-level, remembered, titled chats that match", () => {
  assert.deepEqual(mentionable(rows, "here", "quarter").map((m) => m.id), ["a", "b"]);
  assert.deepEqual(mentionable(rows, "here", "plan").map((m) => m.id), ["b"]);
});

test("cuts a long title short", () => {
  const [found] = mentionable([{ key: "long", label: `Quarterly ${"x".repeat(60)}` }], "here", "quarter");
  assert.equal(found.title.length, 40);
  assert.ok(found.title.endsWith("…"));
});

test("picking one writes its title, and only titles still in the text are sent", () => {
  const text = withMention("ask @quar", "Quarterly numbers");
  assert.equal(text, "ask @Quarterly numbers ");
  const picked = [{ id: "a", title: "Quarterly numbers" }, { id: "b", title: "Quarterly plan" }];
  assert.deepEqual(mentionsIn(text, picked), ["a"]);
  assert.deepEqual(mentionsIn("never mind", picked), []);
});

test("lists titles that start with what was typed before ones that only hold it", () => {
  const rows = [{ key: "a", label: "Notes on the budget" }, { key: "b", label: "Budget 2027" }];
  assert.deepEqual(mentionable(rows, "here", "budget").map((m) => m.id), ["b", "a"]);
});

test("a chat that begins by naming another is titled by what was asked", () => {
  const titles = ["Boat notes", "Boat notes: the premium…", "Trip"];
  assert.equal(mentionsLast("@Boat notes: the premium… ask what it costs", titles),
    "ask what it costs (@Boat notes: the premium…)");
  assert.equal(mentionsLast("@Trip, @Boat notes compare them", titles), "compare them (@Trip, @Boat notes)");
  assert.equal(mentionsLast("what did @Trip decide?", titles), "what did @Trip decide?");
  assert.equal(mentionsLast("@Trip ", titles), "@Trip ");
  assert.equal(mentionsLast("@someone unknown hello", titles), "@someone unknown hello");
});
