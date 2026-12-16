/**
 * Motet - Ops Dashboard - Privacy page rule tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-07
 *
 * Description:
 *     Unit tests for Manage › Privacy's rules: a project's file sharing in
 *     words, how long a record is kept in words, and deleting all of a
 *     person's data (the form's checks, the request body, the confirmation
 *     and the typed name that confirms it, and the counts in words).
 *     Run: npx tsx --test src/api/privacyRules.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import {
  DELETE_ALL_DEFAULT,
  retentionDaysProblem,
  retentionEditable,
  deleteAllBody,
  deleteAllConfirmation,
  deleteAllConfirmed,
  deleteAllProblem,
  deleteAllResult,
  deleteAllWhat,
  fileSharingLabel,
  retentionPeriod,
  workflowSharingLabel,
} from "./privacyRules";

test("file sharing reads in words; unset is members", () => {
  assert.equal(fileSharingLabel("members"), "Members can share their files");
  assert.equal(fileSharingLabel("admins"), "Only admins can share");
  assert.equal(fileSharingLabel("off"), "No sharing");
  assert.equal(fileSharingLabel(undefined), "Members can share their files");
  assert.equal(fileSharingLabel("custom"), "custom");
});

test("workflow sharing reads in words; unset is members", () => {
  assert.equal(workflowSharingLabel("members"), "Members can share their workflows");
  assert.equal(workflowSharingLabel("admins"), "Only admins can share");
  assert.equal(workflowSharingLabel(null), "Members can share their workflows");
});

test("a retention period reads in words; none is until deleted", () => {
  assert.equal(retentionPeriod(null), "Until deleted");
  assert.equal(retentionPeriod(undefined), "Until deleted");
  assert.equal(retentionPeriod(0), "Until deleted");
  assert.equal(retentionPeriod(1), "1 day");
  assert.equal(retentionPeriod(90), "90 days");
  assert.equal(retentionPeriod(365), "365 days (1 year)");
  assert.equal(retentionPeriod(730), "730 days (2 years)");
});

const NONE = { files: false, conversations: false, facts: false, accounts: false, audit: false };

test("everything is chosen by default, and what is deleted reads as a list", () => {
  assert.deepEqual(DELETE_ALL_DEFAULT, { files: true, conversations: true, facts: true, accounts: true, audit: true });
  assert.equal(deleteAllWhat(DELETE_ALL_DEFAULT), "files, conversations, memory facts and connected accounts");
  assert.equal(deleteAllWhat({ ...NONE, files: true, facts: true }), "files and memory facts");
  assert.equal(deleteAllWhat({ ...NONE, conversations: true, audit: true }), "conversations");
  assert.equal(deleteAllWhat({ ...NONE, accounts: true }), "connected accounts");
});

test("the form needs a person, something chosen and a reason of 5 to 500 characters", () => {
  assert.equal(deleteAllProblem(null, DELETE_ALL_DEFAULT, "Account closed"), "Choose the person");
  assert.equal(
    deleteAllProblem("ada", NONE, "Account closed"),
    "Choose what to delete",
  );
  assert.equal(deleteAllProblem("ada", { ...NONE, audit: true }, "Account closed"), null);
  assert.equal(deleteAllProblem("ada", { ...NONE, accounts: true }, "Account closed"), null);
  assert.match(deleteAllProblem("ada", DELETE_ALL_DEFAULT, "  hi  ") ?? "", /reason of 5 to 500/);
  assert.match(deleteAllProblem("ada", DELETE_ALL_DEFAULT, "x".repeat(501)) ?? "", /reason/);
  assert.equal(deleteAllProblem("ada", DELETE_ALL_DEFAULT, "Account closed"), null);
});

test("the body sends the trimmed reason and the choice", () => {
  assert.deepEqual(
    deleteAllBody({ ...NONE, files: true, facts: true }, "  Account closed, ticket 91 "),
    { reason: "Account closed, ticket 91", files: true, conversations: false, facts: true, accounts: false, audit: false },
  );
});

test("the confirmation names the person, what and where, that it cannot be undone and is recorded", () => {
  const text = deleteAllConfirmation("Ada Lovelace", "research", DELETE_ALL_DEFAULT);
  assert.match(text, /all of Ada Lovelace's files, conversations, memory facts and connected accounts in project research/);
  assert.match(text, /cannot be undone/);
  assert.match(text, /Audit records/);
  assert.match(text, /Ada Lovelace's id on the Audit rows in project research so far, this one included, is replaced/);
  const filesOnly = deleteAllConfirmation("Ada", null, { ...NONE, files: true });
  assert.match(filesOnly, /Ada's files in your project/);
  assert.doesNotMatch(filesOnly, /stand-in/);
  const auditOnly = deleteAllConfirmation("Ada", "research", { ...NONE, audit: true });
  assert.doesNotMatch(auditOnly, /This deletes/);
  assert.match(auditOnly, /^Ada's id on the Audit rows/);
});

test("typing the person's name confirms, ignoring case and outer spaces", () => {
  assert.equal(deleteAllConfirmed("  ada lovelace ", "Ada Lovelace"), true);
  assert.equal(deleteAllConfirmed("Ada", "Ada Lovelace"), false);
  assert.equal(deleteAllConfirmed("", ""), false);
});

test("the counts read in words, naming only what was chosen and any file that failed", () => {
  const result = {
    person_id: "ada", files_deleted: 3, files_failed: 0, conversations_deleted: 1, conversations_failed: 0, facts_deleted: 0,
    accounts_removed: 2, accounts_failed: 0, audit_redacted: true, redacted_id: "redacted-abc",
  };
  assert.equal(
    deleteAllResult(result, "Ada", DELETE_ALL_DEFAULT),
    "Deleted 3 files, 1 conversation, 0 memory facts and 2 connected accounts of Ada. " +
      "Their id on the Audit rows is being replaced with redacted-abc.",
  );
  assert.equal(
    deleteAllResult({ ...result, files_failed: 1 }, "Ada", { ...NONE, files: true }),
    "Deleted 3 files of Ada. 1 file could not be deleted; try again.",
  );
  assert.equal(
    deleteAllResult(
      { ...result, files_failed: 1, conversations_failed: 2, accounts_failed: 1, audit_redacted: false }, "Ada", DELETE_ALL_DEFAULT,
    ),
    "Deleted 3 files, 1 conversation, 0 memory facts and 2 connected accounts of Ada. " +
      "1 file, 2 conversations and 1 connected account could not be deleted; try again. " +
      "Their id on the Audit rows could not be replaced; try again.",
  );
});

test("only a row with bounds is the admin's to change, within them or the platform's default", () => {
  const audit = { store: "audit_record", label: "Audit record", days: 365, set_by: "", min_days: 30, max_days: 730, default_days: 365 };
  const files = { store: "files", label: "Files", days: null, set_by: "" };
  assert.equal(retentionEditable(audit), true);
  assert.equal(retentionEditable(files), false);
  assert.equal(retentionDaysProblem(audit, null), null);
  assert.equal(retentionDaysProblem(audit, 0), null);
  assert.equal(retentionDaysProblem(audit, 30), null);
  assert.equal(retentionDaysProblem(audit, 730), null);
  assert.match(retentionDaysProblem(audit, 29) ?? "", /30 to 730 days/);
  assert.match(retentionDaysProblem(audit, 731) ?? "", /30 to 730 days/);
  assert.match(retentionDaysProblem(audit, 45.5) ?? "", /30 to 730 days/);
});
