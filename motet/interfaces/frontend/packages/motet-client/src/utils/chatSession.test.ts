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

function session(options: Pick<ConstructorParameters<typeof ChatSession>[0], "request" | "sendTranscript"> = {}, answer?: Parameters<typeof fakeChatApi>[0]) {
  const server = fakeChatApi(answer);
  const turns = new ChatTurns({ access: { headers: {}, fetch: server.fetch } });
  const chat = new ChatSession({ turns, conversationId: "c1", ...options });
  const states: Array<ReturnType<ChatSession["getState"]>> = [];
  chat.subscribe(() => states.push(chat.getState()));
  return { server, turns, chat, states };
}

test("the person's message shows at once, the reply grows, and the finished reply stays", async () => {
  const { server, turns, chat, states } = session({ request: () => ({ agent_id: "core.default", context: { mode: "no_tools" } }) });
  assert.deepEqual(chat.getState(), {
    messages: [], busy: false, queue: { held: null, messages: [] }, sendError: null, startedFrom: null, started: [],
  });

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

test("nothing is sent for an empty message", async () => {
  const { server, chat } = session();
  assert.equal(await chat.send("   "), null);
  assert.equal(await chat.enqueue(""), null);
  assert.equal(server.calls.length, 0);
});

const said = (chat: ChatSession) => chat.getState().messages.map((m) => [m.role, m.content]);
const inbox = (chat: ChatSession, content: string) => chat.getState().messages.find((m) => m.content === content)?.meta?.inbox;

test("a message sent while a turn runs joins it, and the reply goes on after it", async () => {
  const { server, chat } = session();
  const done = chat.send("One");
  await settle();
  server.streams[0].write(frame("task_created", { task_id: "t1" }) + frame("token", { t: "Looking. " }, "1-0"));
  await settle();

  const joining = chat.send("Use tabs");
  await settle();
  assert.deepEqual(server.calls[1].body.messages, [{ role: "user", content: "Use tabs" }]);
  assert.equal("if_running" in server.calls[1].body, false);
  const steered = { task_id: "t1", message_id: "m1", sender: "person", text: "Use tabs", attachments: [], sent_at: 5, not_applied: ["model_name"] };
  server.streams[1].write(frame("steered", steered));
  server.streams[0].write(frame("steered", steered, "2-0"));
  assert.equal(await joining, "joined");
  await settle();
  assert.deepEqual(said(chat), [["user", "One"], ["assistant", "Looking. "], ["user", "Use tabs"]]);
  assert.deepEqual(inbox(chat, "Use tabs"), { messageId: "m1", sentAt: 5, state: "waiting", notApplied: ["model_name"] });

  server.streams[0].write(frame("steer_taken", { messages: [steered] }, "3-0") + frame("token", { t: "Tabs it is." }, "4-0"));
  await settle();
  assert.deepEqual(said(chat), [["user", "One"], ["assistant", "Looking. "], ["user", "Use tabs"], ["assistant", "Tabs it is."]]);
  assert.equal(inbox(chat, "Use tabs")?.state, "read");
  server.streams[0].write(frame("end", { content: "Tabs it is." }, "5-0"));
  server.streams[0].close();
  assert.equal(await done, "ended");
  assert.equal(chat.getState().busy, false);
  assert.equal(chat.getState().messages.length, 4);
});

test("a message the turn did not read starts the next turn, which the session follows", async () => {
  const { server, chat } = session();
  const done = chat.send("One");
  await settle();
  const late = { message_id: "m1", sender: "person", text: "Two", attachments: [], sent_at: 5 };
  server.streams[0].write(
    frame("task_created", { task_id: "t1" }) + frame("token", { t: "First" }, "1-0") +
    frame("steered", { ...late, task_id: "t1", not_applied: [] }, "2-0") + frame("end", { content: "First", next_task_id: "t2" }, "3-0"));
  server.streams[0].close();
  await settle();
  assert.deepEqual(said(chat), [["user", "One"], ["assistant", "First"], ["assistant", ""]]);
  assert.equal(chat.getState().busy, true);
  assert.equal(server.calls[1].url, "/api/v1/tasks/t2/events");

  server.streams[1].write(frame("steer_taken", { messages: [late] }, "1-0") + frame("token", { t: "Second" }, "2-0"));
  await settle();
  assert.deepEqual(said(chat), [["user", "One"], ["assistant", "First"], ["user", "Two"], ["assistant", "Second"]]);
  server.streams[1].write(frame("end", { content: "Second" }, "3-0"));
  server.streams[1].close();
  assert.equal(await done, "ended");
  assert.equal(chat.getState().busy, false);
});

test("a message that finds the turn just ended starts one, shown after the reply", async () => {
  const { server, chat } = session();
  const done = chat.send("One");
  await settle();
  server.streams[0].write(frame("task_created", { task_id: "t1" }) + frame("token", { t: "First" }, "1-0"));
  await settle();
  const second = chat.send("Two");
  await settle();
  server.streams[1].write(frame("task_created", { task_id: "t2" }));
  assert.equal(await second, "joined");
  server.streams[0].write(frame("end", { content: "First" }, "2-0"));
  server.streams[0].close();
  await settle();
  assert.equal(server.calls[2].url, "/api/v1/tasks/t2/events");
  server.streams[2].write(frame("end", { content: "Second" }, "1-0"));
  server.streams[2].close();
  assert.equal(await done, "ended");
  assert.deepEqual(said(chat), [["user", "One"], ["assistant", "First"], ["user", "Two"], ["assistant", "Second"]]);
});

test("a message refused while a turn runs says why and leaves the turn alone", async () => {
  let refuse = false;
  const { server, chat } = session({}, () => refuse
    ? Response.json({ detail: "Another agent is working in this conversation.", code: "turn_running", retryable: false }, { status: 409 }) : undefined);
  const done = chat.send("One");
  await settle();
  refuse = true;
  assert.equal(await chat.send("Two"), null);
  assert.equal(chat.getState().sendError?.code, "turn_running");
  assert.equal(chat.getState().busy, true);
  refuse = false;
  server.streams[0].write(frame("task_created", { task_id: "t1" }) + frame("end", { content: "Done" }, "1-0"));
  server.streams[0].close();
  assert.equal(await done, "ended");
});

test("a queued message is listed, changed and taken off while it waits", async () => {
  let texts = ["Later"];
  const queue = () => ({ held: null, messages: texts.map((text, i) => ({ message_id: `q${i}`, text, attachments: [], sent_at: 1, place: i + 1 })) });
  const { server, chat } = session({}, (call) => {
    if (call.body?.if_running === "queue") return Response.json({ status: "queued", message_id: "q0", place: 1 }, { status: 202 });
    if (call.method === "PUT") { texts = [call.body.text]; return Response.json(queue()); }
    if (call.method === "DELETE") { texts = []; return Response.json(queue()); }
    if (call.url.startsWith("/api/v1/conversations/")) return Response.json({ history: [], queue: queue() });
    return undefined;
  });
  const done = chat.send("One");
  await settle();
  assert.equal(await chat.enqueue("Later"), "queued");
  assert.deepEqual(chat.getState().queue.messages.map((m) => m.text), ["Later"]);
  await chat.editQueued("q0", "Much later");
  assert.deepEqual(chat.getState().queue.messages.map((m) => m.text), ["Much later"]);
  await chat.removeQueued("q0");
  assert.deepEqual(chat.getState().queue.messages, []);
  server.streams[0].write(frame("task_created", { task_id: "t1" }) + frame("end", { content: "Done" }, "1-0"));
  server.streams[0].close();
  await done;
  assert.deepEqual(said(chat), [["user", "One"], ["assistant", "Done"]]);
});

test("a held queue's message sent now is followed", async () => {
  const { server, chat } = session({}, (call) => {
    if (call.url.endsWith("/queue/q0/send")) return Response.json({ message_id: "q0", outcome: "started", task_id: "t9" });
    if (call.url.startsWith("/api/v1/conversations/")) return Response.json({ history: [], queue: { held: null, messages: [] } });
    return undefined;
  });
  const sent = chat.sendQueued("q0");
  await settle();
  server.streams[0].write(
    frame("steer_taken", { messages: [{ message_id: "q0", sender: "person", text: "Later", attachments: [], sent_at: 1 }] }, "1-0") +
    frame("end", { content: "Now" }, "2-0"));
  server.streams[0].close();
  await sent;
  assert.deepEqual(said(chat), [["user", "Later"], ["assistant", "Now"]]);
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

test("a resumed turn continues the reply it paused in, and a lost one keeps what was there", async () => {
  const history = [{ role: "user", content: "Schedule it" }, { role: "assistant", content: "I will." }];
  const { server, chat } = session({}, (call) => (call.method === "GET" && call.url.includes("/conversations/")
    ? new Response(JSON.stringify({
      conversation_id: "c1", counts: {}, parent_conversation_id: null, history,
      started_from: { conversation_id: "c0", title: "Planning" }, started: [{ offer_id: "o1", conversation_id: "c2" }],
    }), { status: 200 })
    : call.url.includes("/gone/") ? new Response("{}", { status: 404 }) : undefined));
  await chat.load();
  assert.equal(chat.getState().startedFrom?.title, "Planning");
  assert.deepEqual(chat.getState().started.map((made) => made.offer_id), ["o1"]);

  const done = chat.followResumed("t9");
  assert.equal(chat.getState().busy, true);
  await settle();
  assert.equal(server.calls[server.calls.length - 1].url, "/api/v1/tasks/t9/events");
  server.streams[0].write(frame("token", { t: "Scheduled." }, "1-0") + frame("end", {}, "2-0"));
  server.streams[0].close();
  assert.equal(await done, true);
  assert.deepEqual(chat.getState().messages.map((m) => [m.role, m.content]),
    [["user", "Schedule it"], ["assistant", "I will.\n\nScheduled."]]);

  assert.equal(await chat.followResumed("gone"), false);
  assert.match(chat.getState().messages.map((m) => m.content).join(" "), /Scheduled\./);
  assert.equal(chat.getState().messages.length, 2);
  assert.equal(await chat.followResumed(""), false);
});

test("a session must name its conversation", () => {
  const turns = new ChatTurns({ access: { headers: {} } });
  assert.throws(() => new ChatSession({ turns, conversationId: " " }), /conversation/);
});
