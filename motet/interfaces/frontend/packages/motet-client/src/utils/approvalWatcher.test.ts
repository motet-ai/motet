/**
 * Motet Client - Approval Watcher Tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-23
 *
 * Description:
 *     What the waiting card says for each status and for a call the person
 *     decides, when the watcher looks again, which resumed turns the chat
 *     shows as they run, when it reloads after a decision, how long a decided
 *     request stays, and the watcher over a stubbed API.
 *     Run: npx tsx --test src/utils/approvalWatcher.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";

import { approvalLine, callsOf, commandsOf, resumedTasks, youDecide } from "../api/approvals.ts";
import type { ApprovalView } from "../types/approvals.ts";
import {
  ApprovalWatcher, followableResumes, isFollowable, LIVE_POLL_MS, nextLookMs, POLL_MS, RELOADS_MS,
  reloadsAfterDecision, SETTLE_MS, stillShown, withoutResumed,
} from "./approvalWatcher.ts";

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
  assert.match(approvalLine(asks), /^The agent needs your approval\.$/);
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
  assert.ok(call.fields[3][1].includes("x".repeat(400)));  // nothing is cut
});

test("with the feed live the card looks on approvals changes, so a late request is never missed", () => {
  // Without the feed the settle looks stop 17 seconds after the turn; a request written later was missed.
  assert.deepEqual([0, 1, 2, 3].map((n) => nextLookMs([], n, false)), [...SETTLE_MS, null]);
  // With it the card waits for the change the request's arrival sends, whenever the ingest writes it.
  assert.equal(nextLookMs([], 0, true), null);
  assert.equal(nextLookMs([waiting], 0, true), LIVE_POLL_MS);
  assert.equal(nextLookMs([waiting], 0, false), POLL_MS);
  assert.equal(nextLookMs([{ ...waiting, status: "approved" }], 0, true), null);
});

test("a decided request names the task whose rows reload the chat", () => {
  const decided = { ...waiting, status: "approved", resume_task_id: "t9" };
  assert.deepEqual(resumedTasks([waiting, decided, { ...waiting, approval_id: "a3", status: "rejected" }]), ["t9"]);
  assert.equal(reloadsAfterDecision(true).length < reloadsAfterDecision(false).length, true);
  assert.deepEqual(reloadsAfterDecision(false), RELOADS_MS);
});

test("a decided request's resumed turn is shown as it runs, once, unless a sub-agent's", () => {
  const approved = { ...waiting, status: "approved", resume_task_id: "t1", waits: "turn" };
  const refused = { ...waiting, approval_id: "a2", status: "rejected", resume_task_id: "t2", waits: "workflow" };
  const subagent = { ...waiting, approval_id: "a3", status: "approved", resume_task_id: "t3", waits: "subagent" };
  const noTaskYet = { ...waiting, approval_id: "a4", status: "approved" };
  assert.equal(isFollowable(waiting), false);
  assert.equal(isFollowable(approved), true);
  assert.equal(isFollowable(refused), true);
  assert.equal(isFollowable(subagent), false);
  assert.equal(isFollowable(noTaskYet), false);
  assert.deepEqual(followableResumes([waiting, approved, refused, subagent, noTaskYet], new Set()), ["t1", "t2"]);
  assert.deepEqual(followableResumes([approved, { ...approved, approval_id: "a5" }], new Set()), ["t1"]);
  assert.deepEqual(followableResumes([approved, refused], new Set(["t1"])), ["t2"]);
});

test("a decided request stays on the card while its turn goes on, then goes", () => {
  const ids = (items: ApprovalView[]) => items.map((a) => a.approval_id);
  const approved = { ...waiting, status: "approved", resume_task_id: "t1", waits: "turn" };
  const other = { ...waiting, approval_id: "a2" };
  const decidedAt = new Map<string, number>();
  // Never shown before: a decided request does not appear; a waiting one does.
  assert.deepEqual(ids(stillShown([approved, other], [], new Set(), decidedAt, 3)), ["a2"]);
  // Followed: it stays through later changes to the chat, and goes when the follow ends.
  const followed = new Set(["t1"]);
  assert.deepEqual(ids(stillShown([approved, other], [waiting, other], followed, decidedAt, 3)), ["a1", "a2"]);
  assert.deepEqual(ids(stillShown([approved], [approved], followed, decidedAt, 7)), ["a1"]);
  assert.deepEqual(ids(withoutResumed([approved, other], "t1")), ["a2"]);
  assert.deepEqual(ids(withoutResumed([approved, other], "t9")), ["a1", "a2"]);
  // Not followed: it stays while the chat is as it was when the decision was seen, and goes once it changes.
  const unfollowed = new Map<string, number>();
  const subagent = { ...approved, approval_id: "a3", resume_task_id: "t3", waits: "subagent" };
  const before = { ...subagent, status: "pending" };
  assert.deepEqual(ids(stillShown([subagent], [before], new Set(), unfollowed, 4)), ["a3"]);
  assert.deepEqual(ids(stillShown([subagent], [subagent], new Set(), unfollowed, 4)), ["a3"]);
  assert.deepEqual(ids(stillShown([subagent], [subagent], new Set(), unfollowed, 5)), []);
});

test("a turn resumed in another chat is not shown in this one", () => {
  const asked = { status: "approved", resume_task_id: "t1", waits: "turn", conversation_id: "other" } as ApprovalView;
  assert.equal(isFollowable(asked, "here"), false);
  assert.equal(isFollowable(asked, "other"), true);
  assert.deepEqual(followableResumes([asked], new Set(), "here"), []);
});

/** A stubbed API: the listed requests, one request's calls, and what was sent. */
function api(state: { approvals: ApprovalView[] }, calls: unknown[] = []) {
  const sent: string[] = [];
  const send = (async (url: string, init: RequestInit = {}) => {
    sent.push(`${init.method || "GET"} ${url}`);
    const one = /approvals\/([^/?]+)$/.exec(url);
    const body = one ? { approval: state.approvals[0], calls } : url.includes("?") ? state : {};
    return new Response(JSON.stringify(body), { status: 200 });
  }) as typeof fetch;
  return { access: { headers: {}, fetch: send }, sent };
}

