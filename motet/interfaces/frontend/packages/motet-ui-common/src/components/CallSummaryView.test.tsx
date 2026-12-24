/**
 * Motet UI Common - Call Summary Render Tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-23
 *
 * Description:
 *     What an approval draws for a call: title, labelled lines, the screen's
 *     note and what "Details" holds, closed; and that a value with line
 *     breaks is drawn as a block under its name.
 *
 * Usage:
 *     npx tsx --test src/components/CallSummaryView.test.tsx
 */
import { test } from "node:test";
import assert from "node:assert/strict";
import { renderToStaticMarkup } from "react-dom/server";

import { CallSummaryView } from "./CallSummaryView";

const draw = (text: string) => renderToStaticMarkup(
  <CallSummaryView summary={{ title: "Run “send gmail message”", lines: [{ label: "body", text }] }}
    note={<em>changed</em>}>
    <code>raw arguments</code>
  </CallSummaryView>);

test("a call is drawn as its title, its lines, the note and closed Details", () => {
  const html = draw("Hello");
  assert.match(html, /Run “send gmail message”/);
  assert.match(html, /body: <\/span><span[^>]*><span[^>]*>Hello|body: <\/span>[^]*Hello/);
  assert.match(html, /<em>changed<\/em><details[^>]*><summary[^>]*>Details<\/summary><code>raw arguments<\/code>/);
  assert.doesNotMatch(html, /<details[^>]* open/);
  assert.doesNotMatch(html, /border-left/);
});

test("a value with line breaks is a block under its name", () => {
  assert.match(draw("Dear Dana,\nStops: never"), /body: <\/span><div style="[^"]*border-left[^"]*">[^]*Dear Dana,\nStops: never/);
});
