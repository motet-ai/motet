/**
 * Motet - Chat Explorer - Surfaces tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-02
 *
 * Description:
 *     Which surfaces the conversation list offers for an agent, how each is
 *     named, where the list goes when the agent may not use the current one,
 *     and when the list shows the choice at all.
 *     Run: npx tsx --test src/utils/surfaces.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import { fallbackSurface, surfaceFilterShown, surfaceOptions } from "./surfaces";

const catalog = [
  { id: "demo_chat", display_name: "Chat Explorer" },
  { id: "cli", display_name: "" },
  { id: "openai_compat", display_name: "OpenAI-compatible API" },
];

test("an agent without an allow-list offers the whole catalog, by name", () => {
  assert.deepEqual(surfaceOptions(catalog, null, "demo_chat"), [
    { value: "demo_chat", label: "Chat Explorer" },
    { value: "cli", label: "cli" },
    { value: "openai_compat", label: "OpenAI-compatible API" },
  ]);
});

test("an allow-list narrows the choices, and the current surface stays listed", () => {
  assert.deepEqual(surfaceOptions(catalog, ["cli"], "openai_compat").map((o) => o.value), ["openai_compat", "cli"]);
  assert.deepEqual(surfaceOptions([], [], "").map((o) => o.value), ["demo_chat"]);
});

test("the choice shows with the setting on, or while the list is on another surface", () => {
  assert.equal(surfaceFilterShown(false, "demo_chat"), false);
  assert.equal(surfaceFilterShown(false, ""), false);
  assert.equal(surfaceFilterShown(true, "demo_chat"), true);
  assert.equal(surfaceFilterShown(false, "cli"), true);
});

test("a surface the agent may not use falls back to Chat Explorer's, else the first allowed", () => {
  assert.equal(fallbackSurface(catalog, null, "cli"), null);
  assert.equal(fallbackSurface(catalog, ["demo_chat", "cli"], "openai_compat"), "demo_chat");
  assert.equal(fallbackSurface(catalog, ["cli", "openai_compat"], "demo_chat"), "cli");
  assert.equal(fallbackSurface([], ["cli"], "demo_chat"), null);
  assert.equal(fallbackSurface(catalog, ["nowhere"], "demo_chat"), null);
});
