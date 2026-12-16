/**
 * Motet - Ops Dashboard - Project Detail Rules Tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-30
 *
 * Description:
 *     Unit tests for a project's detail lines: each counts the project's
 *     own settings beside those for every project, names where it is
 *     changed, and leaves out what was not read.
 *     Run: npx tsx --test src/api/projectDetailRules.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import { projectSettingLines } from "./projectDetailRules";

const at = "2026-10-27T00:00:00Z";
const rule = (id: string, project_id: string | null) =>
  ({ rule_id: id, tool: "core.web_search", effect: "deny" as const, project_id, note: "", created_by: "a", created_at: at });
const grant = (id: string, project_id: string | null) =>
  ({ grant_id: id, principal_id: "p", project_id, assigned_by: "a", assigned_at: at });

test("each line counts the project's own beside every project's, and links where it is changed", () => {
  const lines = projectSettingLines("research", {
    rules: { rules: [rule("1", "research"), rule("2", "research"), rule("3", null), rule("4", "other")], principals: {} },
    approvers: { approvers: [], principals: {} },
    reviewers: { reviewers: [grant("r", "research")], principals: {} },
    factCount: 5,
    fileSharing: "admins",
    workflowSharing: "off",
    agentAccounts: false,
  });
  const by = Object.fromEntries(lines.map((l) => [l.key, l]));
  assert.equal(by.rules.value, "2 rules for this project, 1 rule for every project");
  assert.equal(by.rules.path, "/oversight/tool-policy");
  assert.equal(by.approvers.value, "none: your organization's admins approve");
  assert.equal(by.reviewers.value, "1 reviewer for this project");
  assert.equal(by.facts.value, "5 facts");
  assert.equal(by["file-sharing"].value, "Only admins can share");
  assert.equal(by["workflow-sharing"].value, "No sharing");
  assert.equal(by["agent-accounts"].value, "Off: agents' own code uses no one's accounts");
  assert.deepEqual(lines.map((l) => l.key), ["rules", "approvers", "reviewers", "facts", "file-sharing", "workflow-sharing",
    "agent-accounts"],
    "reads that are missing leave their line out");
  assert.equal(projectSettingLines("research", { agentAccounts: true })[0].value,
    "Members may give agents' own code their accounts");
});

test("provider tools: the project's setting, else the organization's, else the default", () => {
  const settings = (rows: { mode: "allowed" | "denied"; project_id: string | null; agent_id?: string }[]) => ({
    mode: "denied" as const, default_mode: "denied" as const, principals: {},
    settings: rows.map((r, i) => ({ setting_id: String(i), created_by: "a", created_at: at, ...r })),
  });
  const value = (providerTools: ReturnType<typeof settings>) =>
    projectSettingLines("research", { providerTools })[0].value;
  assert.equal(value(settings([])), "denied (the default)");
  assert.equal(value(settings([{ mode: "allowed", project_id: null }])), "allowed (the organization's setting)");
  assert.equal(value(settings([{ mode: "allowed", project_id: null }, { mode: "denied", project_id: "research" }])),
    "denied (set for this project)");
  assert.equal(value(settings([{ mode: "allowed", project_id: "research", agent_id: "bot" }])), "denied (the default)",
    "one agent's setting is not the project's");
});

test("action record: on here, on everywhere, or off", () => {
  const scopes = (rows: { project_id: string | null; retention_days: number }[]) => ({
    admin_data_access: "with_reason", principals: {},
    scopes: rows.map((r, i) => ({ scope_id: String(i), created_by: "a", created_at: at, ...r })),
  });
  const value = (recordScopes: ReturnType<typeof scopes>) => projectSettingLines("research", { recordScopes })[0].value;
  assert.equal(value(scopes([])), "off");
  assert.equal(value(scopes([{ project_id: null, retention_days: 90 }])), "on for every project, kept 90 days");
  assert.equal(value(scopes([{ project_id: "research", retention_days: 30 }])), "on, kept 30 days");
});
