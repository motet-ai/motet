/**
 * Motet Client - A Server's Question to the Person, Tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-12
 *
 * Description:
 *     The question card's rules: the fields a question asks for, what the
 *     card starts from, what is sent and what stops it being sent, and the
 *     request an answer or a decline makes.
 *
 * Dependencies:
 *     - node:test, node:assert
 *
 * Usage:
 *     npx tsx --test src/api/serverQuestions.test.ts
 */

import assert from "node:assert/strict";
import { test } from "node:test";

import type { ServerQuestion } from "../types/index.ts";

import { answerContent, answerProblem, answerQuestion, questionFields, startingAnswer } from "./serverQuestions.ts";

const QUESTION: ServerQuestion = {
  askId: "q1", toolCallId: "c1", toolName: "mcp.deploy.release", serverId: "deploy", message: "Where to?",
  expiresAt: 0,
  schema: {
    required: ["environment"],
    properties: {
      environment: { type: "string", title: "Environment", enum: ["staging", "production"] },
      replicas: { type: "integer", default: 2 },
      notify: { type: "boolean" },
      note: { type: "string" },
    },
  },
};

test("a question's fields keep the server's order, with a title or the name as the label", () => {
  assert.deepEqual(questionFields(QUESTION).map((f) => [f.name, f.label, f.required]), [
    ["environment", "Environment", true], ["replicas", "replicas", false], ["notify", "notify", false],
    ["note", "note", false]]);
});

test("the card starts from the defaults, and a yes/no without one starts off", () => {
  assert.deepEqual(startingAnswer(QUESTION), { replicas: 2, notify: false });
});

test("an answer leaves empty text out and is held to what the question requires", () => {
  const values = { ...startingAnswer(QUESTION), note: "" };
  assert.equal(answerProblem(QUESTION, values), "Environment is required");
  assert.equal(answerProblem(QUESTION, { ...values, environment: "staging", replicas: 1.5 }),
    "replicas must be a whole number");
  const ready = { ...values, environment: "staging" };
  assert.equal(answerProblem(QUESTION, ready), "");
  assert.deepEqual(answerContent(QUESTION, ready), { environment: "staging", replicas: 2, notify: false });
});

test("an answer is sent to the question's own address; a decline sends no values", async () => {
  const sent: Array<{ url: string; body: unknown }> = [];
  const access = {
    headers: { Authorization: "Bearer t" },
    fetch: (async (url: string, init: RequestInit) => {
      sent.push({ url, body: JSON.parse(String(init.body)) });
      return new Response(JSON.stringify({ status: "answered", ask_id: "q 1", action: "accept" }), { status: 200 });
    }) as typeof fetch,
  };
  await answerQuestion(access, "q 1", "accept", { environment: "staging" });
  await answerQuestion(access, "q 1", "decline", { environment: "staging" });
  assert.deepEqual(sent, [
    { url: "/api/v1/mcp/asks/q%201", body: { action: "accept", content: { environment: "staging" } } },
    { url: "/api/v1/mcp/asks/q%201", body: { action: "decline", content: {} } },
  ]);
});