const settle = () => new Promise((resolve) => setImmediate(resolve));
async function until(done: () => boolean): Promise<void> {
  for (let i = 0; i < 200 && !done(); i += 1) await settle();
  assert.ok(done(), "the watcher did not get there");
}

test("the watcher reads what the person decides, sends it, and follows the resumed turn to its end", async () => {
  const asks = { ...waiting, tool_names: ["core.schedule_command"], deciders: "person", awaits_person: true,
    can_decide: true };
  const state = { approvals: [asks] };
  const { access, sent } = api(state, [{ tool_call_id: "c1", tool_name: "core.schedule_command", gated: true,
    parameters: { name: "News" } }]);
  const followed: string[] = [];
  let finish: (shown: boolean) => void = () => {};
  const watcher = new ApprovalWatcher({ access, conversationId: "c1",
    follow: (task) => { followed.push(task); return new Promise((resolve) => { finish = resolve; }); } });
  const stop = watcher.subscribe(() => {});
  await until(() => Boolean(watcher.getState().approvals[0]?.decision?.loaded));
  assert.deepEqual(watcher.getState().approvals[0].decision?.calls[0].fields, [["name", "News"]]);

  state.approvals = [{ ...asks, status: "approved", awaits_person: false, can_decide: false, resume_task_id: "t1" }];
  assert.equal(await watcher.decide("a1", "approve"), true);
  await until(() => watcher.getState().approvals[0]?.approval.status === "approved");
  assert.ok(sent.includes("POST /api/v1/approvals/a1/approve"));
  assert.equal(watcher.getState().approvals[0].decision, null);
  watcher.refresh();
  await settle();
  assert.deepEqual(followed, ["t1"]);  // once, however often it looks
  finish(true);
  await until(() => watcher.getState().approvals.length === 0);
  stop();
});

test("a resumed turn that cannot be followed reloads the chat, and its task is awaited", async () => {
  const state = { approvals: [waiting] };
  let reloads = 0;
  const watcher = new ApprovalWatcher({ access: api(state).access, conversationId: "c1",
    follow: () => Promise.resolve(false), reload: () => { reloads += 1; } });
  const stop = watcher.subscribe(() => {});
  await until(() => watcher.getState().approvals.length === 1);
  state.approvals = [{ ...waiting, status: "approved", resume_task_id: "t1" }];
  watcher.refresh();
  await until(() => reloads === 1);
  assert.deepEqual(watcher.getState().awaitedTasks, ["t1"]);
  stop();  // and its timed reloads with it
});

test("a decision that does not go through says so, and the request still waits", async () => {
  const asks = { ...waiting, awaits_person: true, can_decide: true };
  const access = { headers: {}, fetch: (async (url: string, init: RequestInit = {}) => (init.method === "POST"
    ? new Response("{}", { status: 500 })
    : new Response(JSON.stringify(url.includes("?") ? { approvals: [asks] } : { approval: asks, calls: [] })))) as typeof fetch };
  const watcher = new ApprovalWatcher({ access, conversationId: "c1" });
  const stop = watcher.subscribe(() => {});
  await until(() => Boolean(watcher.getState().approvals[0]?.decision?.loaded));
  assert.equal(await watcher.decide("a1", "reject"), false);
  assert.match(watcher.getState().approvals[0].decision?.error ?? "", /did not go through/);
  assert.equal(watcher.getState().approvals[0].decision?.deciding, false);
  stop();
});
