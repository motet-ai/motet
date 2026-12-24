/**
 * Motet Client - Approvals Tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-23
 *
 * Description:
 *     The three approval calls send what the API reads (the person's own
 *     requests in a conversation, one request's calls, a decision with its
 *     ``remember`` and note), which requests were decided since the last
 *     look, and what a card shows of a waiting command.
 *     Run: npx tsx --test src/api/approvals.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";

import {
  approvalDetail, commandsOf, decideApproval, decidedSince, callsOf, summaryLineText, myApprovals,
} from "./approvals.ts";
import type { ApprovalView } from "../types/approvals.ts";

const waiting: ApprovalView = {
  approval_id: "a1", principal_id: "ada", project_id: "default", agent_id: "core.default", conversation_id: "c1",
  tool_names: ["mcp.github.create_issue"], status: "pending", created_at: "", expires_at: "", decision_note: "",
  edited: false, can_decide: false, yours: true,
};

function recording(answer: unknown): { access: { headers: Record<string, string>; fetch: typeof fetch }; sent: Array<{ url: string; init: RequestInit }> } {
  const sent: Array<{ url: string; init: RequestInit }> = [];
  const send = (async (url: string, init: RequestInit) => {
    sent.push({ url, init });
    return new Response(JSON.stringify(answer), { status: 200 });
  }) as typeof fetch;
  return { access: { headers: { Authorization: "Bearer t" }, fetch: send }, sent };
}

test("the person's requests are asked for by conversation, and one request by its id", async () => {
  const list = recording({ approvals: [waiting] });
  assert.deepEqual((await myApprovals(list.access, "c 1")).approvals, [waiting]);
  assert.equal(list.sent[0].url, "/api/v1/approvals?mine=true&conversation_id=c%201");
  assert.deepEqual(list.sent[0].init.headers, { Authorization: "Bearer t" });

  const one = recording({ approval: waiting, calls: [] });
  await approvalDetail(one.access, "a/1");
  assert.equal(one.sent[0].url, "/api/v1/approvals/a%2F1");
});

test("an approval says whether to remember it; a refusal carries only its note", async () => {
  const approve = recording(waiting);
  await decideApproval(approve.access, "a1", "approve", { remember: true });
  assert.equal(approve.sent[0].url, "/api/v1/approvals/a1/approve");
  assert.equal(approve.sent[0].init.method, "POST");
  assert.deepEqual(JSON.parse(String(approve.sent[0].init.body)), { remember: true, note: "" });

  const refuse = recording(waiting);
  await decideApproval(refuse.access, "a1", "reject", { note: "Not today" });
  assert.equal(refuse.sent[0].url, "/api/v1/approvals/a1/reject");
  assert.deepEqual(JSON.parse(String(refuse.sent[0].init.body)), { note: "Not today" });
});

test("only requests that were waiting and are now decided count", () => {
  const other = { ...waiting, approval_id: "a2", status: "approved" };
  assert.deepEqual(decidedSince([waiting], [{ ...waiting, status: "approved" }, other]).map((a) => a.approval_id), ["a1"]);
  assert.deepEqual(decidedSince([waiting], [waiting]), []);
});

test("the card shows each waiting command with its folder, reasons and what always allowing saves", () => {
  const detail = {
    approval: waiting,
    calls: [
      { tool_call_id: "c1", tool_name: "core.device_shell", gated: true,
        parameters: { command: "docker compose run --rm test-runner", cwd: "/work/app" },
        shell: { device_id: "d1", escalate: true, reason: "Docker needs its socket", asks: ["it runs outside the device's sandbox"],
          suggested_patterns: [] } },
      { tool_call_id: "c2", tool_name: "core.device_shell", gated: false, parameters: { command: "ls" }, shell: null },
    ],
  };
  assert.deepEqual(commandsOf(detail), [{ command: "docker compose run --rm test-runner", cwd: "/work/app", escalate: true,
    reason: "Docker needs its socket", asks: ["it runs outside the device's sandbox"], suggested: [] }]);
});

test("a call leads with its words and keeps its arguments whole", () => {
  const summary = { title: "Schedule a task", lines: [{ label: "Runs", text: "Every day at 9:00 AM (UTC time)", time: "" }] };
  const [described] = callsOf({ approval: waiting, calls: [{ tool_call_id: "c1", tool_name: "core.schedule_command",
    gated: true, parameters: { command_data: { message: "x".repeat(400) } }, summary }] });
  assert.deepEqual(described.summary, summary);
  assert.ok(described.fields[0][1].includes("x".repeat(400)));
});

test("a line with an instant shows it in the reader's time, any other as written", () => {
  assert.equal(summaryLineText({ label: "Runs", text: "Every minute", time: "" }), "Every minute");
  assert.equal(summaryLineText({ label: "Runs once at", text: "written", time: "not a time" }), "written");
  const local = summaryLineText({ label: "Runs once at", text: "written", time: "2026-12-24T15:00:00+00:00" });
  assert.notEqual(local, "written");
  assert.ok(local.includes("2026"));
});
