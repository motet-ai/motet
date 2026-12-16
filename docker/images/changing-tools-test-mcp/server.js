#!/usr/bin/env node
// Motet - changing_tools_test: a test MCP server that changes its own tool list
//
// Copyright (c) 2024-2026 Motet Contributors
// Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
//
// A stdio MCP server (newline-delimited JSON-RPC 2.0) with no dependencies.
// Its control tools change what `tools/list` answers and then send
// `notifications/tools/list_changed`, so a stack can exercise each kind of
// change a running server can make:
//
//   add_tool            lists `added_tool` (callable; answers "added_tool says: <text>")
//   remove_tool         stops listing `removable` (a call to it is then an error)
//   change_shape        `shaped` gains a required integer parameter `count`
//   change_description  `described` gets another description
//   reset               back to the tool list the server starts with
//
// `count_slowly` takes `seconds` (1 to 30) to answer and, when its call
// carries a progress token, sends `notifications/progress` twice a second
// on the way: what a long call's progress looks like to a client.
//
// `ask_environment` asks the person a question in the middle of its call
// (`elicitation/create`: which environment, and how many replicas) when the
// client said it takes questions, and answers with what it was told.
//
// `echo` is an ordinary tool that never changes. A control tool that changes
// nothing (the change is already made) sends no notification and says so.
// The state lives in this process: a restart is a reset.
"use strict";

const readline = require("readline");

const PROTOCOL_VERSIONS = ["2025-06-18", "2025-03-26", "2024-11-05"];
const SERVER_INFO = { name: "changing-tools-test", version: "1.0.0" };

const state = { added: false, removed: false, shaped: false, described: false };
// Whether the client said at initialize that it takes questions, and the questions it has not answered yet.
let clientTakesQuestions = false;
let nextQuestion = 0;
const waiting = new Map(); // the question's request id -> the id of the call that waits on it

function text(name, description, extra) {
  const properties = { text: { type: "string", description: "The text to answer with." } };
  const required = ["text"];
  if (extra) {
    Object.assign(properties, extra.properties);
    required.push(...extra.required);
  }
  return { name, description, inputSchema: { type: "object", properties, required } };
}

function control(name, description) {
  return { name, description, inputSchema: { type: "object", properties: {} } };
}

function tools() {
  const listed = [
    text("echo", "Answers with the text it was given. It never changes."),
    {
      name: "count_slowly",
      description: "Counts for the given number of seconds, reporting its progress, then answers how far it counted.",
      inputSchema: {
        type: "object",
        properties: { seconds: { type: "integer", description: "How many seconds to count for, 1 to 30." } },
        required: ["seconds"],
      },
    },
    control("ask_environment", "Asks the person which environment to use and how many replicas, then answers with their choice."),
    control("add_tool", "Adds the tool added_tool to this server's tool list and announces the change."),
    control("remove_tool", "Removes the tool removable from this server's tool list and announces the change."),
    control("change_shape", "Gives the tool shaped a required integer parameter count and announces the change."),
    control("change_description", "Changes the description of the tool described and announces the change."),
    control("reset", "Puts this server's tool list back as it started and announces the change."),
    state.shaped
      ? text("shaped", "Answers with the text it was given, count times.", {
          properties: { count: { type: "integer", description: "How many times to repeat the text." } },
          required: ["count"],
        })
      : text("shaped", "Answers with the text it was given."),
    text(
      "described",
      state.described
        ? "Answers with the text it was given. This description was changed while the server ran."
        : "Answers with the text it was given."
    ),
  ];
  if (!state.removed) listed.push(text("removable", "Answers with the text it was given, until it is removed."));
  if (state.added) listed.push(text("added_tool", "Answers with the text it was given. Added while the server ran."));
  return listed;
}

function send(message) {
  process.stdout.write(JSON.stringify(message) + "\n");
}

function answer(id, result) {
  send({ jsonrpc: "2.0", id, result });
}

function fail(id, code, message) {
  send({ jsonrpc: "2.0", id, error: { code, message } });
}

function said(id, value, isError) {
  answer(id, { content: [{ type: "text", text: value }], isError: Boolean(isError) });
}

// Apply one change; the answer first, then the announcement (a client lists again on it).
function change(id, changes, done, already) {
  const changed = Object.keys(changes).some((key) => state[key] !== changes[key]);
  Object.assign(state, changes);
  said(id, changed ? done : already);
  if (changed) send({ jsonrpc: "2.0", method: "notifications/tools/list_changed" });
}

// Answer after `seconds`, with a progress report every half second when the call asked for them.
function countSlowly(id, params, seconds) {
  const token = params._meta && params._meta.progressToken;
  const total = seconds * 2;
  let step = 0;
  const timer = setInterval(() => {
    step += 1;
    if (token !== undefined && token !== null) {
      send({
        jsonrpc: "2.0",
        method: "notifications/progress",
        params: { progressToken: token, progress: step, total, message: `counted ${step} of ${total}` },
      });
    }
    if (step >= total) {
      clearInterval(timer);
      said(id, `counted for ${seconds} seconds`);
    }
  }, 500);
}

