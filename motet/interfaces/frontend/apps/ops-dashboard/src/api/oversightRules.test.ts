/**
 * Motet - Ops Dashboard - Tool policy and approval rules tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-27
 *
 * Description:
 *     Where a rule applies in words, which tool patterns can be rules,
 *     durations in words, and an approver's edits: only changed waiting
 *     calls, an error for text that is not a JSON object.
 *     Run: npx tsx --test src/api/oversightRules.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import {
  type ApprovalCall, approverEdits, commandPatternProblem, decidersText, durationText, editsFrom, ruleWhere, toolPatternProblem,
} from "./oversightRules";

test("a rule applies in a project or everywhere, for an agent or all", () => {
  assert.equal(ruleWhere({}), "every project");
  assert.equal(ruleWhere({ project_id: "default", agent_id: "core.default" }), "project default, agent core.default");
});

test("a rule names a tool, a group or every tool, never a meta tool", () => {
  for (const ok of ["mcp.github.create_issue", "mcp.github.*", "*", "my_bundle.*"]) assert.equal(toolPatternProblem(ok), null);
  for (const bad of ["", "mcp github", "mcp.*.x", "core.tool_call"]) assert.ok(toolPatternProblem(bad));
});

test("durations read in seconds, minutes or hours", () => {
  assert.equal(durationText(40), "40 s");
  assert.equal(durationText(12 * 60), "12 min");
  assert.equal(durationText(3 * 3600), "3 h");
  assert.equal(durationText(null), "—");
});

test("only the waiting calls an approver changed are edits", () => {
  const calls: ApprovalCall[] = [
    { tool_call_id: "a", tool_name: "mcp.github.create_issue", parameters: { title: "x" }, gated: true },
    { tool_call_id: "b", tool_name: "core.web_search", parameters: { query: "q" }, gated: false },
  ];
  assert.deepEqual(editsFrom(calls, { a: '{"title": "x"}' }), { edits: {} });
  assert.deepEqual(editsFrom(calls, { a: '{"title": "y"}', b: '{"query": "z"}' }), { edits: { a: { title: "y" } } });
  assert.ok("error" in editsFrom(calls, { a: "{oops" }));
  assert.ok("error" in editsFrom(calls, { a: "[1]" }));
});

test("a command pattern goes only on core.device_shell, and ask needs one", () => {
  assert.equal(commandPatternProblem("core.device_shell", "git push *", "ask"), null);
  assert.equal(commandPatternProblem("core.device_shell", "", "deny"), null);
  assert.match(commandPatternProblem("core.device_shell", "", "ask") ?? "", /Ask applies to a command pattern/);
  assert.match(commandPatternProblem("mcp.github.*", "git push *", "deny") ?? "", /Only a rule on core.device_shell/);
  assert.match(commandPatternProblem("core.device_shell", "a\nb", "deny") ?? "", /one line/);
});

test("who decides a request, and whether an approver edits it", () => {
  assert.equal(decidersText({ deciders: "approvers" }), "Approvers decide");
  assert.equal(decidersText({ deciders: "person" }), "The person decides (a command on their device)");
  assert.equal(decidersText({ deciders: "person_then_approvers", person_decided_by: "ada" }),
    "The person approved; approvers decide now");
  assert.ok(approverEdits({ deciders: "approvers" }) && approverEdits({ deciders: "person_or_approvers" }));
  assert.ok(!approverEdits({ deciders: "person_then_approvers" }));
});
