/**
 * Motet - Ops Dashboard - Navigation Model Tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-28
 *
 * Description:
 *     Unit tests for Manage's navigation: who enters, which entries and
 *     tabs each reader sees and in what order, where ``/`` lands them,
 *     where routes from before the tabs went, the entry and tab a location
 *     belongs to, and which routes an approver or reviewer may open.
 *     Run: npx tsx --test src/layout/navModel.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import {
  DETAIL_ROUTES,
  MOVED_ROUTES,
  NAV_GROUPS,
  NO_READER,
  entersManage,
  entryItemLabel,
  entryKeyOf,
  landingPath,
  manageReader,
  movedRoute,
  opensPage,
  tabPathOf,
  visibleEntry,
  visibleNav,
  type ManageReader,
} from "./navModel";

const operator = manageReader({ platformAdmin: true, tenantAdmin: true });
const admin = manageReader({ platformAdmin: false, tenantAdmin: true });
const approver = manageReader({ platformAdmin: false, tenantAdmin: false }, [{ kind: "approver" }]);
const reviewer = manageReader({ platformAdmin: false, tenantAdmin: false }, [{ kind: "reviewer" }]);
const both = manageReader({ platformAdmin: false, tenantAdmin: false }, [{ kind: "reviewer" }, { kind: "approver" }]);
const member = manageReader({ platformAdmin: false, tenantAdmin: false }, [{ kind: "case_access" }]);

const entries = (reader: ManageReader) => visibleNav(reader).flatMap((g) => g.entries.map((e) => e.key));
const tabs = (reader: ManageReader, key: string) => visibleEntry(reader, key)?.pages.map((p) => p.path) ?? [];

test("who enters Manage: the platform role, an organization's admin, an approver or a reviewer", () => {
  assert.equal(entersManage(operator), true);
  assert.equal(entersManage(admin), true);
  assert.equal(entersManage(approver), true);
  assert.equal(entersManage(reviewer), true);
  assert.equal(entersManage(member), false, "a case grant alone does not open Manage");
  assert.equal(entersManage(NO_READER), false);
});

test("an organization's admin sees the eleven entries, each with its tabs, and no operator group", () => {
  assert.deepEqual(entries(admin), [
    "home", "activity", "oversight", "privacy", "agents", "automations", "tools", "data", "credentials", "cost",
    "organization",
  ]);
  assert.deepEqual(tabs(admin, "activity"),
    ["/activity/runs", "/activity/logs", "/activity/audit", "/activity/agent-actions"]);
  assert.deepEqual(tabs(admin, "oversight"),
    ["/oversight/approvals", "/oversight/tool-policy", "/oversight/checks", "/oversight/action-record"]);
  assert.deepEqual(tabs(admin, "cost"), ["/cost", "/cost/compute", "/cost/calls", "/cost/budgets"]);
  assert.deepEqual(tabs(admin, "organization"), ["/organization", "/organization/people", "/organization/settings"]);
  assert.equal(visibleEntry(admin, "infrastructure"), undefined);
});

test("the platform role also gets the Platform operator group", () => {
  const groups = visibleNav(operator);
  assert.deepEqual(groups.map((g) => g.label), [null, "Platform operator"]);
  assert.deepEqual(groups[1].entries.map((e) => e.key), ["infrastructure", "organizations"]);
  assert.deepEqual(tabs(operator, "infrastructure"), [
    "/infrastructure/seats", "/infrastructure/hosts", "/infrastructure/snapshots", "/infrastructure/instance-managers",
    "/infrastructure/workspaces",
    "/infrastructure/model-profile",
  ]);
});

test("an approver or reviewer who is not an admin sees only their tab, named for itself", () => {
  assert.deepEqual(entries(approver), ["oversight"]);
  assert.deepEqual(tabs(approver, "oversight"), ["/oversight/approvals"]);
  assert.equal(entryItemLabel(visibleEntry(approver, "oversight")!), "Approvals");
  assert.deepEqual(entries(reviewer), ["activity"]);
  assert.deepEqual(tabs(reviewer, "activity"), ["/activity/agent-actions"]);
  assert.deepEqual(entries(both), ["activity", "oversight"]);
  assert.equal(entryItemLabel(visibleEntry(admin, "cost")!), "Cost");
});

test("landing: Home for an admin, Seats for the platform role, the inbox for an approver", () => {
  assert.equal(landingPath(admin), "/home");
  assert.equal(landingPath(operator), "/infrastructure/seats");
  assert.equal(landingPath(approver), "/oversight/approvals");
  assert.equal(landingPath(both), "/oversight/approvals");
  assert.equal(landingPath(reviewer), "/activity/agent-actions");
  assert.equal(landingPath(member), null);
});

test("routes from before the tabs go to their tab, with their query", () => {
  assert.deepEqual(movedRoute("/tasks", "?tenant=acme"), { pathname: "/activity/runs", search: "?tenant=acme" });
  assert.deepEqual(movedRoute("/audit", "?view=access&tenant=acme"),
    { pathname: "/activity/audit", search: "?view=access&tenant=acme" });
  assert.deepEqual(movedRoute("/agent-actions", "?conversation=c1"),
    { pathname: "/activity/agent-actions", search: "?conversation=c1" });
  assert.deepEqual(movedRoute("/models", "?tab=providers&tenant=acme"),
    { pathname: "/credentials/model-keys", search: "?tenant=acme" });
  assert.deepEqual(movedRoute("/models", "?tab=profile"), { pathname: "/infrastructure/model-profile", search: "" });
  assert.deepEqual(movedRoute("/models"), { pathname: "/agents/models", search: "" });
  assert.equal(movedRoute("/activity/runs"), null);
  const pages = new Set(NAV_GROUPS.flatMap((g) => g.entries.flatMap((e) => e.pages.map((p) => p.path))));
  for (const [old, now] of Object.entries(MOVED_ROUTES)) assert.ok(pages.has(now), `${old} goes to a page (${now})`);
  for (const [detail, owner] of Object.entries(DETAIL_ROUTES)) assert.ok(pages.has(owner), `${detail} belongs to ${owner}`);
});

test("every route Manage had before the tabs still has a home", () => {
  const before = [
    "/agents", "/seats", "/instance-managers", "/mcp-servers", "/workspaces", "/tasks", "/schedules", "/handlers",
    "/audit", "/cases", "/support", "/approvals", "/agent-actions", "/logs", "/memory", "/vault", "/artifacts",
    "/conversations", "/organization", "/privacy", "/tool-policy", "/checks", "/organizations", "/bundles",
    "/commands", "/tools", "/skills", "/surfaces", "/workflows", "/models", "/cost", "/home", "/task-flow",
  ];
  for (const route of before) assert.notEqual(entryKeyOf(route), null, `${route} belongs to an entry`);
});

test("the entry and tab a location belongs to", () => {
  assert.equal(entryKeyOf("/activity"), "activity");
  assert.equal(entryKeyOf("/task-flow"), "activity");
  assert.equal(tabPathOf("/task-flow"), "/activity/runs");
  assert.equal(entryKeyOf("/organization/projects/research"), "organization");
  assert.equal(tabPathOf("/organization/projects/research"), "/organization");
  assert.equal(tabPathOf("/organization/settings"), "/organization/settings");
  assert.equal(tabPathOf("/organization/people"), "/organization/people");
  assert.equal(tabPathOf("/privacy/cases"), "/privacy/cases");
  assert.equal(entryKeyOf("/tasks"), "activity", "a route from before the tabs");
  assert.equal(entryKeyOf("/developer-docs/intro"), null);
});

test("an approver or reviewer opens only their pages and the help pages; admins keep every route", () => {
  assert.equal(opensPage(approver, "/oversight/approvals"), true);
  assert.equal(opensPage(approver, "/oversight"), true, "the entry's own route picks their tab");
  assert.equal(opensPage(approver, "/approvals"), true, "the link in an older notification");
  assert.equal(opensPage(approver, "/oversight/tool-policy"), false);
  assert.equal(opensPage(approver, "/activity/runs"), false);
  assert.equal(opensPage(reviewer, "/activity/agent-actions"), true);
  assert.equal(opensPage(reviewer, "/activity"), true);
  assert.equal(opensPage(reviewer, "/developer-docs/getting-started"), true);
  assert.equal(opensPage(admin, "/infrastructure/seats"), true, "the page's own gate decides, as before");
});
