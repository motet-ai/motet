/**
 * Motet - Chat Explorer - Keep running control tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-08
 *
 * Description:
 *     What a Workspace view row draws for its keep-awake: the quiet line and
 *     Stop while it is kept running, Keep running while a program runs and
 *     the organization allows it, and nothing otherwise.
 *
 * Dependencies:
 *     - node:test, react-dom/server: a static render, no browser
 *     - ./KeepRunningControl
 *
 * Usage:
 *     npx tsx --test src/components/KeepRunningControl.test.tsx
 *
 * Notes:
 *     - A static render shows the button that opens the menu, not the menu's choices; those are
 *       ``keepRunningChoices``, tested in ``../api/workspaces.test.ts``.
 */
import { test } from "node:test";
import assert from "node:assert/strict";
import { renderToStaticMarkup } from "react-dom/server";

import type { KeepAwakeSetting } from "@motet/client";
import { KeepRunningControl } from "./KeepRunningControl";

const allowed: KeepAwakeSetting = { allowed: true, cap_seconds: 8 * 3600, choices: {} };

const draw = (workspace: { state: string; running: string[]; kept_awake_until?: number | null },
              setting: KeepAwakeSetting | null = allowed, now = new Date(2026, 10, 23, 12, 0)) =>
  renderToStaticMarkup(
    <KeepRunningControl workspace={workspace} setting={setting} busy={false} disabled={false}
                        onKeep={() => undefined} onStop={() => undefined} now={now} />);

/** The labelled buttons drawn. */
const buttons = (html: string) => [...html.matchAll(/<button[^>]*>(?:<[^>]+>)*([^<]*)/g)].map((m) => m[1]).filter(Boolean);

test("a running workspace with a program offers one real Keep running button", () => {
  const html = draw({ state: "running", running: ["train"] });
  assert.deepEqual(buttons(html), ["Keep running"]);
  assert.doesNotMatch(html, /Kept running/);
});

test("a workspace kept running shows one quiet line with its end, and Stop", () => {
  const until = new Date(2026, 10, 23, 16, 30).getTime() / 1000;
  const html = draw({ state: "running", running: ["train"], kept_awake_until: until });
  assert.match(html, /Kept running until 4:30/);
  assert.doesNotMatch(html, / on /);
  assert.deepEqual(buttons(html), ["Stop"]);
});

test("a workspace kept running into tomorrow names the day", () => {
  const until = new Date(2026, 10, 24, 2, 0).getTime() / 1000;
  assert.match(draw({ state: "running", running: ["train"], kept_awake_until: until }), /Kept running until 2:00.* on /);
});

test("nothing is offered with no program running, a parked workspace, or the organization's setting off", () => {
  assert.equal(draw({ state: "running", running: [] }), "");
  assert.equal(draw({ state: "hibernated", running: ["train"] }), "");
  assert.equal(draw({ state: "running", running: ["train"] }, { ...allowed, allowed: false }), "");
  assert.equal(draw({ state: "running", running: ["train"] }, null), "");
});
