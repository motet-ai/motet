/**
 * Motet Client - Chat Turn Stream Tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-19
 *
 * Description:
 *     Unit tests for streamChatTurn: a dropped chat stream reattaches to
 *     the turn's task stream after the last frame id, a drop before any
 *     frame id replays from the start after a reset, a drop before the task
 *     id is a retryable network error, a gone task or exhausted attempts
 *     report stream_lost, an abort delivers nothing more, and a refused
 *     request is the API's error frame. followTaskTurn reads another task's
 *     stream from its start at once, reattaches after a drop, ends on a
 *     task's ``task_end`` too, and ends ``lost`` with no frame of its own.
 *     Run: npx tsx --test src/utils/chatStream.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import type { ChatOutput } from "../api/chat.ts";
import { REATTACH_DELAYS_MS, followTaskTurn, streamChatTurn, taskIdOf } from "./chatStream.ts";

type Call = { url: string; method: string; headers: Record<string, string> };

function sse(frames: string[]): string {
  return frames.join("");
}

function frame(event: string, data: unknown, id?: string): string {
  return `${id ? `id: ${id}\n` : ""}event: ${event}\ndata: ${JSON.stringify(data)}\n\n`;
}

/** A response whose body streams ``text`` and then either closes or errors. */
function streamResponse(text: string, opts: { status?: number; dropAfter?: boolean } = {}): Response {
  const encoder = new TextEncoder();
  // Erroring a stream discards its queue, so the text goes out on the first
  // pull and the drop (or close) happens on the next one.
  let sent = !text;
  const body = new ReadableStream<Uint8Array>({
    pull(controller) {
      if (!sent) {
        sent = true;
        controller.enqueue(encoder.encode(text));
        return;
      }
      if (opts.dropAfter) controller.error(new TypeError("network dropped"));
      else controller.close();
    },
  });
  return new Response(body, { status: opts.status ?? 200 });
}

function harness(responses: Array<Response | Error>) {
  const calls: Call[] = [];
  const events: ChatOutput[] = [];
  const resets: number[] = [];
  const sleeps: number[] = [];
  const fetchImpl = (async (url: string | URL | Request, init?: RequestInit) => {
    calls.push({
      url: String(url),
      method: String(init?.method || "GET"),
      headers: { ...((init?.headers as Record<string, string>) || {}) },
    });
    const next = responses.shift();
    if (!next) throw new TypeError("no response scripted");
    if (next instanceof Error) throw next;
    return next;
  }) as typeof fetch;
  const controller = new AbortController();
  const run = (extra: Partial<Parameters<typeof streamChatTurn>[0]> = {}) =>
    streamChatTurn({
      access: { headers: { Authorization: "Bearer t", "X-Role": "member" }, fetch: fetchImpl },
      body: { messages: [{ role: "user", content: "hi" }] },
      signal: controller.signal,
      onEvent: (evt) => events.push(evt),
      onReplayFromStart: () => resets.push(events.length),
      sleep: async (ms) => {
        sleeps.push(ms);
      },
      reattachDelaysMs: [10, 20],
      ...extra,
    });
  return { calls, events, resets, sleeps, controller, run };
}

test("taskIdOf: reads task_id from a frame's data", () => {
  assert.equal(taskIdOf({ event: "task_created", data: { task_id: " task-1 " } }), "task-1");
  assert.equal(taskIdOf({ event: "token", data: { t: "x" } }), "");
  assert.equal(taskIdOf({ event: "token", data: "raw" }), "");
});

test("a stream that reaches end is delivered once and not reattached", async () => {
  const h = harness([
    streamResponse(sse([frame("task_created", { task_id: "task-1" }), frame("token", { t: "Hi" }, "1-0"), frame("end", { content: "Hi" }, "2-0")])),
  ]);
  assert.equal(await h.run(), "ended");
  assert.deepEqual(h.events.map((e) => e.event), ["task_created", "token", "end"]);
  assert.equal(h.calls.length, 1);
  assert.equal(h.calls[0].method, "POST");
  assert.equal(h.calls[0].headers.Accept, "text/event-stream");
  assert.deepEqual(h.sleeps, []);
});

