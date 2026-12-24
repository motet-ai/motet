/**
 * Motet - Chat Explorer - New chat card tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-22
 *
 * Description:
 *     The card the agent's offer of a new chat draws: discuss shows the whole
 *     brief and one button; do shows it in an editable box with Start; a used
 *     card is a link to its chat, or says it was deleted.
 *
 * Dependencies:
 *     - node:test, react-dom/server: a static render, no browser
 *     - ./NewChatCard
 *
 * Usage:
 *     npx tsx --test src/components/NewChatCard.test.tsx
 */
import { test } from "node:test";
import assert from "node:assert/strict";
import { renderToStaticMarkup } from "react-dom/server";

import type { ConversationOffer, ConversationStartedChat } from "@motet/client";
import { NewChatCard } from "./NewChatCard";

const OFFER: ConversationOffer = {
  offer_id: "o1", title: "Boat insurance", brief: "Goal: insure the blue boat.", mode: "discuss",
};

const draw = (offer: ConversationOffer, made: ConversationStartedChat | null = null) =>
  renderToStaticMarkup(
    <NewChatCard offer={offer} darkMode={false} made={made} onStart={async () => undefined}
                 onOpen={() => undefined} />);

const buttons = (html: string) => [...html.matchAll(/<button[^>]*>(?:<[^>]+>)*([^<]*)/g)].map((m) => m[1]).filter(Boolean);

test("discuss shows the title, the brief and one button, and runs nothing", () => {
  const html = draw(OFFER);
  assert.match(html, /Discuss this in a new chat: (<!-- -->)?Boat insurance/);
  assert.match(html, /Goal: insure the blue boat\./);
  assert.match(html, /Nothing runs until you write there/);
  assert.doesNotMatch(html, /<textarea/);
  assert.deepEqual(buttons(html), ["Open new chat"]);
});

test("do shows the brief to read and change, with Start", () => {
  const html = draw({ ...OFFER, mode: "do" });
  assert.match(html, /<textarea[^>]*aria-label="Brief"[^>]*>Goal: insure the blue boat\.<\/textarea>/);
  assert.deepEqual(buttons(html), ["Start"]);
});

test("a used card links to its chat, or says it was deleted", () => {
  const made = { offer_id: "o1", conversation_id: "chat-1", exists: true };
  assert.match(draw(OFFER, made), /Opened in a new chat: /);
  assert.deepEqual(buttons(draw(OFFER, made)), ["Boat insurance"]);
  const gone = draw(OFFER, { ...made, exists: false });
  assert.match(gone, /has been deleted/);
  assert.deepEqual(buttons(gone), []);
});
