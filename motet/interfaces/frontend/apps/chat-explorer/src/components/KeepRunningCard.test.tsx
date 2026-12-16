/**
 * Motet - Chat Explorer - Keep running card tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-08
 *
 * Description:
 *     The card the agent's ask draws: the plain question, the workspace
 *     and what runs in it, one button per choice held to the
 *     organization's cap, and the cost line; never the word "bundle". Once
 *     kept running it reads its end and where to stop it, with no buttons.
 *     The end-of-job notice above the composer draws one line per ending.
 *
 * Dependencies:
 *     - node:test, react-dom/server: a static render, no browser
 *     - ./KeepRunningCard, ./KeepAwakeEndedNotice
 *
 * Usage:
 *     npx tsx --test src/components/KeepRunningCard.test.tsx
 */
import { test } from "node:test";
import assert from "node:assert/strict";
import { renderToStaticMarkup } from "react-dom/server";

import type { KeepAwakeOffer } from "@motet/client";
import { KeepRunningCard } from "./KeepRunningCard";
import { EndedLines } from "./KeepAwakeEndedNotice";

const OFFER: KeepAwakeOffer = {
  conversation_id: "c1", bundle_id: "acme.docs", skill_name: "pdf", workspace: "Skill pdf", running: ["train"],
  cap_seconds: 8 * 3600, choices: { "1h": 3600, "4h": 14400, "8h": 28800, until_finished: 28800 },
  message: "This job pauses when you're away. Keep this workspace running?",
  cost_note: "Only this workspace stays on while the rest of your organization sleeps.",
};

const draw = (offer: KeepAwakeOffer, keptUntil: number | null = null) =>
  renderToStaticMarkup(
    <KeepRunningCard offer={offer} darkMode={false} getHeaders={() => ({})} keptUntil={keptUntil}
                     now={new Date(2026, 10, 23, 12, 0)} />).replace(/&#x27;/g, "'");

/** The labelled buttons drawn. */
const buttons = (html: string) => [...html.matchAll(/<button[^>]*>(?:<[^>]+>)*([^<]*)/g)].map((m) => m[1]).filter(Boolean);

test("the card asks the question and offers each choice, with the cost line", () => {
  const html = draw(OFFER);
  assert.match(html, /This job pauses when you're away\. Keep this workspace running\?/);
  assert.match(html, /Skill pdf: train running/);
  assert.deepEqual(buttons(html), ["1 hour", "4 hours", "8 hours", "Until it finishes (at most 8 hours)"]);
  assert.match(html, /Only this workspace stays on/);
  assert.doesNotMatch(html.toLowerCase(), /bundle/);
});

test("each choice is held to the organization's cap", () => {
  assert.deepEqual(buttons(draw({ ...OFFER, cap_seconds: 2 * 3600 })),
    ["1 hour", "2 hours", "Until it finishes (at most 2 hours)"]);
});

test("once kept running it reads its end and where to stop it, with no buttons", () => {
  const html = draw(OFFER, new Date(2026, 10, 23, 16, 30).getTime() / 1000);
  assert.match(html, /Kept running until 4:30/);
  assert.match(html, /Workspace view/);
  assert.deepEqual(buttons(html), []);
});

test("the end-of-job notice draws one line per ending", () => {
  const at = new Date(2026, 10, 23, 15, 12).getTime() / 1000;
  const html = renderToStaticMarkup(
    <EndedLines now={new Date(2026, 10, 23, 19, 0)} onDismiss={() => undefined} ended={[
      { seat_id: "w1", bundle_id: "", skill_name: "", kind: "finished", ended_at: at, choice: "until_finished" },
      { seat_id: "w2", bundle_id: "acme", skill_name: "pdf", kind: "time_chosen", ended_at: at, choice: "4h" },
    ]} />).replace(/&#x27;/g, "'");
  assert.match(html, /Your job finished at 3:12.*PM\./);
  assert.match(html, /Skill pdf: Keep running ended at 3:12.*\(the time you chose\)/);
  assert.equal(renderToStaticMarkup(<EndedLines ended={[]} onDismiss={() => undefined} />), "");
});
