/**
 * Motet Client - Chat Turn Runner Tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-19
 *
 * Description:
 *     A turn is sent as the runner's person, reduced into the registry (or
 *     handed to the caller's own receiver), and leaves the conversation
 *     idle when it ends. Stop cancels the task on the server, marks the
 *     reply stopped and closes the stream; a newer turn in a conversation
 *     replaces the one before it without touching the newer one's state.
 *     A followed task continues the reply it is given, and Stop cancels it.
 *     Run: npx tsx --test src/utils/chatTurns.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";

import type { ChatOutput } from "../api/chat.ts";
import { ChatTurns } from "./chatTurns.ts";
import { fakeChatApi as api, frame, settle } from "../../test-support/fakeChatApi.ts";

const hello = { conversation_id: "c1", messages: [{ role: "user" as const, content: "Hello" }] };

test("a turn is sent as the runner's person and reduced into the registry", async () => {
  const server = api();
  const turns = new ChatTurns({ access: { baseUrl: "https://motet.example", headers: { Authorization: "Bearer t" }, fetch: server.fetch } });
  let changes = 0;
  turns.liveTurns.subscribe(() => { changes += 1; });

  const done = turns.run(hello);
  await settle();
  assert.equal(turns.isRunning("c1"), true);
  assert.equal(turns.liveTurns.isActive("c1"), true);
  assert.equal(server.calls[0].url, "https://motet.example/api/v1/chat");
  assert.equal(server.calls[0].headers.Authorization, "Bearer t");
  assert.deepEqual(server.calls[0].body, { ...hello, stream: true });

  server.streams[0].write(frame("task_created", { task_id: "task-1" }) + frame("end", { content: "Hi there" }, "1-0"));
  server.streams[0].close();
  assert.equal(await done, "ended");
  assert.equal(turns.isRunning("c1"), false);
  assert.equal(turns.liveTurns.isActive("c1"), false);
  assert.equal(turns.liveTurns.get("c1")?.message.content, "Hi there");
  assert.ok(changes >= 3);
});

test("a turn must name its conversation", async () => {
  const turns = new ChatTurns({ access: { headers: {}, fetch: api().fetch } });
  await assert.rejects(turns.run({ messages: [{ role: "user", content: "Hello" }] }), /conversation_id/);
});

test("a caller's own receiver gets each event, tagged with its conversation, in place of the registry", async () => {
  const server = api();
  const turns = new ChatTurns({ access: { headers: {}, fetch: server.fetch } });
  const events: ChatOutput[] = [];
  const done = turns.run(hello, { deliver: (event) => events.push(event), access: { headers: { Authorization: "Bearer own" }, fetch: server.fetch } });
  await settle();
  assert.equal(server.calls[0].headers.Authorization, "Bearer own");
  server.streams[0].write(frame("task_created", { task_id: "task-1" }) + frame("end", { content: "Done" }, "1-0"));
  server.streams[0].close();
  await done;
  assert.deepEqual(events.map((event) => event.event), ["task_created", "end"]);
  assert.ok(events.every((event) => (event as { conversation_id?: string }).conversation_id === "c1"));
  assert.equal(turns.liveTurns.get("c1")?.message.content, "");
});

test("Stop cancels the task on the server, marks the reply stopped and closes the stream", async () => {
  const server = api();
  const turns = new ChatTurns({ access: { headers: { Authorization: "Bearer t" }, fetch: server.fetch } });
  const done = turns.run(hello);
  await settle();
  assert.equal(turns.stop("other"), false);
  server.streams[0].write(frame("task_created", { task_id: "task-1" }) + frame("token", { t: "Hi" }, "1-0"));
  await settle();

  assert.equal(turns.stop("c1"), true);
  assert.equal(await done, "aborted");
  const cancel = server.calls.find((call) => call.url.endsWith("/cancel"));
  assert.equal(cancel?.url, "/api/v1/tasks/task-1/cancel");
  assert.equal(cancel?.method, "POST");
  assert.equal(cancel?.headers.Authorization, "Bearer t");
  assert.deepEqual(cancel?.body, { reason: "user_stop" });
  assert.equal(turns.isRunning("c1"), false);
  assert.equal(turns.liveTurns.isActive("c1"), false);
  assert.equal(turns.stop("c1"), false);
});

test("a newer turn in a conversation replaces the one before it and keeps its own state", async () => {
  const server = api();
  const turns = new ChatTurns({ access: { headers: {}, fetch: server.fetch } });
  const first = turns.run(hello);
  await settle();
  const second = turns.run({ ...hello, messages: [{ role: "user", content: "Again" }] });
  assert.equal(await first, "aborted");
  await settle();
  // The first turn's end did not mark the second idle.
  assert.equal(turns.isRunning("c1"), true);
  assert.equal(turns.liveTurns.isActive("c1"), true);

  server.streams[1].write(frame("task_created", { task_id: "task-2" }) + frame("end", { content: "Second" }, "1-0"));
  server.streams[1].close();
  assert.equal(await second, "ended");
  assert.equal(turns.liveTurns.get("c1")?.message.content, "Second");
});

test("abort closes streams without stopping their turns", async () => {
  const server = api();
  const turns = new ChatTurns({ access: { headers: {}, fetch: server.fetch } });
  const one = turns.run(hello);
  const two = turns.run({ ...hello, conversation_id: "c2" });
  await settle();
  turns.abort("c1");
  assert.equal(await one, "aborted");
  assert.equal(turns.isRunning("c2"), true);
  turns.abort();
  assert.equal(await two, "aborted");
  assert.equal(server.calls.filter((call) => call.url.endsWith("/cancel")).length, 0);
});

test("a followed task's turn continues the reply it paused in, and Stop cancels it", async () => {
  const server = api();
  const turns = new ChatTurns({ access: { headers: { Authorization: "Bearer t" }, fetch: server.fetch } });
  const paused = { role: "assistant" as const, content: "I'll save it. ", status: "success" as const };
  const done = turns.follow("c1", "resume-1", { from: paused });
  await settle();
  assert.equal(server.calls[0].url, "/api/v1/tasks/resume-1/events");
  assert.equal(server.calls[0].method, "GET");
  assert.equal(turns.isRunning("c1"), true);
  assert.equal(turns.liveTurns.get("c1")?.message.content, "I'll save it. ");

  server.streams[0].write(frame("token", { t: "Saved." }, "1-0"));
  await settle();
  assert.equal(turns.liveTurns.get("c1")?.message.content, "I'll save it. Saved.");
  assert.equal(turns.liveTurns.isActive("c1"), true);

  assert.equal(turns.stop("c1"), true);
  assert.equal(await done, "aborted");
  assert.equal(server.calls.find((call) => call.url.endsWith("/cancel"))?.url, "/api/v1/tasks/resume-1/cancel");
  assert.equal(turns.liveTurns.isActive("c1"), false);
});

test("a followed task ends with its turn's end and leaves the conversation idle", async () => {
  const server = api();
  const turns = new ChatTurns({ access: { headers: {}, fetch: server.fetch } });
  const done = turns.follow("c1", "resume-1");
  await settle();
  server.streams[0].write(frame("end", { content: "Saved." }, "1-0"));
  server.streams[0].close();
  assert.equal(await done, "ended");
  assert.equal(turns.isRunning("c1"), false);
  assert.equal(turns.liveTurns.get("c1")?.message.content, "Saved.");
  await assert.rejects(turns.follow("", "resume-1"), /conversation/);
});