// Ask the person and answer the call when the client answers the question.
function askEnvironment(id) {
  if (!clientTakesQuestions) {
    said(id, "this client does not take questions", true);
    return;
  }
  nextQuestion += 1;
  const question = `question-${nextQuestion}`;
  waiting.set(question, id);
  send({
    jsonrpc: "2.0",
    id: question,
    method: "elicitation/create",
    params: {
      mode: "form",
      message: "Which environment should this go to, and with how many replicas?",
      requestedSchema: {
        type: "object",
        required: ["environment"],
        properties: {
          environment: { type: "string", title: "Environment", enum: ["staging", "production"] },
          replicas: { type: "integer", title: "Replicas", description: "1 to 5", default: 2 },
          notify: { type: "boolean", title: "Notify the team" },
        },
      },
    },
  });
}

// The client's answer to a question: finish the call that waits on it.
function answered(message) {
  const id = waiting.get(message.id);
  if (id === undefined) return;
  waiting.delete(message.id);
  const result = message.result || {};
  if (result.action === "accept") {
    const told = result.content || {};
    said(id, `environment=${told.environment}, replicas=${told.replicas}, notify=${Boolean(told.notify)}`);
  } else {
    said(id, `no answer (${result.action || (message.error && message.error.message) || "unknown"})`);
  }
}

function call(id, params) {
  const name = params && params.name;
  const args = (params && params.arguments) || {};
  const given = typeof args.text === "string" ? args.text : "";
  if (!tools().some((tool) => tool.name === name)) {
    fail(id, -32602, `Unknown tool: ${name}`);
    return;
  }
  switch (name) {
    case "echo":
      said(id, `Echo: ${given}`);
      return;
    case "ask_environment":
      askEnvironment(id);
      return;
    case "count_slowly":
      if (!Number.isInteger(args.seconds) || args.seconds < 1 || args.seconds > 30) {
        said(id, "count_slowly needs the integer parameter seconds, 1 to 30", true);
        return;
      }
      countSlowly(id, params, args.seconds);
      return;
    case "removable":
    case "described":
    case "added_tool":
      said(id, `${name} says: ${given}`);
      return;
    case "shaped":
      if (state.shaped && !Number.isInteger(args.count)) {
        said(id, "shaped needs the integer parameter count", true);
        return;
      }
      said(id, `shaped says: ${state.shaped ? Array(Math.max(0, Math.min(args.count, 10))).fill(given).join(" ") : given}`);
      return;
    case "add_tool":
      change(id, { added: true }, "added_tool is now listed", "added_tool was already listed");
      return;
    case "remove_tool":
      change(id, { removed: true }, "removable is no longer listed", "removable was already removed");
      return;
    case "change_shape":
      change(id, { shaped: true }, "shaped now requires count", "shaped already requires count");
      return;
    case "change_description":
      change(id, { described: true }, "described has another description", "described was already changed");
      return;
    case "reset":
      change(
        id,
        { added: false, removed: false, shaped: false, described: false },
        "the tool list is as it started",
        "the tool list was already as it started"
      );
      return;
    default:
      fail(id, -32602, `Unknown tool: ${name}`);
  }
}

function handle(message) {
  if (!message || typeof message !== "object") return;
  if (typeof message.method !== "string") {
    answered(message); // an answer to a question this server asked
    return;
  }
  const { id, method, params } = message;
  if (id === undefined || id === null) return; // a notification: nothing to answer
  switch (method) {
    case "initialize": {
      const asked = params && params.protocolVersion;
      clientTakesQuestions = Boolean(params && params.capabilities && params.capabilities.elicitation);
      answer(id, {
        protocolVersion: PROTOCOL_VERSIONS.includes(asked) ? asked : PROTOCOL_VERSIONS[0],
        capabilities: { tools: { listChanged: true } },
        serverInfo: SERVER_INFO,
      });
      return;
    }
    case "ping":
      answer(id, {});
      return;
    case "tools/list":
      answer(id, { tools: tools() });
      return;
    case "tools/call":
      call(id, params);
      return;
    default:
      fail(id, -32601, `Method not found: ${method}`);
  }
}

const lines = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
lines.on("line", (line) => {
  if (!line.trim()) return;
  let message;
  try {
    message = JSON.parse(line);
  } catch (error) {
    send({ jsonrpc: "2.0", id: null, error: { code: -32700, message: `Parse error: ${error.message}` } });
    return;
  }
  for (const one of Array.isArray(message) ? message : [message]) handle(one);
});
lines.on("close", () => process.exit(0));
