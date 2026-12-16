/**
 * Motet Client - Workspaces API Client Tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-12
 *
 * Description:
 *     A reset posts the workspace it names, attaching puts the workspace's id
 *     on the chat's attachment, and Keep running posts and stops the
 *     workspace it names.
 *     Run: npx tsx --test src/api/workspaces.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import { attachWorkspace, keepRunning, resetWorkspace, stopKeepingRunning } from "./workspaces.ts";

test("a reset posts the bundle and skill it names", async () => {
  const seen: Array<{ url: string; init: RequestInit }> = [];
  const original = globalThis.fetch;
  globalThis.fetch = (async (url: string, init: RequestInit) => {
    seen.push({ url, init });
    return new Response(JSON.stringify({ reset: true }), { status: 200 });
  }) as typeof fetch;
  try {
    await resetWorkspace({ headers: { Authorization: "Bearer t" } }, "c 1", { bundle_id: "acme", skill_name: "pdf" });
  } finally {
    globalThis.fetch = original;
  }
  assert.equal(seen[0].url, "/api/v1/workspaces/conversations/c%201/reset");
  assert.equal(seen[0].init.method, "POST");
  assert.deepEqual(JSON.parse(String(seen[0].init.body)), { bundle_id: "acme", skill_name: "pdf" });
});

test("attaching puts the workspace on the chat's attachment", async () => {
  const seen: Array<{ url: string; init: RequestInit }> = [];
  const original = globalThis.fetch;
  globalThis.fetch = (async (url: string, init: RequestInit) => {
    seen.push({ url, init });
    return new Response(JSON.stringify({ conversation_id: "c 1", workspace_id: "ws_1" }), { status: 200 });
  }) as typeof fetch;
  try {
    await attachWorkspace({ headers: { Authorization: "Bearer t" } }, "c 1", "ws_1");
  } finally {
    globalThis.fetch = original;
  }
  assert.equal(seen[0].url, "/api/v1/workspaces/conversations/c%201/attachment");
  assert.equal(seen[0].init.method, "PUT");
  assert.deepEqual(JSON.parse(String(seen[0].init.body)), { workspace_id: "ws_1" });
});

test("keep running posts the workspace and the choice; stop deletes with the workspace in the query", async () => {
  const seen: Array<{ url: string; init: RequestInit }> = [];
  const original = globalThis.fetch;
  globalThis.fetch = (async (url: string, init: RequestInit) => {
    seen.push({ url, init });
    return new Response(JSON.stringify({ seat_id: "workspace_1", ends_at: 1, choice: "4h" }), { status: 200 });
  }) as typeof fetch;
  try {
    await keepRunning({ headers: {} }, "c1", { bundle_id: "", skill_name: "" }, "4h");
    await stopKeepingRunning({ headers: {} }, "c1", { bundle_id: "acme", skill_name: "pdf" });
  } finally {
    globalThis.fetch = original;
  }
  assert.equal(seen[0].url, "/api/v1/workspaces/conversations/c1/keep-awake");
  assert.equal(seen[0].init.method, "POST");
  assert.deepEqual(JSON.parse(String(seen[0].init.body)), { bundle_id: "", skill_name: "", choice: "4h" });
  assert.equal(seen[1].url, "/api/v1/workspaces/conversations/c1/keep-awake?bundle_id=acme&skill_name=pdf");
  assert.equal(seen[1].init.method, "DELETE");
});