test("a drop after frames with ids reattaches after the last id and keeps rendering", async () => {
  const h = harness([
    streamResponse(sse([frame("task_created", { task_id: "task-1" }), frame("token", { t: "Hel" }, "1-0")]), { dropAfter: true }),
    streamResponse(sse([frame("token", { t: "lo" }, "2-0"), frame("end", { content: "Hello" }, "3-0")])),
  ]);
  const reattaches: unknown[] = [];
  assert.equal(await h.run({ onReattach: (info) => reattaches.push(info) }), "ended");
  assert.deepEqual(h.events.map((e) => e.event), ["task_created", "token", "token", "end"]);
  assert.equal(h.calls.length, 2);
  assert.equal(h.calls[1].url, "/api/v1/tasks/task-1/events");
  assert.equal(h.calls[1].method, "GET");
  assert.equal(h.calls[1].headers["Last-Event-ID"], "1-0");
  assert.equal(h.calls[1].headers.Authorization, "Bearer t");
  assert.equal(h.calls[1].headers["Content-Type"], undefined);
  assert.deepEqual(h.sleeps, [10]);
  assert.deepEqual(h.resets, []);
  assert.deepEqual(reattaches, [{ attempt: 1, taskId: "task-1", lastEntryId: "1-0" }]);
});

test("a stream that closes cleanly before a terminal frame reattaches too", async () => {
  const h = harness([
    streamResponse(sse([frame("task_created", { task_id: "task-1" }), frame("turn", { state: "THINKING" }, "1-0")])),
    streamResponse(sse([frame("end", { content: "" }, "2-0")])),
  ]);
  assert.equal(await h.run(), "ended");
  assert.equal(h.calls[1].headers["Last-Event-ID"], "1-0");
});

test("a drop before any frame id replays from the start after a reset", async () => {
  const h = harness([
    streamResponse(sse([frame("task_created", { task_id: "task-1" })]), { dropAfter: true }),
    streamResponse(sse([frame("token", { t: "Hi" }, "1-0"), frame("end", { content: "Hi" }, "2-0")])),
  ]);
  assert.equal(await h.run(), "ended");
  assert.equal(h.calls[1].headers["Last-Event-ID"], undefined);
  assert.deepEqual(h.resets, [1]);
  assert.deepEqual(h.events.map((e) => e.event), ["task_created", "token", "end"]);
});

test("a drop before the task id is a retryable network error, with no reattach", async () => {
  const h = harness([new TypeError("fetch failed")]);
  assert.equal(await h.run(), "ended");
  assert.equal(h.calls.length, 1);
  assert.deepEqual(h.events.map((e) => e.event), ["error"]);
  assert.equal(h.events[0].data.code, "network_error");
  assert.equal(h.events[0].data.retryable, true);
});

test("a refused request is the API's error frame", async () => {
  const h = harness([
    new Response(JSON.stringify({ code: "agent_not_found", message: "Agent 'x' was not found.", retryable: false }), {
      status: 404,
      headers: { "Content-Type": "application/json" },
    }),
  ]);
  assert.equal(await h.run(), "ended");
  assert.deepEqual(h.events.map((e) => e.event), ["error"]);
  assert.equal(h.events[0].data.code, "agent_not_found");
});

test("every reattach failing reports stream_lost, which is not retryable", async () => {
  const h = harness([
    streamResponse(sse([frame("task_created", { task_id: "task-1" }), frame("token", { t: "Hi" }, "1-0")]), { dropAfter: true }),
    new TypeError("still down"),
    new Response("", { status: 503 }),
  ]);
  assert.equal(await h.run(), "lost");
  assert.deepEqual(h.sleeps, [10, 20]);
  assert.equal(h.calls.length, 3);
  const last = h.events[h.events.length - 1];
  assert.equal(last.event, "error");
  assert.equal(last.data.code, "stream_lost");
  assert.equal(last.data.retryable, false);
  assert.equal(last.data.task_id, "task-1");
});

test("a task that is gone (404) is reported lost without more attempts", async () => {
  const h = harness([
    streamResponse(sse([frame("task_created", { task_id: "task-1" })]), { dropAfter: true }),
    new Response("", { status: 404 }),
  ]);
  assert.equal(await h.run(), "lost");
  assert.deepEqual(h.sleeps, [10]);
  assert.equal(h.calls.length, 2);
  assert.equal(h.events[h.events.length - 1].data.code, "stream_lost");
});

