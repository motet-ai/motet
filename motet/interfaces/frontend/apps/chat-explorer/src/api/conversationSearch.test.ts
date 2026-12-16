/**
 * Motet - Chat Explorer - Conversation Search wording tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-08
 *
 * Description:
 *     How typing filters titles, how a result's day and passage read, and
 *     what a search's older-chats block offers.
 *     Run: npx tsx --test src/api/conversationSearch.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import { matchesTitle, olderSearchNote, plainPassage, resultDateText } from "./conversationSearch";

test("a title matches every word of the query, in any order, ignoring case and accents", () => {
  assert.equal(matchesTitle("Boat trip to Lisbon", "lisbon boat"), true);
  assert.equal(matchesTitle("Boat trip to Lisbon", "  "), true);
  assert.equal(matchesTitle("Café menu ideas", "cafe"), true);
  assert.equal(matchesTitle("Boat trip to Lisbon", "boat porto"), false);
});

test("a result's day reads relative to today, with the year only when it is not this one", () => {
  const now = new Date(2026, 10, 2, 15, 0);
  assert.equal(resultDateText("2026-11-02", now), "Today");
  assert.equal(resultDateText("2026-11-01", now), "Yesterday");
  assert.equal(resultDateText("2026-10-03", now, "en-GB"), "3 Oct");
  assert.equal(resultDateText("2025-10-03", now, "en-GB"), "3 Oct 2025");
  assert.equal(resultDateText("not a date", now), "not a date");
});

test("the older-chats link shows while there are shelved chats it has not searched", () => {
  assert.deepEqual(olderSearchNote(null), { offer: false, note: null });
  assert.deepEqual(olderSearchNote({ available: false, searched: false, refused: null }), { offer: false, note: null });
  assert.deepEqual(olderSearchNote({ available: true, searched: false, refused: null }), { offer: true, note: null });
  assert.deepEqual(olderSearchNote({ available: true, searched: true, refused: null, capped: false }), {
    offer: false,
    note: "Older chats searched too.",
  });
  assert.equal(olderSearchNote({ available: true, searched: true, refused: null, capped: true }).note,
    "Older chats searched too (their newest 20,000 messages).");
  const refused = olderSearchNote({ available: true, searched: false, refused: "person" });
  assert.equal(refused.offer, true);
  assert.match(refused.note ?? "", /Try again shortly/);
});

test("a passage loses markdown's marks", () => {
  assert.equal(plainPassage("17 × 23 = **391** (`17 × 20`)"), "17 × 23 = 391 (17 × 20)");
  assert.equal(plainPassage("The result of \\( 17 \\times 23 \\) is 391"), "The result of 17 \\times 23 is 391");
  assert.equal(plainPassage("## Plan\n- first\n2. second"), "Plan first second");
});
