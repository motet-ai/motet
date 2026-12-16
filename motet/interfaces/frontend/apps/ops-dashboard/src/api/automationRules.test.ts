/**
 * Motet - Ops Dashboard - Automation Rules Tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-30
 *
 * Description:
 *     Unit tests for a schedule row's "what it runs" and "last run", and
 *     the schedules that run a workflow.
 *     Run: npx tsx --test src/api/automationRules.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import { lastRunText, scheduleTarget, schedulesUsing } from "./automationRules";

test("what a schedule runs, with the page that holds it", () => {
  assert.deepEqual(scheduleTarget("core.agent_turn", { agent_id: "research.bot", messages: [] }),
    { label: "Agent research.bot", path: "/agents" });
  assert.deepEqual(scheduleTarget("core.agent_turn", { messages: [] }), { label: "The default agent", path: "/agents" });
  assert.deepEqual(scheduleTarget("core.workflow_execution", { workflow_id: "web_research" }),
    { label: "Workflow web_research", path: "/automations/workflows" });
  assert.deepEqual(scheduleTarget("core.tool_execution", { tool_name: "core.web_search" }),
    { label: "Tool core.web_search", path: "/tools" });
  assert.deepEqual(scheduleTarget("acme.sync", null), { label: "Command acme.sync", path: "/tools/commands" });
});

test("how the last run went", () => {
  assert.deepEqual(lastRunText({}), { text: "Not run yet", failed: false });
  assert.deepEqual(lastRunText({ last_execution_at: "2026-10-27T09:00:00Z", consecutive_failures: 0 }),
    { text: "Succeeded", failed: false });
  assert.deepEqual(lastRunText({ last_execution_at: "2026-10-27T09:00:00Z", consecutive_failures: 1 }),
    { text: "Failed", failed: true });
  assert.deepEqual(lastRunText({ last_execution_at: "2026-10-27T09:00:00Z", consecutive_failures: 3 }),
    { text: "Failed (3 in a row)", failed: true });
});

test("the schedules that run a workflow", () => {
  const row = (id: string, command_type: string, workflow_id?: string) =>
    ({ schedule_id: id, name: id, command_type, command_data: workflow_id ? { workflow_id } : {} });
  const schedules = [
    row("a", "core.workflow_execution", "web_research"),
    row("b", "core.workflow_execution", "acme.web_research"),
    row("c", "core.workflow_execution", "other.web_research"),
    row("d", "core.agent_turn"),
    row("e", "core.workflow_execution", "summarize"),
  ];
  assert.deepEqual(schedulesUsing("acme.web_research", schedules).map((s) => s.schedule_id), ["a", "b"],
    "the bare name matches; another namespace's workflow of the same name does not");
  assert.deepEqual(schedulesUsing("web_research", schedules).map((s) => s.schedule_id), ["a", "b", "c"]);
  assert.deepEqual(schedulesUsing("nothing", schedules), []);
});