test("an abort during the wait delivers nothing more", async () => {
  const h = harness([
    streamResponse(sse([frame("task_created", { task_id: "task-1" })]), { dropAfter: true }),
  ]);
  const outcome = await h.run({
    sleep: async () => {
      h.controller.abort();
    },
  });
  assert.equal(outcome, "aborted");
  assert.equal(h.calls.length, 1);
  assert.deepEqual(h.events.map((e) => e.event), ["task_created"]);
});

test("the default schedule waits about a minute in all", () => {
  const total = REATTACH_DELAYS_MS.reduce((sum, ms) => sum + ms, 0);
  assert.ok(total >= 45_000 && total <= 90_000, String(total));
});

function followHarness(responses: Array<Response | Error>) {
  const h = harness(responses);
  const fetchImpl = (async (url: string | URL | Request, init?: RequestInit) => {
    h.calls.push({
      url: String(url),
      method: String(init?.method || "GET"),
      headers: { ...((init?.headers as Record<string, string>) || {}) },
    });
    const next = responses.shift();
    if (!next) throw new TypeError("no response scripted");
    if (next instanceof Error) throw next;
    return next;
  }) as typeof fetch;
  const follow = (taskId = "resume-1") =>
    followTaskTurn({
      access: { headers: { Authorization: "Bearer t", "Content-Type": "application/json" }, fetch: fetchImpl },
      taskId,
      signal: h.controller.signal,
      onEvent: (evt) => h.events.push(evt),
      onReplayFromStart: () => h.resets.push(h.events.length),
      sleep: async (ms) => {
        h.sleeps.push(ms);
      },
      reattachDelaysMs: [10, 20],
    });
  return { ...h, follow };
}

test("following a task reads its stream from the start at once, to its end", async () => {
  const h = followHarness([
    streamResponse(sse([frame("token", { t: "Saved" }, "1-0"), frame("end", { content: "Saved" }, "2-0")])),
  ]);
  assert.equal(await h.follow(), "ended");
  assert.deepEqual(h.events.map((e) => e.event), ["token", "end"]);
  assert.equal(h.calls.length, 1);
  assert.equal(h.calls[0].url, "/api/v1/tasks/resume-1/events");
  assert.equal(h.calls[0].method, "GET");
  assert.equal(h.calls[0].headers["Last-Event-ID"], undefined);
  assert.equal(h.calls[0].headers.Authorization, "Bearer t");
  assert.equal(h.calls[0].headers["Content-Type"], undefined);
  assert.deepEqual(h.sleeps, []);
  assert.deepEqual(h.resets, [0]);
});

test("a followed task's stream that drops reattaches after its last frame id", async () => {
  const h = followHarness([
    streamResponse(sse([frame("token", { t: "Sav" }, "1-0")]), { dropAfter: true }),
    streamResponse(sse([frame("token", { t: "ed" }, "2-0"), frame("suspended", { content: "" }, "3-0")])),
  ]);
  assert.equal(await h.follow(), "ended");
  assert.deepEqual(h.events.map((e) => e.event), ["token", "token", "suspended"]);
  assert.equal(h.calls[1].headers["Last-Event-ID"], "1-0");
  assert.deepEqual(h.sleeps, [10]);
});

test("a followed task that is not a turn ends on its task_end", async () => {
  const h = followHarness([streamResponse(sse([frame("task_end", { status: "completed" }, "1-0")]))]);
  assert.equal(await h.follow(), "ended");
});

test("a followed task that cannot be read ends lost with no frame of its own", async () => {
  const gone = followHarness([new Response("", { status: 404 })]);
  assert.equal(await gone.follow(), "lost");
  assert.equal(gone.calls.length, 1);
  assert.deepEqual(gone.events, []);

  const down = followHarness([new TypeError("offline"), new TypeError("offline"), new TypeError("offline")]);
  assert.equal(await down.follow(), "lost");
  assert.deepEqual(down.sleeps, [10, 20]);
  assert.deepEqual(down.events, []);

  assert.equal(await followHarness([]).follow(" "), "lost");
});
