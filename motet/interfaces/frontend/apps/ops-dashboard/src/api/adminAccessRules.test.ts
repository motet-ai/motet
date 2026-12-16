/**
 * Motet - Ops Dashboard - Admin access rule tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-25
 *
 * Description:
 *     Unit tests for what an admin's dialog asks before it reads or
 *     deletes another person's item (nothing, the covering case, a reason,
 *     or nothing possible under ``off``), the request body it sends, the
 *     case list helpers, the Open case form checks and the setting's
 *     labels and change warning, and how a refusal's code (never its
 *     message) changes what the dialog asks for.
 *     Run: npx tsx --test src/api/adminAccessRules.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import {
  diagnosticsScope,
  diagnosticsStatus,
  accessBody,
  accessNeed,
  adminDataAccessLabel,
  caseAuditPath,
  caseCoverage,
  caseFormProblem,
  caseOpenBody,
  caseRecordPath,
  caseStatus,
  coveringCase,
  needAfterRefusal,
  parseAdminDataAccess,
  refusalCode,
  reasonReady,
  reasonValid,
  settingChangeWarning,
  type CaseView,
} from "./adminAccessRules";

function aCase(patch: Partial<CaseView> = {}): CaseView {
  return {
    case_id: "case-1",
    name: "Departure: Ada",
    reason: "HR ticket 88",
    holder_id: "admin-1",
    people: ["ada"],
    project_id: null,
    starts_at: "2026-10-20T10:00:00Z",
    ends_at: "2026-10-27T10:00:00Z",
    ended_at: null,
    open: true,
    yours: true,
    ...patch,
  };
}

test("the caller's own item and a shared file need nothing", () => {
  assert.deepEqual(accessNeed({ owned: true, setting: "off" }), { kind: "none", why: "owner" });
  assert.deepEqual(accessNeed({ shared: true, setting: "with_reason" }), { kind: "none", why: "shared" });
});

test("another person's private item needs the covering case, else a reason, and nothing works under off", () => {
  const c = aCase();
  assert.deepEqual(accessNeed({ setting: "with_reason", covering: c }), { kind: "case", case: c });
  assert.deepEqual(accessNeed({ setting: "with_reason", covering: null }), { kind: "reason" });
  assert.deepEqual(accessNeed({ setting: null }), { kind: "reason" });
  assert.deepEqual(accessNeed({ setting: "off", covering: c }), { kind: "off" });
});

test("only an open case the caller holds covers: another admin's case does not", () => {
  assert.equal(coveringCase([aCase({ yours: false }), aCase({ open: false })]), null);
  const mine = aCase({ case_id: "case-2" });
  assert.equal(coveringCase([aCase({ yours: false }), mine])?.case_id, "case-2");
  assert.equal(coveringCase(undefined), null);
});

test("a reason is required only when the need is a reason, and sent only then", () => {
  assert.equal(reasonReady({ kind: "reason" }, "abc"), false);
  assert.equal(reasonReady({ kind: "reason" }, "   ticket 4411  "), true);
  assert.equal(reasonReady({ kind: "reason" }, "x".repeat(501)), false);
  assert.equal(reasonReady({ kind: "case", case: aCase() }, ""), true);
  assert.equal(reasonReady({ kind: "none", why: "owner" }, ""), true);
  assert.equal(reasonReady({ kind: "off" }, "a good reason"), false);
  assert.deepEqual(accessBody({ kind: "reason" }, "  ticket 4411 "), { reason: "ticket 4411" });
  assert.deepEqual(accessBody({ kind: "case", case: aCase() }, "typed anyway"), {});
  assert.deepEqual(accessBody({ kind: "none", why: "shared" }, ""), {});
});

test("reason bounds match the API after trimming", () => {
  assert.equal(reasonValid("    a   "), false);
  assert.equal(reasonValid("12345"), true);
  assert.equal(reasonValid("x".repeat(500)), true);
});

test("a case's status: open, closed early, or ended", () => {
  assert.equal(caseStatus(aCase()), "open");
  assert.equal(caseStatus(aCase({ open: false, ended_at: "2026-10-21T00:00:00Z" })), "closed");
  assert.equal(caseStatus(aCase({ open: false })), "ended");
});

test("who a case covers, in words", () => {
  const names: Record<string, string> = { ada: "Ada Lovelace" };
  const nameOf = (id: string) => names[id] ?? id;
  assert.equal(caseCoverage(aCase({ people: ["ada", "bob"] }), nameOf), "Ada Lovelace, bob");
  assert.equal(caseCoverage(aCase({ people: [], project_id: "research" }), nameOf), "Everyone in project research");
});

test("a case links to Audit's access view and to its full record, keeping the scope", () => {
  const scope = { tenantId: "acme", projectId: null };
  assert.equal(caseAuditPath(scope, "case-1"), "/activity/audit?tenant=acme&view=access&grantId=case-1");
  assert.equal(caseRecordPath(scope, "case-1"), "/activity/audit?tenant=acme&grantId=case-1");
});

test("the Open case form needs a name, a reason, whom it covers and 1 to 30 days", () => {
  const ok = { name: "Departure", reason: "HR ticket 88", covers: "people" as const, people: ["ada"], days: 7 };
  assert.equal(caseFormProblem(ok), null);
  assert.match(caseFormProblem({ ...ok, name: "  " }) ?? "", /Name/);
  assert.match(caseFormProblem({ ...ok, reason: "hr" }) ?? "", /reason/);
  assert.match(caseFormProblem({ ...ok, people: [] }) ?? "", /people/);
  assert.match(caseFormProblem({ ...ok, covers: "project", projectId: null }) ?? "", /project/);
  assert.equal(caseFormProblem({ ...ok, covers: "project", projectId: "research" }), null);
  assert.match(caseFormProblem({ ...ok, days: 31 }) ?? "", /30 days/);
  assert.match(caseFormProblem({ ...ok, days: 0 }) ?? "", /30 days/);
});

test("the Open case body names people or the project, not both", () => {
  assert.deepEqual(
    caseOpenBody({ name: " Departure ", reason: " HR ticket 88 ", covers: "people", people: ["ada"], projectId: "p", days: 3 }),
    { name: "Departure", reason: "HR ticket 88", days: 3, access: true, people: ["ada"] },
  );
  assert.deepEqual(caseOpenBody({ name: "Audit", reason: "Quarterly review", covers: "project", projectId: "research" }), {
    name: "Audit",
    reason: "Quarterly review",
    days: 7,
    access: true,
    project_id: "research",
  });
});

test("a case has access, diagnostics or both; diagnostics lasts 1 to 168 hours", () => {
  const ok = { name: "Slow turns", reason: "Ticket 92, slow turns", covers: "project" as const, projectId: "default" };
  assert.match(caseFormProblem({ ...ok, access: false }) ?? "", /access, diagnostics or both/);
  assert.equal(caseFormProblem({ ...ok, access: false, diagnosticsHours: 24 }), null);
  assert.match(caseFormProblem({ ...ok, diagnosticsHours: 169 }) ?? "", /1 to 168 hours/);
  assert.deepEqual(caseOpenBody({ ...ok, access: false, diagnosticsHours: 24 }), {
    name: "Slow turns", reason: "Ticket 92, slow turns", days: 7, access: false, diagnostics_hours: 24,
    project_id: "default",
  });
  assert.equal(diagnosticsScope({ project_id: null }), "Every command in the organization");
  assert.equal(diagnosticsScope({ project_id: "default" }), "Every command in project default");
  assert.equal(diagnosticsStatus({ open: true, ended_at: null }), "recording");
  assert.equal(diagnosticsStatus({ open: false, ended_at: "2026-10-25T00:00:00Z" }), "ended");
  assert.equal(diagnosticsStatus({ open: false, ended_at: null }), "expired");
});

test("the setting reads with_reason unless it is off, and its change warning names what happens", () => {
  assert.equal(parseAdminDataAccess("off"), "off");
  assert.equal(parseAdminDataAccess(undefined), "with_reason");
  assert.equal(parseAdminDataAccess("unexpected"), "with_reason");
  assert.equal(adminDataAccessLabel("off"), "Off");
  assert.match(settingChangeWarning("with_reason", "off"), /no longer/);
  assert.match(settingChangeWarning("with_reason", "off"), /recorded in Audit/);
  assert.match(settingChangeWarning("off", "with_reason"), /again/);
  assert.match(settingChangeWarning("off", "with_reason"), /members see the new mode/);
});

test("a refusal is read from its code on a 403, never from its message", () => {
  assert.equal(refusalCode({ status: 403, code: "reason_needed", message: "..." }), "reason_needed");
  assert.equal(refusalCode({ status: 403, code: "admin_access_off" }), "admin_access_off");
  assert.equal(refusalCode({ status: 403, message: "This organization's admin data access is off" }), null);
  assert.equal(refusalCode({ status: 404, code: "reason_needed" }), null);
  assert.equal(refusalCode({ status: 403, code: "access_denied" }), null);
  assert.equal(refusalCode(new Error("network")), null);
  assert.equal(refusalCode(null), null);
});

test("after a refusal the dialog asks for a reason, or says the setting is off", () => {
  const c = aCase();
  assert.deepEqual(needAfterRefusal({ kind: "case", case: c }, "reason_needed"), { kind: "reason" });
  assert.deepEqual(needAfterRefusal({ kind: "none", why: "shared" }, "reason_needed"), { kind: "reason" });
  assert.deepEqual(needAfterRefusal({ kind: "case", case: c }, "admin_access_off"), { kind: "off" });
  assert.deepEqual(needAfterRefusal({ kind: "off" }, "reason_needed"), { kind: "off" });
  assert.deepEqual(needAfterRefusal({ kind: "case", case: c }, null), { kind: "case", case: c });
});
