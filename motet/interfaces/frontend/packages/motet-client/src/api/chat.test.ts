/**
 * Motet Client - Chat SSE Reducer Tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-22
 *
 * Description:
 *     Unit tests for reduceChatEvent: cost handling on usage and end frames,
 *     turn failures stored on meta.error (never on content), and a stopped
 *     (cancelled) turn ending as success, from the server's end or the
 *     client-side stopped event, the end frame's file and link citations,
 *     thinking time summed over model calls, and the offer to keep a
 *     workspace running kept on meta, one card per workspace, and the end
 *     frame's history_sent record on meta.historySent.
 *     Run: npx tsx --test src/api/chat.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import {
  backgroundCallCount,
  chatErrorOutput,
  LIVE_OUTPUT_KEEP_CHARS,
  reduceChatEvent,
  STOPPED_CHAT_EVENT,
  turnErrorOf,
  withThinkingTime,
} from "./chat.ts";
import { chatTurnErrorFrom } from "./errors.ts";
import { DEFAULT_STREAM_AGENT_KEY, type ActivityRow } from "../types/index.ts";
import { toolExecutionsToSummaries, toolRowStatus } from "../utils/formatting.ts";

test("usage: stamps running cost_usd onto the agent slice", () => {
  const first = reduceChatEvent(
    { role: "assistant", content: "", status: "updating" },
    { event: "usage", data: { cost_usd: 0.0012, prompt_tokens: 80, agent_id: "core.default" } },
  );
  assert.equal(first.message.status, "updating");
  assert.equal(first.message.meta?.agentStreams["core.default"].costUsd, 0.0012);

  const second = reduceChatEvent(first.message, {
    event: "usage",
    data: { cost_usd: 0.004, prompt_tokens: 200, agent_id: "core.default" },
  });
  assert.equal(second.message.meta?.agentStreams["core.default"].costUsd, 0.004);
});

test("end: keeps the turn's history_sent on meta.historySent", () => {
  const record = { tokens: 24_100, size: 80_000, limited_by: "setting", turns_sent: 12, turns_left_out: 0 };
  const done = reduceChatEvent(
    { role: "assistant", content: "hi", status: "updating" },
    { event: "end", data: { content: "hi", cost_usd: 0.01, history_sent: { ...record, junk: 1 } } },
  );
  assert.deepEqual(done.message.meta?.historySent, record);
  const nested = reduceChatEvent(
    { role: "assistant", content: "", status: "updating" },
    { event: "agent_turn_complete", data: { agent_id: "core.default.spawn-1", history_sent: record } },
  );
  assert.equal(nested.message.meta?.historySent, undefined);
  const without = reduceChatEvent(
    { role: "assistant", content: "hi", status: "updating" },
    { event: "end", data: { content: "hi" } },
  );
  assert.equal(without.message.meta?.historySent, undefined);
});

test("usage: absent or zero cost does not overwrite a known amount", () => {
  const priced = reduceChatEvent(
    { role: "assistant", content: "" },
    { event: "usage", data: { cost_usd: 0.002, agent_id: "core.default" } },
  );
  const unpriced = reduceChatEvent(priced.message, {
    event: "usage",
    data: { prompt_tokens: 10, agent_id: "core.default" },
  });
  assert.equal(unpriced.message.meta?.agentStreams["core.default"].costUsd, 0.002);

  const zero = reduceChatEvent(priced.message, {
    event: "usage",
    data: { cost_usd: 0, agent_id: "core.default" },
  });
  assert.equal(zero.message.meta?.agentStreams["core.default"].costUsd, 0.002);
});

test("reasoning_step: stamps currentStep onto later tool executions", () => {
  const stepped = reduceChatEvent(
    { role: "assistant", content: "" },
    { event: "reasoning_step", data: { step: 2, thought: "search", agent_id: "core.default" } },
  );
  assert.equal(stepped.message.meta?.agentStreams["core.default"].currentStep, 2);

  const started = reduceChatEvent(stepped.message, {
    event: "tool_execution_started",
    data: { tool_name: "core.web_search", tool_call_id: "c1", agent_id: "core.default" },
  });
  const running = started.message.meta?.agentStreams["core.default"].toolExecutions?.[0];
  assert.equal(running?.step, 2);

  const done = reduceChatEvent(started.message, {
    event: "tool_execution_completed",
    data: { tool_name: "core.web_search", tool_call_id: "c1", status: "success", agent_id: "core.default" },
  });
  const finished = done.message.meta?.agentStreams["core.default"].toolExecutions?.[0];
  assert.equal(finished?.status, "completed");
  assert.equal(finished?.step, 2);
});

test("usage: spawn child cost stays on that agent", () => {
  const { message, agentKey } = reduceChatEvent(
    { role: "assistant", content: "" },
    {
      event: "usage",
      data: { cost_usd: 0.011, agent_id: "core.default.spawn-1", parent_agent_id: "core.default" },
    },
  );
  assert.equal(agentKey, "core.default.spawn-1");
  assert.equal(message.meta?.agentStreams["core.default.spawn-1"].costUsd, 0.011);
  assert.equal(message.meta?.agentStreams["core.default"], undefined);
});

test("error: stores the failure on meta.error, not on content", () => {
  const { message } = reduceChatEvent(
    { role: "assistant", content: "", status: "updating" },
    {
      event: "error",
      data: {
        error: "The service is recovering. Try again shortly.",
        message: "The service is recovering. Try again shortly.",
        code: "service_recovering",
        retryable: true,
        retry_after_seconds: 5,
        task_id: "task-1",
      },
    },
  );
  assert.equal(message.status, "error");
  assert.equal(message.content, "");
  assert.deepEqual(turnErrorOf(message), {
    code: "service_recovering",
    message: "The service is recovering. Try again shortly.",
    retryable: true,
    retryAfterSeconds: 5,
    taskId: "task-1",
  });
  assert.equal(message.taskId, "task-1");
});

test("error: keeps what was streamed before the failure", () => {
  const streamed = reduceChatEvent(
    { role: "assistant", content: "", status: "updating" },
    { event: "token", data: { t: "Looking at the page…", agent_id: "core.default" } },
  );
  const { message } = reduceChatEvent(streamed.message, {
    event: "error",
    data: { error: "Turn failed", code: "turn_failed", retryable: false, agent_id: "core.default" },
  });
  assert.equal(message.status, "error");
  assert.equal(message.content, "Looking at the page…");
  assert.equal(message.meta?.agentStreams["core.default"].contentText, "Looking at the page…");
  assert.equal(message.meta?.agentStreams["core.default"].error.code, "turn_failed");
  assert.equal(turnErrorOf(message)?.message, "Turn failed");
  assert.equal(turnErrorOf(message)?.retryable, false);
});

test("error: an older {error} frame still becomes a structured error", () => {
  const { message } = reduceChatEvent(
    { role: "assistant", content: "", status: "updating" },
    { event: "error", data: { error: "LLM inference failed: image too large" } },
  );
  assert.equal(message.status, "error");
  assert.equal(message.content, "");
  assert.equal(turnErrorOf(message)?.message, "LLM inference failed: image too large");
  assert.equal(turnErrorOf(message)?.code, "turn_failed");
  assert.equal(turnErrorOf(message)?.retryable, false);
});

test("error: an error frame for an unknown agent does not invent an agent slice", () => {
  const { message } = reduceChatEvent(
    { role: "assistant", content: "", status: "loading" },
    { event: "error", data: { error: "No worker", code: "no_worker_available", retryable: true } },
  );
  assert.equal(message.meta?.agentStreams, undefined);
  assert.equal(turnErrorOf(message)?.retryable, true);
});

test("error: a synthetic frame from an HTTP refusal round-trips", () => {
  const info = chatTurnErrorFrom(
    { detail: "Your workspace is starting.", code: "tenant_waking", retryable: true, retry_after_seconds: 10 },
    { status: 503 },
  );
  const { message } = reduceChatEvent(
    { role: "assistant", content: "", status: "loading" },
    chatErrorOutput(info),
  );
  assert.equal(message.status, "error");
  assert.equal(message.content, "");
  assert.deepEqual(turnErrorOf(message), info);
});

test("end: stop_reason error keeps streamed tokens and stores the failure", () => {
  const streamed = reduceChatEvent(
    { role: "assistant", content: "", status: "updating" },
    { event: "token", data: { t: "Looking at the page…" } },
  );
  const { message } = reduceChatEvent(streamed.message, {
    event: "end",
    data: { content: "", stop_reason: "error" },
  });
  assert.equal(message.status, "error");
  assert.equal(message.content, "Looking at the page…");
  assert.equal(turnErrorOf(message)?.code, "turn_failed");
});

test("end: after a live error keeps the first failure", () => {
  const failed = reduceChatEvent(
    { role: "assistant", content: "", status: "updating" },
    { event: "error", data: { error: "provider 400", code: "turn_failed" } },
  );
  const { message } = reduceChatEvent(failed.message, {
    event: "end",
    data: { content: "provider 400 (again)", stop_reason: "error" },
  });
  assert.equal(message.status, "error");
  assert.equal(message.content, "");
  assert.equal(turnErrorOf(message)?.message, "provider 400");
});

test("end: stop_reason cancelled is a stopped turn, not an error", () => {
  const streamed = reduceChatEvent(
    { role: "assistant", content: "", status: "updating" },
    { event: "token", data: { t: "Partial answer" } },
  );
  const { message } = reduceChatEvent(streamed.message, {
    event: "end",
    data: { stop_reason: "cancelled", task_id: "task-9", error: "cancelled by user" },
  });
  assert.equal(message.status, "success");
  assert.equal(message.content, "Partial answer");
  assert.equal(message.meta?.stop_reason, "cancelled");
  assert.equal(turnErrorOf(message), null);
});

test("a stop marks a model call still running as stopped, and leaves finished rows alone", () => {
  const frame = (data: Record<string, unknown>) => ({
    event: "activity",
    data: { label: "Calling the model", source: "motet", agent_id: "core.default", ...data },
  });
  let running = reduceChatEvent({ role: "assistant", content: "" }, frame({ activity_id: "m1", status: "done", duration_ms: 900 })).message;
  running = reduceChatEvent(running, frame({ activity_id: "m2", status: "running", detail: "Waiting" })).message;
  for (const stop of [
    { event: STOPPED_CHAT_EVENT, data: {} },
    { event: "end", data: { stop_reason: "cancelled", agent_id: "core.default" } },
  ]) {
    const rows: ActivityRow[] = reduceChatEvent(running, stop).message.meta?.agentStreams["core.default"].activities ?? [];
    assert.deepEqual(rows.map((r) => [r.activityId, r.status, r.detail]), [["m1", "done", undefined], ["m2", "stopped", undefined]]);
  }
  const ended: ActivityRow[] = reduceChatEvent(running, { event: "end", data: { agent_id: "core.default" } })
    .message.meta?.agentStreams["core.default"].activities ?? [];
  assert.equal(ended[1].status, "running"); // a turn that ended on its own sends the row's own end
});

test("agent_turn_complete: a failed agent marks only its slice", () => {
  const { message } = reduceChatEvent(
    { role: "assistant", content: "", status: "updating" },
    {
      event: "agent_turn_complete",
      data: { agent_id: "core.default.spawn-1", stop_reason: "error", content: "child failed" },
    },
  );
  assert.equal(message.status, "updating");
  assert.equal(message.content, "");
  assert.equal(turnErrorOf(message), null);
  assert.equal(message.meta?.agentStreams["core.default.spawn-1"].error.code, "turn_failed");
  assert.equal(message.meta?.agentStreams["core.default.spawn-1"].contentText, "");
});

test("reasoning_step: stamps child_conversation_id onto the spawn stream", () => {
  const { message } = reduceChatEvent(
    { role: "assistant", content: "", status: "updating" },
    {
      event: "reasoning_step",
      data: {
        agent_id: "core.default",
        spawn_children: [
          { child_conversation_id: "iso-abc", agent_id: "core.default.spawn-1", title: "research" },
        ],
      },
    },
  );
  assert.equal(
    message.meta?.agentStreams["core.default.spawn-1"].childConversationId,
    "iso-abc",
  );
  assert.equal((message.meta?.spawn_children as { child_conversation_id: string }[])[0].child_conversation_id, "iso-abc");
});

test("stopped: ends the reply as success, keeps its text, and clears the thinking status", () => {
  let message = reduceChatEvent(
    { role: "assistant", content: "", status: "loading" },
    { event: "turn", data: { state: "THINKING", agent_id: "core.default" } },
  ).message;
  message = reduceChatEvent(message, { event: "thinking", data: { text: "planning", agent_id: "core.default" } }).message;
  assert.equal(message.meta?.thinkingState, "THINKING");
  message = reduceChatEvent(message, { event: "token", data: { t: "Half a sen", agent_id: "core.default" } }).message;
  const { message: stopped } = reduceChatEvent(message, { event: STOPPED_CHAT_EVENT, data: {} });
  assert.equal(stopped.status, "success");
  assert.equal(stopped.content, "Half a sen");
  assert.equal(stopped.meta?.stopped, true);
  assert.equal(stopped.meta?.thinkingState, null);
  assert.equal(stopped.meta?.agentStreams["core.default"].thinkingComplete, true);
  assert.equal(stopped.meta?.agentStreams["core.default"].contentComplete, true);
});

test("stopped: an errored reply stays an error", () => {
  const failed = reduceChatEvent(
    { role: "assistant", content: "", status: "updating" },
    { event: "error", data: "provider 500" },
  ).message;
  const { message } = reduceChatEvent(failed, { event: STOPPED_CHAT_EVENT, data: {} });
  assert.equal(message.status, "error");
  assert.equal(message.meta?.stopped, true);
});

test("tool_execution_started: keeps the tool's label through completion, and none when the frame has none", () => {
  const started = reduceChatEvent(
    { role: "assistant", content: "" },
    {
      event: "tool_execution_started",
      data: { tool_name: "core.search_artifacts", label: "Searching your files", tool_call_id: "c1", agent_id: "core.default" },
    },
  );
  const plain = reduceChatEvent(started.message, {
    event: "tool_execution_started",
    data: { tool_name: "mcp.github.list_issues", tool_call_id: "c2", agent_id: "core.default" },
  });
  const done = reduceChatEvent(plain.message, {
    event: "tool_execution_completed",
    data: { tool_name: "core.search_artifacts", tool_call_id: "c1", status: "success", agent_id: "core.default" },
  });
  const [labelled, unlabelled] = done.message.meta?.agentStreams["core.default"].toolExecutions ?? [];
  assert.equal(labelled.label, "Searching your files");
  assert.equal(labelled.status, "completed");
  assert.equal(unlabelled.label, undefined);
  assert.equal(unlabelled.toolName, "mcp.github.list_issues");
});

test("tool_execution_failed: keeps the safe message, code and reference on the matching call", () => {
  const started = reduceChatEvent(
    { role: "assistant", content: "" },
    { event: "tool_execution_started", data: { tool_name: "core.http_get", tool_call_id: "c1", agent_id: "core.default" } },
  );
  const twice = reduceChatEvent(started.message, {
    event: "tool_execution_started",
    data: { tool_name: "core.http_get", tool_call_id: "c2", agent_id: "core.default" },
  });
  const failed = reduceChatEvent(twice.message, {
    event: "tool_execution_failed",
    data: {
      tool_name: "core.http_get",
      tool_call_id: "c2",
      status: "error",
      error: "The tool 'core.http_get' failed.",
      code: "tool_failed",
      retryable: false,
      retry_after_seconds: null,
      error_ref: "cmd-7",
      duration_ms: 40,
      agent_id: "core.default",
    },
  });
  const [first, second] = failed.message.meta?.agentStreams["core.default"].toolExecutions ?? [];
  assert.equal(first.status, "running");
  assert.equal(second.status, "failed");
  assert.equal(second.error, "The tool 'core.http_get' failed.");
  assert.equal(second.errorCode, "tool_failed");
  assert.equal(second.errorRef, "cmd-7");
});

test("tool_execution_completed: an error result and an auth wait keep their status", () => {
  const started = reduceChatEvent(
    { role: "assistant", content: "" },
    { event: "tool_execution_started", data: { tool_name: "mcp.docs.search", tool_call_id: "c1" } },
  );
  const errored = reduceChatEvent(started.message, {
    event: "tool_execution_completed",
    data: { tool_name: "mcp.docs.search", tool_call_id: "c1", status: "error", preview: "", code: "timeout", error: "The request took too long and was stopped. Try again.", error_ref: "cmd-1" },
  });
  const row = errored.message.meta?.agentStreams[DEFAULT_STREAM_AGENT_KEY].toolExecutions?.[0];
  assert.equal(row?.status, "error");
  assert.equal(row?.errorCode, "timeout");

  const waiting = reduceChatEvent(started.message, {
    event: "tool_execution_completed",
    data: { tool_name: "mcp.docs.search", tool_call_id: "c1", status: "auth_required", preview: "" },
  });
  const authRow = waiting.message.meta?.agentStreams[DEFAULT_STREAM_AGENT_KEY].toolExecutions?.[0];
  assert.equal(authRow?.status, "auth_required");
  assert.equal(authRow?.error, undefined);
});

test("task_created: stores the task id and leaves the loading status alone", () => {
  const { message } = reduceChatEvent(
    { role: "assistant", content: "", status: "loading" },
    { event: "task_created", data: { task_id: "task-9" } },
  );
  assert.equal(message.taskId, "task-9");
  assert.equal(message.status, "loading");
  assert.equal(message.content, "");
});

test("end: carries the turn's file citations onto the message", () => {
  const citation = {
    citation_id: "S1", kind: "file" as const, artifact_id: "a1", file: "msa.pdf", page: 81, snippet: "Total liability is limited.",
    label: "msa.pdf, page 81", api_path: "/api/v1/artifacts/a1/download", cited: true,
  };
  const out = reduceChatEvent(
    { role: "assistant", content: "" },
    { event: "end", data: { content: "USD 2,400,000 (p. 81)", citations: [citation, { file: "x" }], agent_id: "core.default" } },
  );
  assert.deepEqual(out.message.citations, [citation]);

  const none = reduceChatEvent(
    { role: "assistant", content: "" },
    { event: "end", data: { content: "hi", citations: [], agent_id: "core.default" } },
  );
  assert.equal(none.message.citations, undefined);
});

test("end: keeps link citations with a URL or a record id", () => {
  const web = {
    citation_id: "S1", kind: "link", title: "What's New In Python 3.13",
    url: "https://docs.python.org/3/whatsnew/3.13.html", source: "core.web_search",
    label: "What's New In Python 3.13", cited: true,
  };
  const record = { citation_id: "S2", kind: "link", title: "Refund policy", record_id: "KB-7", label: "Refund policy", cited: false };
  const out = reduceChatEvent(
    { role: "assistant", content: "" },
    { event: "end", data: { content: "3.13 frees the GIL", citations: [web, record, { citation_id: "S3", kind: "link", title: "x" }], agent_id: "core.default" } },
  );
  assert.deepEqual(out.message.citations, [web, record]);
});

test("suspended for approval: the turn stops loading, shows the notice and keeps the approval", () => {
  const notice = "This action needs approval. Approvers in your organization will see its details.";
  const approval = { approval_id: "a1", tool_names: ["mcp.github.create_issue"], notice };
  const { message } = reduceChatEvent(
    { role: "assistant", content: "", status: "loading" },
    { event: "suspended", data: { content: notice, approval, task_id: "t1" } } as any,
  );
  assert.equal(message.status, "success");
  assert.equal(message.content, notice);
  assert.deepEqual(message.meta?.approval, approval);
  assert.equal(message.meta?.suspended, true);
});

test("activity: one row per activity_id, updated while running and replaced when it ends", () => {
  const frame = (data: Record<string, unknown>) => ({
    event: "activity",
    data: { activity_id: "m1", label: "Calling the model", source: "motet", agent_id: "core.default", ...data },
  });
  let msg = reduceChatEvent({ role: "assistant", content: "" }, frame({ status: "running", round: 2 })).message;
  msg = reduceChatEvent(msg, frame({ status: "running", round: 2, detail: "Preparing core.code_shell" })).message;
  let rows = msg.meta?.agentStreams["core.default"].activities ?? [];
  assert.equal(rows.length, 1);
  assert.deepEqual([rows[0].status, rows[0].detail, rows[0].step], ["running", "Preparing core.code_shell", 2]);
  msg = reduceChatEvent(msg, frame({ status: "done", round: 2, duration_ms: 1840 })).message;
  msg = reduceChatEvent(
    msg,
    frame({ activity_id: "m2", status: "failed", round: 3, duration_ms: 90, code: "command_failed", error: "This step failed.", error_ref: "m2" }),
  ).message;
  rows = msg.meta?.agentStreams["core.default"].activities ?? [];
  assert.deepEqual(
    rows.map((r: ActivityRow) => [r.activityId, r.status, r.detail, r.durationMs, r.step]),
    [["m1", "done", undefined, 1840, 2], ["m2", "failed", undefined, 90, 3]],
  );
  assert.deepEqual([rows[1].error, rows[1].errorCode, rows[1].errorRef], ["This step failed.", "command_failed", "m2"]);
  assert.equal(msg.status, "updating");
});

test("tool_output: a running call collects its live output, keeps the tail, and says when it stopped short", () => {
  const started = reduceChatEvent(
    { role: "assistant", content: "" },
    { event: "tool_execution_started", data: { tool_name: "core.code_shell", tool_call_id: "c1", agent_id: "core.default" } },
  );
  const other = reduceChatEvent(started.message, {
    event: "tool_execution_started",
    data: { tool_name: "core.code_shell", tool_call_id: "c2", agent_id: "core.default" },
  });
  let msg = other.message;
  for (const text of ["added 212 ", "packages\n", "x".repeat(LIVE_OUTPUT_KEEP_CHARS)]) {
    msg = reduceChatEvent(msg, {
      event: "tool_output",
      data: { tool_name: "core.code_shell", tool_call_id: "c1", stream: "stdout", text, agent_id: "core.default" },
    }).message;
  }
  msg = reduceChatEvent(msg, {
    event: "tool_output",
    data: { tool_name: "core.code_shell", tool_call_id: "c1", truncated: true, agent_id: "core.default" },
  }).message;
  const [first, second] = msg.meta?.agentStreams["core.default"].toolExecutions ?? [];
  assert.equal(first?.output?.length, LIVE_OUTPUT_KEEP_CHARS);
  assert.ok(first?.output?.endsWith("x"));
  assert.equal(first?.outputClipped, true); // the start was dropped to stay within the keep
  assert.equal(first?.outputTruncated, true);
  assert.equal(second?.output, undefined); // another call's output stays its own
  assert.equal(msg.status, "updating");
});

test("tool_question: a server's question stays on the message until a frame closes it", () => {
  const asked = (askId: string) => ({
    event: "tool_question",
    data: {
      tool_name: "mcp.deploy.release", tool_call_id: "c1", ask_id: askId, server_id: "deploy", message: "Where to?",
      schema: { required: ["environment"], properties: { environment: { type: "string" } } }, expires_at: 1700000120,
    },
  });
  let msg = reduceChatEvent({ role: "assistant", content: "" }, asked("q1")).message;
  msg = reduceChatEvent(msg, asked("q1")).message; // the same question again is still one
  msg = reduceChatEvent(msg, asked("q2")).message;
  assert.deepEqual((msg.meta?.serverQuestions ?? []).map((q: { askId: string }) => q.askId), ["q1", "q2"]);
  assert.deepEqual(msg.meta?.serverQuestions?.[0], {
    askId: "q1", toolCallId: "c1", toolName: "mcp.deploy.release", serverId: "deploy", message: "Where to?",
    schema: { required: ["environment"], properties: { environment: { type: "string" } } }, expiresAt: 1700000120,
  });
  msg = reduceChatEvent(msg, { event: "tool_question", data: { ask_id: "q1", closed: true, action: "accept" } }).message;
  assert.deepEqual((msg.meta?.serverQuestions ?? []).map((q: { askId: string }) => q.askId), ["q2"]);
  assert.equal(msg.status, "updating");
});

test("tool_output: bytes the server skipped to keep the view current show as a gap marker", () => {
  const started = reduceChatEvent(
    { role: "assistant", content: "" },
    { event: "tool_execution_started", data: { tool_name: "core.code_shell", tool_call_id: "c1", agent_id: "core.default" } },
  );
  let msg = started.message;
  for (const [text, skipped] of [["start\n", 0], ["end\n", 4096]] as const) {
    msg = reduceChatEvent(msg, {
      event: "tool_output",
      data: { tool_name: "core.code_shell", tool_call_id: "c1", stream: "stdout", text, skipped, agent_id: "core.default" },
    }).message;
  }
  const [call] = msg.meta?.agentStreams["core.default"].toolExecutions ?? [];
  assert.equal(call?.output, "start\n\n… 4096 bytes skipped …\nend\n");
});

test("withThinkingTime: sums thinking segments and skips the gap between model calls", () => {
  let slice: Record<string, any> = {};
  slice = withThinkingTime(slice, false, 1_000);
  slice = withThinkingTime(slice, false, 1_500);
  slice = withThinkingTime(slice, true, 3_000);
  assert.equal(slice.thinkingMs, 2_000);
  assert.equal(slice.thinkingSegmentStartedAt, undefined);
  // A tool runs from 3s to 10s; the next model call thinks for 1s.
  slice = withThinkingTime(slice, false, 10_000);
  slice = withThinkingTime(slice, true, 11_000);
  assert.equal(slice.thinkingMs, 3_000);
  // A close with no open segment changes nothing.
  assert.deepEqual(withThinkingTime(slice, true, 20_000), slice);
});

test("thinking frames: the complete frame records thinkingMs on the agent slice", () => {
  let message = reduceChatEvent(
    { role: "assistant", content: "", status: "loading" },
    { event: "thinking", data: { text: "planning", is_complete: false, agent_id: "core.default" } },
  ).message;
  const slice = message.meta?.agentStreams["core.default"];
  assert.equal(typeof slice.thinkingSegmentStartedAt, "number");
  message = reduceChatEvent(message, {
    event: "thinking",
    data: { text: "", is_complete: true, agent_id: "core.default" },
  }).message;
  const done = message.meta?.agentStreams["core.default"];
  assert.equal(done.thinkingComplete, true);
  assert.equal(typeof done.thinkingMs, "number");
  assert.equal(done.thinkingSegmentStartedAt, undefined);
});

test("step frames: a fast workflow step's completed frame survives the next step's start", () => {
  const step = (step_id: string, status: string) => ({
    event: "workflow_step",
    data: { workflow_id: "user.acme.bing_search", step_id, step_name: step_id, status, agent_id: "core.default" },
  });
  let message: any = { role: "assistant", content: "", status: "loading" };
  for (const frame of [step("type", "started"), step("type", "completed"), step("read", "started")]) {
    message = reduceChatEvent(message, frame).message;
  }
  const stream = message.meta?.agentStreams["core.default"];
  assert.deepEqual(stream.workflowSteps.map((s: any) => [s.step_id, s.status]), [["type", "completed"], ["read", "started"]]);
});

test("tool frames: a workflow step's own call is marked as the step's", () => {
  const message = reduceChatEvent(
    { role: "assistant", content: "", status: "loading" },
    {
      event: "tool_execution_started",
      data: { tool_name: "mcp.playwright.browser_type", tool_call_id: "c1", workflow_id: "user.acme.bing_search", workflow_step_id: "type", agent_id: "core.default" },
    },
  ).message;
  const [row] = message.meta?.agentStreams["core.default"].toolExecutions;
  assert.equal(row.workflowStepId, "type");
  assert.deepEqual(toolExecutionsToSummaries([row, { toolName: "core.web_search", status: "success" }]).map((r) => r.tool_name), ["core.web_search"]);
});

test("step frames: every reasoning step is kept, in order", () => {
  let message: any = { role: "assistant", content: "", status: "loading" };
  for (const thought of ["search", "read"]) {
    message = reduceChatEvent(message, { event: "reasoning_step", data: { step: 1, thought, agent_id: "core.default" } }).message;
  }
  assert.deepEqual(message.meta?.agentStreams["core.default"].reasoningSteps.map((s: any) => s.thought), ["search", "read"]);
});

test("activity frames: a model call row keeps its model from the frame that named it", () => {
  const frame = (status: string, extra: Record<string, unknown> = {}) => ({
    event: "activity",
    data: { activity_id: "cmd-1", label: "Calling the model", status, round: 1, agent_id: "core.default", ...extra },
  });
  let message = reduceChatEvent({ role: "assistant", content: "", status: "loading" }, frame("running")).message;
  message = reduceChatEvent(message, frame("running", { model: "claude-haiku-5-5" })).message;
  message = reduceChatEvent(message, frame("running", { detail: "Preparing core.code_shell" })).message;
  message = reduceChatEvent(message, frame("done", { duration_ms: 1700 })).message;
  const [row] = message.meta?.agentStreams["core.default"].activities;
  assert.equal(row.model, "claude-haiku-5-5");
  assert.equal(row.status, "done");
});

test("thinking frames: the server's thinking_ms on the closing frame wins over the client's clock", () => {
  let message = reduceChatEvent(
    { role: "assistant", content: "", status: "loading" },
    { event: "thinking", data: { text: "planning", is_complete: false, agent_id: "core.default" } },
  ).message;
  message = reduceChatEvent(message, {
    event: "thinking",
    data: { text: "", is_complete: true, thinking_ms: 4200, agent_id: "core.default" },
  }).message;
  // A later complete frame from the same call carries no time and adds nothing.
  message = reduceChatEvent(message, {
    event: "thinking",
    data: { text: "", is_complete: true, agent_id: "core.default" },
  }).message;
  assert.equal(message.meta?.agentStreams["core.default"].thinkingMs, 4200);
});

test("thinking frames: a later model call's thinking starts a new paragraph", () => {
  const frames = [
    { text: "Find a browsing tool", is_complete: false },
    { text: " first.", is_complete: false },
    { text: "", is_complete: true },
    { text: "Open both sites.", is_complete: false },
    { text: "", is_complete: true },
  ];
  let message: any = { role: "assistant", content: "", status: "loading" };
  for (const data of frames) {
    message = reduceChatEvent(message, { event: "thinking", data: { ...data, agent_id: "core.default" } }).message;
  }
  assert.equal(message.meta?.agentStreams["core.default"].thinkingText, "Find a browsing tool first.\n\nOpen both sites.");
});

test("keep_awake_offer: the turn goes on and the message keeps one card per workspace, the latest ask", () => {
  const offer = (skill: string, cap: number) => ({
    event: "keep_awake_offer",
    data: { conversation_id: "c1", bundle_id: skill ? "acme" : "", skill_name: skill, cap_seconds: cap },
  });
  const first = reduceChatEvent({ role: "assistant", content: "", status: "updating" }, offer("", 3600));
  assert.equal(first.message.status, "updating");
  const second = reduceChatEvent(first.message, offer("pdf", 3600));
  const third = reduceChatEvent(second.message, offer("", 7200));
  const offers = third.message.meta?.keep_awake_offer as Record<string, { cap_seconds: number }>;
  assert.deepEqual(Object.keys(offers).sort(), ["/", "acme/pdf"]);
  assert.equal(offers["/"].cap_seconds, 7200);
});

test("cards of sub-agents that finish one by one add up", () => {
  const card = (n: number, more = {}) => ({ child_conversation_id: `c${n}`, agent_id: `core.default.spawn-${n}`, title: `Task ${n}`, ...more });
  let message: Parameters<typeof reduceChatEvent>[0];
  for (const spawn_children of [[card(1), card(2)], [card(2, { preview: "done" })], [card(3)]]) {
    ({ message } = reduceChatEvent(message, { event: "reasoning_step", data: { agent_id: "core.default", spawn_children } }));
  }
  const shown = message?.meta?.spawn_children as { child_conversation_id: string; preview?: string }[];
  assert.deepEqual(shown.map((c) => [c.child_conversation_id, c.preview]), [["c1", undefined], ["c2", "done"], ["c3", undefined]]);
});

const BACKGROUND = { tool_name: "core.web_search", tool_call_id: "call_1", agent_id: "core.default", background: true };
const rowOf = (message: { meta?: Record<string, any> }) => message.meta?.agentStreams["core.default"].toolExecutions[0];

test("a background call runs past the reply until its result, and is counted while it does", () => {
  const { message } = reduceChatEvent({ role: "assistant", content: "" }, { event: "tool_execution_started", data: BACKGROUND });
  assert.equal(backgroundCallCount([message]), 1);
  assert.equal(toolRowStatus(rowOf(message)), "background");
  const suspended = reduceChatEvent(message, { event: "suspended", data: { content: "needs approval" } }).message;
  assert.equal(backgroundCallCount([suspended]), 1);
  const done = reduceChatEvent(message, { event: "tool_execution_completed", data: { tool_call_id: "call_1", status: "success", agent_id: "core.default" } }).message;
  assert.deepEqual([rowOf(done).status, backgroundCallCount([done])], ["completed", 0]);
  const over = reduceChatEvent(done, { event: "end", data: { content: "done", agent_id: "core.default" } }).message;
  assert.equal(rowOf(over).status, "completed");
});

test("a turn that ends without a background call's result says so", () => {
  const { message } = reduceChatEvent({ role: "assistant", content: "" }, { event: "tool_execution_started", data: BACKGROUND });
  for (const last of [
    { event: "end", data: { content: "limit", stop_reason: "max_cost", agent_id: "core.default" } },
    { event: "end", data: { content: "", stop_reason: "cancelled", agent_id: "core.default" } },
    { event: STOPPED_CHAT_EVENT, data: {} },
  ]) {
    const over = reduceChatEvent(message, last).message;
    assert.deepEqual([rowOf(over).status, backgroundCallCount([over])], ["no_result", 0], last.event);
  }
});
