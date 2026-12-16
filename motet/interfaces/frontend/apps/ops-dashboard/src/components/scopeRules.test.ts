/**
 * Motet - Ops Dashboard - Scope Rules Tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-08
 *
 * Description:
 *     Unit tests for Manage's role rules: who gets which header controls,
 *     when a tenant admin sees the project selector, the "Viewing:" text
 *     the suggested project id, and the organization a created project is
 *     put in, and the scope the shell holds across locations that do not
 *     name one.
 *     Run: npx tsx --test src/components/scopeRules.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import {
  PROJECT_ID_PATTERN,
  activeProjects,
  manageRole,
  organizationOptionLabel,
  projectIdFromName,
  scopeFromUrl,
  showsProjectPicker,
  viewingLabel,
  withProject,
  withScopeParams,
} from "./scopeRules";
import type { TenantInfo } from "../api/tenants";

const acme: TenantInfo = {
  id: "acme",
  name: "Acme Corp",
  projects: [
    { id: "default", name: "Default", tenant_id: "acme", status: "active" },
    { id: "research", name: "Research", tenant_id: "acme", status: "active" },
    { id: "old", name: "Old", tenant_id: "acme", status: "disabled" },
  ],
};
const solo: TenantInfo = {
  id: "solo",
  name: "solo",
  projects: [
    { id: "default", name: "Default", tenant_id: "solo", status: "active" },
    { id: "gone", name: "Gone", tenant_id: "solo", status: "disabled" },
  ],
};

test("manageRole: platform admin, tenant admin, everyone else", () => {
  assert.equal(manageRole({ platformAdmin: true, tenantAdmin: true }), "platform");
  assert.equal(manageRole({ platformAdmin: false, tenantAdmin: true }), "tenant");
  assert.equal(manageRole({ platformAdmin: false, tenantAdmin: false }), "none");
});

test("activeProjects leaves disabled projects out", () => {
  assert.deepEqual(activeProjects(acme).map((p) => p.id), ["default", "research"]);
  assert.deepEqual(activeProjects(undefined), []);
});

test("a tenant admin sees the project selector only with more than one active project", () => {
  assert.equal(showsProjectPicker("tenant", activeProjects(acme)), true);
  assert.equal(showsProjectPicker("tenant", activeProjects(solo)), false);
  assert.equal(showsProjectPicker("platform", activeProjects(solo)), true);
  assert.equal(showsProjectPicker("none", activeProjects(acme)), false);
});

test("organization labels carry the tenant id only when the name hides it", () => {
  assert.equal(organizationOptionLabel(acme), "Acme Corp (acme)");
  assert.equal(organizationOptionLabel(solo), "solo");
  assert.equal(organizationOptionLabel({ id: "x", name: "" }), "x");
});

test("viewingLabel names the organization and project the pages act on", () => {
  const tenants = [acme, solo];
  assert.equal(viewingLabel({ tenantId: null, projectId: null }, tenants), "All organizations");
  assert.equal(viewingLabel({ tenantId: "acme", projectId: null }, tenants), "Acme Corp");
  assert.equal(viewingLabel({ tenantId: "acme", projectId: "research" }, tenants), "Acme Corp / Research");
  assert.equal(viewingLabel({ tenantId: "ghost", projectId: "p" }, tenants), "ghost / p");
});

test("projectIdFromName makes a catalog slug", () => {
  assert.equal(projectIdFromName("Research US"), "research-us");
  assert.equal(projectIdFromName("  Café — Ops!  "), "cafe-ops");
  assert.equal(projectIdFromName("--Q3 2026--"), "q3-2026");
  assert.equal(projectIdFromName("!!!"), "");
  const long = projectIdFromName("a".repeat(80));
  assert.equal(long.length, 63);
  for (const name of ["Research US", "  Café — Ops!  ", "--Q3 2026--", "a".repeat(80)]) {
    assert.match(projectIdFromName(name), PROJECT_ID_PATTERN);
  }
});

test("withProject shows a created or changed project in its organization at once", () => {
  const created = { id: "beta", name: "Beta", tenant_id: "acme", status: "active" };
  const org = { id: "acme", name: "Acme", projects: [
    { id: "default", name: "Default", tenant_id: "acme", status: "active" },
    { id: "zeta", name: "Zeta", tenant_id: "acme", status: "active" },
  ] };
  assert.deepEqual(withProject(org, created)?.projects?.map((p) => p.id), ["beta", "default", "zeta"]);
  const disabled = { ...org.projects[1], status: "disabled" };
  assert.deepEqual(withProject(org, disabled)?.projects?.map((p) => [p.id, p.status]), [
    ["default", "active"], ["zeta", "disabled"],
  ]);
  assert.equal(org.projects.length, 2, "the cached organization is not changed in place");
  assert.equal(withProject(undefined, created), undefined);
});

test("scopeFromUrl: a location names a scope only with tenant or project in its query", () => {
  assert.equal(scopeFromUrl(""), null);
  assert.equal(scopeFromUrl("?taskId=t-1"), null, "a Task Flow link from Audit that carries no scope");
  assert.deepEqual(scopeFromUrl("?tenant=acme&view=access"), { tenantId: "acme", projectId: null });
  assert.deepEqual(scopeFromUrl("?tenant=acme&project=research"), { tenantId: "acme", projectId: "research" });
  assert.deepEqual(scopeFromUrl(new URLSearchParams("project=research")), { tenantId: null, projectId: "research" });
});

test("withScopeParams gives a location the held scope back and keeps its own parameters", () => {
  const held = { tenantId: "acme", projectId: "research" };
  assert.equal(withScopeParams("taskId=t-1", held), "taskId=t-1&tenant=acme&project=research");
  assert.equal(withScopeParams("?tenant=globex&tab=providers", { tenantId: "acme", projectId: null }),
    "tab=providers&tenant=acme");
  assert.equal(withScopeParams("tenant=acme&project=x", { tenantId: null, projectId: null }), "",
    "All organizations clears both");
});

test("the organization in the address's path is not repeated in the query", () => {
  assert.equal(withScopeParams("", { tenantId: "acme", projectId: null }, "acme"), "");
  assert.equal(withScopeParams("tab=x", { tenantId: "acme", projectId: "research" }, "acme"), "tab=x&project=research");
  assert.equal(withScopeParams("", { tenantId: "acme", projectId: null }, "operator"), "tenant=acme",
    "staff viewing another organization keep it in the address");
  assert.deepEqual(scopeFromUrl("?project=research", "acme"), { tenantId: "acme", projectId: "research" });
  assert.deepEqual(scopeFromUrl("?tenant=globex", "operator"), { tenantId: "globex", projectId: null });
  assert.equal(scopeFromUrl("?tab=x", "acme"), null);
});
