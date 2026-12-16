/**
 * Motet - Ops Dashboard - Workspaces kept running render tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-23
 *
 * Description:
 *     What Seats draws for an organization's workspaces kept running: one
 *     row each with who (by name), the chat and its workspace in the
 *     admin's words (never its package), until when with the choice, since
 *     when, and one Stop; with none, one quiet line and no table.
 *
 * Usage:
 *     npx tsx --test src/pages/seats/KeptRunningTable.test.tsx
 *
 * Notes:
 *     - Rendered with react-dom/server: what is drawn first, with no
 *       clicks and no requests.
 */
import { test } from "node:test";
import assert from "node:assert/strict";
import { renderToStaticMarkup } from "react-dom/server";

import type { KeptRunning } from "../../api/keptRunningRules";
import { KeptRunningTable } from "./KeptRunningTable";

const NOW = new Date(2026, 10, 23, 12, 0);
const at = (h: number, m: number) => new Date(2026, 10, 23, h, m).getTime() / 1000;

const ROW: KeptRunning = {
  seat_id: "workspace_72e83b45c66f", conversation_id: "conv-0123456789abcdef", bundle_id: "acme.docs",
  skill_name: "pdf", approved_by: "ada", approved_at: at(11, 5), ends_at: at(16, 30), choice: "4h",
  holds_sign_in: true,
};

const draw = (kept: KeptRunning[]) =>
  renderToStaticMarkup(
    <KeptRunningTable kept={kept} principals={{ ada: { display_name: "Ada Lovelace", email: "ada@acme.test" } }}
                      loading={false} stopping={null} onStop={() => undefined} now={NOW} />,
  ).replace(/&#x27;/g, "'");

test("each workspace kept running is one row: who, the chat and workspace, until and since when, Stop", () => {
  const html = draw([ROW, { ...ROW, seat_id: "workspace_2", skill_name: "", bundle_id: "", choice: "until_finished" }]);
  for (const header of ["Who", "Chat", "Until", "Started"]) assert.match(html, new RegExp(`>${header}<`), header);
  assert.match(html, /Ada Lovelace/);
  assert.match(html, /conv-0123456…/);
  assert.match(html, /Skill pdf/);
  assert.match(html, /The agent's own code/);
  assert.match(html, /4:30.*PM.*\(4 hours\)/);
  assert.match(html, /\(Until it finishes\)/);
  assert.match(html, /11:05/);
  assert.equal([...html.matchAll(/<span>Stop<\/span>/g)].length, 2);
  assert.doesNotMatch(html.replace(/acme\.docs/g, ""), /bundle/i);
});

test("with none kept running it is one quiet line and no table", () => {
  const html = draw([]);
  assert.match(html, /^<span[^>]*>None now\./);
  assert.doesNotMatch(html, /<table/);
});
