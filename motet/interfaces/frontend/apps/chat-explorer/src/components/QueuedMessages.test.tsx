/**
 * Motet - Chat Explorer - Queued Messages Tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-21
 *
 * Description:
 *     The list draws the waiting messages in order with their three
 *     actions, and nothing when none wait. A held queue says why.
 *
 * Dependencies:
 *     - node:test, react-dom/server: a static render, no browser
 *
 * Usage:
 *     npx tsx --test src/components/QueuedMessages.test.tsx
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import { renderToStaticMarkup } from "react-dom/server";

import type { ConversationQueue } from "@motet/client";
import { QueuedMessages, queueHeading } from "./QueuedMessages";

const queue = (held: ConversationQueue["held"], ...texts: string[]): ConversationQueue => ({
  held, messages: texts.map((text, i) => ({ message_id: `q${i}`, text, attachments: [], sent_at: 1, place: i + 1 })),
});
const nothing = async () => undefined;
const draw = (value: ConversationQueue) =>
  renderToStaticMarkup(<QueuedMessages queue={value} onSendNow={nothing} onEdit={nothing} onDelete={nothing} />);

test("nothing is drawn while nothing waits", () => {
  assert.equal(draw(queue(null)), "");
});

test("each waiting message has its text and its three actions, in order", () => {
  const html = draw(queue(null, "First", "Second"));
  assert.ok(html.indexOf("First") < html.indexOf("Second"));
  for (const label of ["Send queued message 1 now", "Edit queued message 2", "Delete queued message 2"]) {
    assert.ok(html.includes(`aria-label="${label}"`), label);
  }
  assert.match(html, /2 messages queued/);
  assert.doesNotMatch(html, /on hold/);
});

test("a held queue says why and how to go on", () => {
  assert.equal(queueHeading(queue("stopped", "One")), "1 message queued, on hold: you stopped the turn before");
  assert.match(draw(queue("limit", "One")), /stopped at its limit\. Send one to go on\./);
});
