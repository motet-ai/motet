/**
 * Motet - Ops Dashboard - Memory fact rules tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-24
 *
 * Description:
 *     Unit tests for Manage › Memory's pure helpers: the project's totals
 *     from the fact summary, count tags ordered largest first, kind and
 *     source labels, the Audit link to a person's memory actions, the
 *     export file name, and a bundle's
 *     project facts (writer, group, bundles, Audit rows and link).
 *     Run: npx tsx --test src/api/memoryFactRules.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import {
  FACT_KINDS,
  MEMORY_EXPORT_ACTION,
  MEMORY_FORGET_ACTION,
  MEMORY_VIEW_ACTION,
  countEntries,
  exportFileName,
  kindLabel,
  memoryActionLabel,
  memoryAuditPath,
  PROJECT_FACT_APPROVED_ACTION,
  PROJECT_FACT_WRITTEN_ACTION,
  bundleFactsAuditPath,
  factBundles,
  projectFactAuditBundle,
  projectFactGroup,
  projectFactWriter,
  projectTotals,
  sourceLabel,
  sourceShort,
  type PersonFactSummary,
} from "./memoryFactRules";

function person(id: string, current: number, superseded: number, lastAt: string | null): PersonFactSummary {
  return {
    principal_id: id,
    total: current + superseded,
    current,
    held: 0,
    superseded,
    kinds: {},
    sources: {},
    first_at: null,
    last_at: lastAt,
  };
}

test("totals add up people's facts and count current project facts", () => {
  const totals = projectTotals({
    people: [person("u-1", 4, 1, "2026-10-10T09:00:00Z"), person("u-2", 2, 0, "2026-10-11T09:00:00Z")],
    project: { total: 3, current: 2, held: 0, superseded: 1, kinds: {}, sources: {}, last_at: "2026-10-09T09:00:00Z" },
  });
  assert.deepEqual(totals, {
    people: 2,
    total: 7,
    current: 6,
    superseded: 1,
    projectFacts: 2,
    lastAt: "2026-10-11T09:00:00Z",
  });
});

test("totals of an empty project are zero, last updated from project facts or none", () => {
  const empty = projectTotals({ people: [], project: { total: 0, current: 0, held: 0, superseded: 0, kinds: {}, sources: {} } });
  assert.equal(empty.people, 0);
  assert.equal(empty.current, 0);
  assert.equal(empty.lastAt, null);
});

test("count tags run largest first, ties in vocabulary order, zeros dropped", () => {
  const entries = countEntries({ knowledge: 2, preference: 2, profile: 5, plan: 0, custom: 2 }, FACT_KINDS);
  assert.deepEqual(entries, [
    ["profile", 5],
    ["preference", 2],
    ["knowledge", 2],
    ["custom", 2],
  ]);
});

test("labels are plain words; an unknown value is shown as sent", () => {
  assert.equal(kindLabel("preference"), "Preference");
  assert.equal(kindLabel("mood"), "mood");
  assert.equal(sourceLabel("user_stated"), "Said by the person");
  assert.equal(sourceShort("tool_result"), "Tool");
  assert.equal(sourceShort("rumour"), "rumour");
});

test("the Audit link filters to the person, the action and keeps the scope", () => {
  const path = memoryAuditPath({ tenantId: "acme", projectId: "default" }, "u 1", MEMORY_VIEW_ACTION);
  const [route, query] = path.split("?");
  assert.equal(route, "/activity/audit");
  const params = new URLSearchParams(query);
  assert.equal(params.get("tenant"), "acme");
  assert.equal(params.get("project"), "default");
  assert.equal(params.get("view"), "access");
  assert.equal(params.get("subjectId"), "u 1");
  assert.equal(params.get("commandType"), "api.memory_view");
  const any = new URLSearchParams(memoryAuditPath({ tenantId: null, projectId: null }, "u-1").split("?")[1]);
  assert.equal(any.get("commandType"), null);
  assert.equal(any.get("tenant"), null);
});

test("the Audit link names the organization even when the page's URL has none (G118)", () => {
  const params = new URLSearchParams(
    memoryAuditPath({ tenantId: null, projectId: null }, "u-1", MEMORY_VIEW_ACTION, "acme").split("?")[1],
  );
  assert.equal(params.get("tenant"), "acme");
  assert.equal(params.get("subjectId"), "u-1");
  const chosen = new URLSearchParams(
    memoryAuditPath({ tenantId: "globex", projectId: null }, "u-1", undefined, "acme").split("?")[1],
  );
  assert.equal(chosen.get("tenant"), "globex"); // the organization the admin picked wins
});

test("memory actions have labels", () => {
  assert.equal(memoryActionLabel(MEMORY_VIEW_ACTION), "Viewed facts");
  assert.equal(memoryActionLabel(MEMORY_EXPORT_ACTION), "Exported facts");
  assert.equal(memoryActionLabel(MEMORY_FORGET_ACTION), "Forgot facts");
  assert.equal(memoryActionLabel("core.agent_turn"), null);
});

test("the export file name is safe and dated", () => {
  assert.equal(
    exportFileName({
      tenant_id: "acme",
      project_id: "default",
      principal_id: "user/../x y",
      exported_at: "2026-10-12T14:03:00Z",
    }),
    "memory-acme-default-user_.._x_y-2026-10-12.json",
  );
});

test("a bundle's project fact names its bundle, waits for review while held, and links to its Audit rows", () => {
  assert.equal(projectFactWriter({ source: "bundle", bundle_id: "acme-crm" }), "Bundle acme-crm");
  assert.equal(projectFactWriter({ source: "admin", bundle_id: null }), "Admin");
  assert.equal(projectFactGroup({ status: "held" }), "review");
  assert.equal(projectFactGroup({ status: "current" }), "current");
  assert.equal(projectFactGroup({ status: "superseded" }), "superseded");
  assert.deepEqual(factBundles([{ bundle_id: "pager" }, { bundle_id: null }, { bundle_id: "acme-crm" }, { bundle_id: "pager" }]), [
    "acme-crm",
    "pager",
  ]);
  assert.equal(projectFactAuditBundle("bundle:acme-crm"), "acme-crm");
  assert.equal(projectFactAuditBundle("principal:u-1"), null);
  assert.equal(memoryActionLabel(PROJECT_FACT_WRITTEN_ACTION), "Bundle wrote a project fact");
  assert.equal(memoryActionLabel(PROJECT_FACT_APPROVED_ACTION), "Approved a bundle's project fact");
  assert.equal(sourceShort("bundle"), "Bundle");
  const path = bundleFactsAuditPath({ tenantId: null, projectId: "default" } as never, "acme-crm", "acme");
  assert.ok(path.startsWith("/activity/audit") && path.includes("taskId=bundle%3Aacme-crm"), path);
});
