/**
 * Motet Client - Chat SSE Consumer Tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-07
 *
 * Description:
 *     Unit tests for parseSseBuffer and consumeChatSse: frame ids are kept,
 *     keepalive comments are not events, and a frame split across chunks
 *     is delivered once.
 *     Run: npx tsx --test src/utils/chatSse.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import type { SSEvent } from "../types/index.ts";
import { consumeChatSse, parseSseBuffer } from "./chatSse.ts";

test("parseSseBuffer: keeps the id line and parses JSON data", () => {
  const events = parseSseBuffer('id: 1700000000000-0\nevent: token\ndata: {"t": "Hi"}\n\n');
  assert.deepEqual(events, [{ event: "token", data: { t: "Hi" }, id: "1700000000000-0" }]);
});

test("parseSseBuffer: a frame without an id has no id key", () => {
  const events = parseSseBuffer('event: task_created\ndata: {"task_id": "task-1"}\n\n');
  assert.deepEqual(events, [{ event: "task_created", data: { task_id: "task-1" } }]);
  assert.equal("id" in events[0], false);
});

test("parseSseBuffer: a keepalive comment is not an event", () => {
  assert.deepEqual(parseSseBuffer(": keepalive\n\n"), []);
  assert.deepEqual(parseSseBuffer(": keepalive\n\nevent: end\ndata: {}\n\n"), [{ event: "end", data: {} }]);
});

function responseOf(chunks: string[]): Response {
  const encoder = new TextEncoder();
  const stream = new ReadableStream<Uint8Array>({
    start(controller) {
      for (const chunk of chunks) controller.enqueue(encoder.encode(chunk));
      controller.close();
    },
  });
  return new Response(stream);
}

test("consumeChatSse: a frame split across chunks arrives once, with its id", async () => {
  const seen: SSEvent[] = [];
  await consumeChatSse(
    responseOf(['id: 7-0\nevent: tok', 'en\ndata: {"t": "He', 'llo"}\n\nevent: end\ndata: {"content": "Hello"}']),
    (evt) => seen.push(evt),
  );
  assert.deepEqual(seen, [
    { event: "token", data: { t: "Hello" }, id: "7-0" },
    { event: "end", data: { content: "Hello" } },
  ]);
});
