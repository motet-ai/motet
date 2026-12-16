/**
 * Motet - Chat Explorer - Automations wording tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-08
 *
 * Description:
 *     How a schedule is named and how its timing and runs read, and the order
 *     the view lists schedules in.
 *     Run: npx tsx --test src/api/automations.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import {
  canResume, isLive, nextText, parseTime, runsText, runsWorkflowText, scheduleItPrompt, scheduleTitle, sortSchedules, statusLabel,
  whenText, workflowSharingText,
} from "./automations";

test("a schedule is named by its name, then what it asks, then its command", () => {
  assert.equal(scheduleTitle({ name: "Morning news", summary: "Check the news", command_type: "core.agent_turn" }), "Morning news");
  assert.equal(scheduleTitle({ name: null, summary: "Check the news", command_type: "core.agent_turn" }), "Check the news");
  assert.equal(scheduleTitle({ name: " ", summary: null, command_type: "core.agent_turn" }), "Agent turn");
  assert.equal(scheduleTitle({ name: null, summary: null, command_type: "acme.daily_report" }), "Acme daily report");
});

test("statuses read in plain words", () => {
  assert.equal(statusLabel("active"), "On");
  assert.equal(statusLabel("expired"), "Ended");
  assert.equal(statusLabel("odd"), "odd");
});

test("timing reads as how often it fires", () => {
  const base = { cron_expression: null, scheduled_at: null };
  assert.equal(whenText({ ...base, schedule_type: "recurring", interval_seconds: 86400 }), "Every day");
  assert.equal(whenText({ ...base, schedule_type: "recurring", interval_seconds: 7200 }), "Every 2 hours");
  assert.equal(whenText({ ...base, schedule_type: "recurring", interval_seconds: 90 }), "Every 90 seconds");
  assert.equal(
    whenText({ schedule_type: "recurring", interval_seconds: null, cron_expression: "0 9 * * 1-5", scheduled_at: null }),
    "Repeats on cron 0 9 * * 1-5",
  );
  assert.equal(whenText({ ...base, schedule_type: "immediate", interval_seconds: null }), "Once");
  assert.match(
    whenText({ ...base, schedule_type: "delayed", interval_seconds: null, scheduled_at: "2026-11-03T14:00:00" }, "en-GB"),
    /^Once, Tue 3 Nov/,
  );
});

test("a time without an offset is UTC", () => {
  assert.equal(parseTime("2026-11-03T09:00:00").toISOString(), "2026-11-03T09:00:00.000Z");
  assert.equal(parseTime("2026-11-03T09:00:00+01:00").toISOString(), "2026-11-03T08:00:00.000Z");
});

test("the next run shows only while the schedule is on", () => {
  assert.match(nextText({ status: "active", next_execution_at: "2026-11-03T14:00:00" }, "en-GB") ?? "", /^Next Tue 3 Nov/);
  assert.equal(nextText({ status: "paused", next_execution_at: "2026-11-03T09:00:00" }), null);
  assert.equal(nextText({ status: "active", next_execution_at: null }), null);
});

test("runs read against the limit and the end date", () => {
  assert.equal(runsText({ execution_count: 0, max_executions: null, recurring_until: null }), "Not run yet");
  assert.equal(runsText({ execution_count: 1, max_executions: null, recurring_until: null }), "Ran 1 time");
  assert.equal(runsText({ execution_count: 3, max_executions: 10, recurring_until: null }), "Ran 3 of 10 times");
  assert.equal(
    runsText({ execution_count: 2, max_executions: null, recurring_until: "2026-12-31T12:00:00" }, "en-GB"),
    "Ran 2 times · until 31 Dec",
  );
});

test("this chat's schedules come first, then the ones that can still fire", () => {
  const rows = [
    { id: "a", status: "completed", conversation_id: "c1" },
    { id: "b", status: "active", conversation_id: "c2" },
    { id: "c", status: "paused", conversation_id: "c1" },
    { id: "d", status: "failed", conversation_id: null },
    { id: "e", status: "active", conversation_id: null },
  ];
  assert.deepEqual(sortSchedules(rows, "c1").map((r) => r.id), ["c", "a", "b", "e", "d"]);
  assert.deepEqual(sortSchedules(rows, null).map((r) => r.id), ["b", "c", "e", "a", "d"]);
});

test("Resume applies to a paused schedule and to one that ended failed", () => {
  assert.deepEqual(["active", "paused", "failed", "completed", "cancelled"].map((status) => canResume({ status })),
    [false, true, true, false, false]);
  assert.equal(isLive({ status: "failed" }), false);
});

test("a workflow's schedule names the workflow it runs, and Schedule it asks the agent in words", () => {
  const flows = [{ workflow_id: "daily_report", name: "Daily report" }];
  assert.equal(runsWorkflowText({ workflow_id: "daily_report" }, flows), "Runs the workflow Daily report");
  // A workflow the list does not have (another person's) is named by its id.
  assert.equal(runsWorkflowText({ workflow_id: "theirs" }, flows), "Runs the workflow theirs");
  assert.equal(runsWorkflowText({ workflow_id: null }, flows), null);
  assert.equal(scheduleItPrompt(flows[0]), 'Schedule my workflow "Daily report" (workflow_daily_report) to run ');
});

test("a saved workflow says who can run it", () => {
  assert.equal(workflowSharingText({ shared: false, project_id: "research" }), "Only you can run it");
  assert.equal(workflowSharingText({}), "Only you can run it");
  assert.equal(workflowSharingText({ shared: true, project_id: "research" }),
    "Shared with research: everyone working there can run it");
  assert.equal(workflowSharingText({ shared: true, project_id: null }),
    "Shared with its project: everyone working there can run it");
});
