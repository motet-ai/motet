/**
 * Motet Client - Previews client tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-12
 *
 * Description:
 *     How a preview's state is worded, that the list and the close reach
 *     their routes, and which launch addresses open a preview.
 *     Run: npx tsx --test src/api/previews.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import { closePreview, conversationPreviews, previewLaunch, previewStatus } from "./previews.ts";

test("a preview reads open, asleep or why it ended", () => {
  assert.equal(previewStatus({ state: "open", live: true, ended_because: "" }), "Open");
  assert.equal(previewStatus({ state: "open", live: false, ended_because: "" }), "Asleep");
  assert.equal(previewStatus({ state: "ended", live: false, ended_because: "it was closed" }), "Ended: it was closed");
  assert.equal(previewStatus({ state: "ended", live: false, ended_because: "" }), "Ended");
});

test("the list and the close reach their routes", async () => {
  const seen: Array<{ url: string; init: RequestInit }> = [];
  const original = globalThis.fetch;
  globalThis.fetch = (async (url: string, init: RequestInit) => {
    seen.push({ url, init });
    return new Response(JSON.stringify({ previews: [] }), { status: 200 });
  }) as typeof fetch;
  try {
    await conversationPreviews({ headers: { Authorization: "Bearer t" } }, "c 1");
    await closePreview({ headers: { Authorization: "Bearer t" } }, "abcd");
  } finally {
    globalThis.fetch = original;
  }
  assert.equal(seen[0].url, "/api/v1/previews?conversation_id=c%201");
  assert.equal(seen[1].url, "/api/v1/previews/abcd/close");
  assert.equal(seen[1].init.method, "POST");
});

test("a launch address names a preview id and a page from its root", () => {
  assert.deepEqual(previewLaunch("?open_preview=abcdefghijklmnop&path=%2Fapp%3Fx%3D1"), {
    previewId: "abcdefghijklmnop",
    path: "/app?x=1",
    wake: false,
  });
  assert.deepEqual(previewLaunch("?open_preview=abcdefghijklmnop&path=%2F%2Fevil.example&wake=1"), {
    previewId: "abcdefghijklmnop",
    path: "/",
    wake: true,
  });
  assert.equal(previewLaunch("?open_preview=../../x"), null);
  assert.equal(previewLaunch(""), null);
});
