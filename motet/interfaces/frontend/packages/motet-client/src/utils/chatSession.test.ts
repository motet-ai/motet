/**
 * Motet Client - Chat Session Tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-12
 *
 * Description:
 *     A session shows the person's message at once and the reply as it
 *     grows, keeps the finished reply, sends only the new message with the
 *     turn's settings (or the transcript, when asked to), retries in place
 *     of a failed exchange, and reads a stored conversation. Its state object changes only when what it shows
 *     changes.
 *     Run: npx tsx --test src/utils/chatSession.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";

import { turnErrorOf } from "../api/chat.ts";
import { ChatSession } from "./chatSession.ts";
import { ChatTurns } from "./chatTurns.ts";
import { fakeChatApi, frame, settle } from "../../test-support/fakeChatApi.ts";

function session(options: Pick<ConstructorParameters<typeof ChatSession>[0], "request" | "sendTranscript"> = {}) {
  const server = fakeChatApi();
  const turns = new ChatTurns({ access: { headers: {}, fetch: server.fetch } });
  const chat = new ChatSession({ turns, conversationId: "c1", ...options });
  const states: Array<ReturnType<ChatSession["getState"]>> = [];
  chat.subscribe(() => states.push(chat.getState()));
  return { server, turns, chat, states };
}

test("the person's message shows at once, the reply grows, and the finished reply stays", async () => {
  const { server, turns, chat, states } = session({ request: () => ({ agent_id: "core.default", context: { mode: "no_tools" } }) });
  assert.deepEqual(chat.getState(), { messages: [], busy: false });

  const done = chat.send("  Hello  ");
  assert.equal(chat.getState().busy, true);
  assert.deepEqual(chat.getState().messages.map((m) => [m.role, m.content]), [["user", "Hello"], ["assistant", ""]]);
  await settle();
  assert.deepEqual(server.calls[0].body, {
    agent_id: "core.default", context: { mode: "no_tools" }, conversation_id: "c1",
    messages: [{ role: "user", content: "Hello" }], stream: true,
  });

  server.streams[0].write(frame("task_created", { task_id: "t1" }) + frame("token", { t: "Hi" }, "1-0"));
  await settle();
  assert.equal(chat.getState().messages[1].content, "Hi");
  assert.equal(chat.getState().busy, true);

  server.streams[0].write(frame("end", { content: "Hi" }, "2-0"));
  server.streams[0].close();
  assert.equal(await done, "ended");
  assert.deepEqual(chat.getState().messages.map((m) => [m.role, m.content]), [["user", "Hello"], ["assistant", "Hi"]]);
  assert.equal(chat.getState().busy, false);
  // The reply is the session's now: the registry holds nothing for the next turn to wipe.
  assert.equal(turns.liveTurns.get("c1"), null);
  assert.ok(states.length >= 3);
  assert.equal(chat.getState(), states[states.length - 1]);
});

test("nothing is sent for an empty message or while a turn runs", async () => {
  const { server, chat } = session();
  assert.equal(await chat.send("   "), null);
  const done = chat.send("One");
  assert.equal(await chat.send("Two"), null);
  await settle();
  assert.equal(server.calls.length, 1);
  server.streams[0].write(frame("end", { content: "Done" }, "1-0"));
  server.streams[0].close();
  await done;
});

test("only the new message goes with each turn; a retry sends the last one in place of the failed exchange", async () => {
  const { server, chat } = session();
  const first = chat.send("One");
  await settle();
  server.streams[0].write(frame("task_created", { task_id: "t1" }) + frame("error", { code: "unavailable", message: "Try again", retryable: true }, "1-0"));
  server.streams[0].close();
  await first;
  const failed = chat.getState().messages;
  assert.equal(failed.length, 2);
  assert.equal(turnErrorOf(failed[1])?.code, "unavailable");

  const again = chat.retry();
  await settle();
  assert.deepEqual(server.calls[1].body.messages, [{ role: "user", content: "One" }]);
  server.streams[1].write(frame("end", { content: "Worked" }, "1-0"));
  server.streams[1].close();
  await again;
  assert.deepEqual(chat.getState().messages.map((m) => [m.role, m.content]), [["user", "One"], ["assistant", "Worked"]]);

  const second = chat.send("Two");
  await settle();
  assert.deepEqual(server.calls[2].body.messages, [{ role: "user", content: "Two" }]);
  server.streams[2].write(frame("end", { content: "Yes" }, "1-0"));
  server.streams[2].close();
  await second;
  assert.equal(chat.getState().messages.length, 4);
});

test("sendTranscript sends what was said so far, without a reply that came back empty", async () => {
  const { server, chat } = session({ sendTranscript: true });
  const first = chat.send("One");
  await settle();
  assert.deepEqual(server.calls[0].body.messages, [{ role: "user", content: "One" }]);
  server.streams[0].write(frame("task_created", { task_id: "t1" }) + frame("end", { content: "First reply" }, "1-0"));
  server.streams[0].close();
  await first;

  const second = chat.send("Two");
  await settle();
  server.streams[1].write(frame("task_created", { task_id: "t2" }) + frame("error", { code: "unavailable", message: "Try again", retryable: true }, "1-0"));
  server.streams[1].close();
  await second;

  const third = chat.send("Three");
  await settle();
  assert.deepEqual(server.calls[2].body.messages, [
    { role: "user", content: "One" },
    { role: "assistant", content: "First reply" },
    { role: "user", content: "Two" },
    { role: "user", content: "Three" },
  ]);
  server.streams[2].write(frame("end", { content: "Third reply" }, "1-0"));
  server.streams[2].close();
  await third;
});

test("Stop keeps the text the reply had", async () => {
  const { server, chat } = session();
  const done = chat.send("Hello");
  await settle();
  server.streams[0].write(frame("task_created", { task_id: "t1" }) + frame("token", { t: "Half" }, "1-0"));
  await settle();
  chat.stop();
  assert.equal(await done, "aborted");
  const [, reply] = chat.getState().messages;
  assert.equal(reply.content, "Half");
  assert.equal(reply.meta?.stopped, true);
  assert.equal(chat.getState().busy, false);
  assert.ok(server.calls.some((call) => call.url === "/api/v1/tasks/t1/cancel"));
});

test("a session nobody watches leaves its reply for the conversation's next session", async () => {
  const server = fakeChatApi();
  const turns = new ChatTurns({ access: { headers: {}, fetch: server.fetch } });
  const gone = new ChatSession({ turns, conversationId: "c1" });
  const stop = gone.subscribe(() => undefined);
  const done = gone.send("Hello");
  await settle();
  stop();
  server.streams[0].write(frame("end", { content: "Still here" }, "1-0"));
  server.streams[0].close();
  await done;

  const next = new ChatSession({ turns, conversationId: "c1" });
  next.subscribe(() => undefined);
  assert.deepEqual(next.getState().messages.map((m) => m.content), ["Still here"]);
  const more = next.send("And then?");
  assert.deepEqual(next.getState().messages.map((m) => m.content), ["Still here", "And then?", ""]);
  await settle();
  server.streams[1].write(frame("end", { content: "More" }, "1-0"));
  server.streams[1].close();
  await more;
  assert.deepEqual(next.getState().messages.map((m) => m.content), ["Still here", "And then?", "More"]);
});

test("load reads the stored conversation; one the server has not seen stays empty", async () => {
  const answers = [
    new Response(JSON.stringify({
      conversation_id: "c1", counts: {}, parent_conversation_id: null,
      history: [{ role: "user", content: "Earlier" }, { role: "assistant", content: "Reply" }],
    }), { status: 200 }),
    new Response(JSON.stringify({ detail: "Conversation not found", code: "conversation_not_found", retryable: false }), { status: 404 }),
  ];
  const urls: string[] = [];
  const send = (async (url: string) => { urls.push(url); return answers.shift() as Response; }) as typeof fetch;
  const turns = new ChatTurns({ access: { baseUrl: "https://motet.example", headers: {}, fetch: send } });

  const known = new ChatSession({ turns, conversationId: "c1" });
  await known.load();
  assert.match(urls[0], /^https:\/\/motet\.example\/api\/v1\/conversations\/c1/);
  assert.deepEqual(known.getState().messages.map((m) => [m.role, m.content, m.status]), [["user", "Earlier", "success"], ["assistant", "Reply", "success"]]);

  const fresh = new ChatSession({ turns, conversationId: "c2" });
  await fresh.load();
  assert.deepEqual(fresh.getState().messages, []);
});

test("a session must name its conversation", () => {
  const turns = new ChatTurns({ access: { headers: {} } });
  assert.throws(() => new ChatSession({ turns, conversationId: " " }), /conversation/);
});
