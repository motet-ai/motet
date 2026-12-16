/**
 * Motet Client - Support Sharing API Client Tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-12
 *
 * Description:
 *     Which turns each scope shares, the files those turns used (each once),
 *     and that the share posts its body as JSON.
 *     Run: npx tsx --test src/api/support.test.ts
 */
import assert from "node:assert/strict";
import { afterEach, test } from "node:test";
import { sharableFiles, shareWithSupport, sharedTurns, type TurnPreview } from "./support.ts";

const turns: TurnPreview[] = [
  { turn_at: "t1", question: "Summarize", reply: "Here", files: [{ artifact_id: "f1", name: "inv.pdf" }] },
  { turn_at: "t2", question: "March?", reply: "Sorry", files: [{ artifact_id: "f1", name: "inv.pdf" }] },
  { turn_at: "t3", question: "Later", reply: "Later reply", files: [{ artifact_id: "f2", name: "notes.txt" }] },
];
const realFetch = globalThis.fetch;

afterEach(() => {
  globalThis.fetch = realFetch;
});

test("each scope shares the chosen turn, the turns up to it, or all", () => {
  assert.deepEqual(sharedTurns(turns, "t2", "turn").map((t) => t.turn_at), ["t2"]);
  assert.deepEqual(sharedTurns(turns, "t2", "upto").map((t) => t.turn_at), ["t1", "t2"]);
  assert.deepEqual(sharedTurns(turns, "t2", "all").map((t) => t.turn_at), ["t1", "t2", "t3"]);
  assert.deepEqual(sharedTurns(turns, "nope", "turn"), []);
});

test("the files are the ones the shared turns used, each once", () => {
  assert.deepEqual(sharableFiles(sharedTurns(turns, "t2", "upto")).map((f) => f.artifact_id), ["f1"]);
  assert.deepEqual(sharableFiles(turns).map((f) => f.artifact_id), ["f1", "f2"]);
});

test("sharing posts the choice as JSON", async () => {
  const calls: Array<{ url: string; init: RequestInit }> = [];
  globalThis.fetch = (async (url: string, init: RequestInit = {}) => {
    calls.push({ url, init });
    return new Response(JSON.stringify({ request_id: "r1", open: true }), {
      status: 200,
      headers: { "Content-Type": "application/json" },
    });
  }) as typeof fetch;
  const body = { conversation_id: "c1", turn_at: "t2", scope: "upto" as const, file_ids: ["f1"], message: "Help" };
  assert.equal((await shareWithSupport({ headers: { Authorization: "Bearer t" } }, body)).request_id, "r1");
  assert.equal(calls[0].url, "/api/v1/support/requests");
  assert.deepEqual(JSON.parse(String(calls[0].init.body)), body);
});
