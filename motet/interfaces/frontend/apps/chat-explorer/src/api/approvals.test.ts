/**
 * Motet - Chat Explorer - Approvals client tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-07
 *
 * Description:
 *     What the waiting card says for each status and for a call the person
 *     decides, when the card looks again, and when the chat reloads after a
 *     decision.
 *     Run: npx tsx --test src/api/approvals.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import { callsOf, commandsOf, resumedTasks, youDecide, type ApprovalView } from "@motet/client";
import { approvalLine, nextLookMs, POLL_MS, RELOADS_MS, reloadsAfterDecision, SETTLE_MS } from "./approvals";
import { RECORDS_FALLBACK_MS, changeConcerns } from "@motet/ui-common/utils";

const waiting: ApprovalView = {
  approval_id: "a1", principal_id: "ada", project_id: "default", agent_id: "core.default", conversation_id: "c1",
  tool_names: ["mcp.github.create_issue"], status: "pending", created_at: "", expires_at: "", decision_note: "",
  edited: false, can_decide: false, yours: true,
};

test("the card says what waits and what happened", () => {
  assert.match(approvalLine(waiting), /Waiting for approval to use mcp.github.create_issue/);
  assert.match(approvalLine({ ...waiting, status: "approved", edited: true }), /Approved with changes/);
  assert.match(approvalLine({ ...waiting, status: "rejected", decision_note: "Not today" }), /Not approved.*Not today/);
  assert.match(approvalLine({ ...waiting, status: "expired" }), /24 hours/);
});

test("a command on the person's device is theirs to decide, then the approvers' when a rule says so", () => {
  const command: ApprovalView = { ...waiting, tool_names: ["core.device_shell"], deciders: "person", awaits_person: true,
    can_decide: true, yours: true };
  assert.ok(youDecide(command));
  assert.match(approvalLine(command), /run it once, always allow it there, or refuse it/);
  assert.match(approvalLine({ ...command, deciders: "person_then_approvers" }), /approvers decide after you/);
  const approvedByYou = { ...command, deciders: "person_then_approvers", awaits_person: false, can_decide: false,
    person_decided_by: "ada" };
  assert.ok(!youDecide(approvedByYou));
  assert.match(approvalLine(approvedByYou), /You approved it; waiting for your organization's approvers/);
  assert.match(approvalLine({ ...command, status: "rejected", decided_by: "ada" }), /^You refused it/);
});

test("a tool that asks the person shows its call, and they approve or refuse it", () => {
  const asks: ApprovalView = { ...waiting, tool_names: ["core.schedule_command"], deciders: "person", awaits_person: true,
    can_decide: true, yours: true };
  assert.ok(youDecide(asks));
  assert.match(approvalLine(asks), /waits for your approval to use core.schedule_command: approve it or refuse it/);
  const detail = {
    approval: asks,
    calls: [
      { tool_call_id: "c1", tool_name: "core.schedule_command", gated: true, shell: null,
        parameters: { command_type: "core.agent_turn", schedule_type: "recurring", cron_expression: "0 9 * * *",
          name: "", command_data: { messages: [{ role: "user", content: "x".repeat(400) }] } } },
    ],
  };
  assert.deepEqual(commandsOf(detail), []);
  const [call] = callsOf(detail);
  assert.equal(call.tool, "core.schedule_command");
  assert.deepEqual(call.fields.slice(0, 3), [["command_type", "core.agent_turn"], ["schedule_type", "recurring"],
    ["cron_expression", "0 9 * * *"]]);
  assert.equal(call.fields.length, 4);  // the empty name is left out
  assert.ok(call.fields[3][1].endsWith("…"));
});

test("with the feed live the card looks on approvals changes, so a late request is never missed", () => {
  // Without the feed the settle looks stop 17 seconds after the turn; a request written later was missed.
  assert.deepEqual([0, 1, 2, 3].map((n) => nextLookMs([], n, false)), [...SETTLE_MS, null]);
  // With it the card waits for the change the request's arrival sends, whenever the ingest writes it.
  assert.equal(nextLookMs([], 0, true), null);
  assert.equal(changeConcerns({ records: ["approvals"], taskIds: [], resync: false }, ["approvals"]), true);
  assert.equal(nextLookMs([waiting], 0, true), RECORDS_FALLBACK_MS);
  assert.equal(nextLookMs([waiting], 0, false), POLL_MS);
  assert.equal(nextLookMs([{ ...waiting, status: "approved" }], 0, true), null);
});

test("a decided request's resumed task reloads the chat when its rows are written", () => {
  const decided = { ...waiting, status: "approved", resume_task_id: "t9" };
  assert.deepEqual(resumedTasks([waiting, decided, { ...waiting, approval_id: "a3", status: "rejected" }]), ["t9"]);
  const runs = (taskIds: string[]) => ({ records: ["runs"], taskIds, resync: false });
  assert.equal(changeConcerns(runs(["t9"]), ["runs"], resumedTasks([decided])), true);
  assert.equal(changeConcerns(runs(["other"]), ["runs"], resumedTasks([decided])), false);
  assert.equal(reloadsAfterDecision(true).length < reloadsAfterDecision(false).length, true);
  assert.deepEqual(reloadsAfterDecision(false), RELOADS_MS);
});
