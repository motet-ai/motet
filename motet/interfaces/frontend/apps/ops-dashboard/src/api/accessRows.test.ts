/**
 * Motet - Ops Dashboard - Access row tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-24
 *
 * Description:
 *     Unit tests for how Manage labels an access row: its basis, its
 *     action (files, memories, conversations, searches inside a case,
 *     deleting a person's data), the kind of item it read, and the page its
 *     person links to.
 *     Run: npx tsx --test src/api/accessRows.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import {
  CONVERSATION_DELETE_ACTION,
  CONVERSATION_EXPORT_ACTION,
  CONVERSATION_SEARCH_ACTION,
  CONVERSATION_VIEW_ACTION,
  FILE_DELETE_ACTION,
  FILE_SEARCH_ACTION,
  PERSON_DATA_DELETED_ACTION,
  FILE_DOWNLOAD_ACTION,
  FILE_VIEW_ACTION,
  accessActionLabel,
  accessActionOf,
  accessBasisLabel,
  accessItemKind,
  accessItemKindLabel,
  accessSubjectLink,
  privacyChangeLabel,
} from "./accessRows";
import { MEMORY_VIEW_ACTION } from "./memoryFactRules";

test("a basis reads in words, an unknown one as written", () => {
  assert.equal(accessBasisLabel("case"), "Case");
  assert.equal(accessBasisLabel("support_share"), "Support share");
  assert.equal(accessBasisLabel("project_share"), "Project share");
  assert.equal(accessBasisLabel("custom"), "custom");
  assert.equal(accessBasisLabel(null), "");
});

test("an action reads in words, memory actions included", () => {
  assert.equal(accessActionLabel(FILE_VIEW_ACTION), "Opened a file");
  assert.equal(accessActionLabel(FILE_DOWNLOAD_ACTION), "Downloaded a file");
  assert.equal(accessActionLabel(FILE_DELETE_ACTION), "Deleted a file");
  assert.equal(accessActionLabel(MEMORY_VIEW_ACTION), "Viewed facts");
  assert.equal(accessActionLabel("api.other"), "api.other");
});

test("a case's life and a setting change read in words; other rows are not theirs", () => {
  assert.equal(privacyChangeLabel("case.opened"), "Opened a case");
  assert.equal(privacyChangeLabel("case.renewed"), "Renewed a case");
  assert.equal(privacyChangeLabel("case.closed"), "Closed a case");
  assert.equal(privacyChangeLabel("api.admin_data_access_set"), "Changed admin access to people's data");
  assert.equal(privacyChangeLabel("api.file_view"), null);
  assert.equal(privacyChangeLabel(null), null);
});

test("the item's kind is the part before the colon", () => {
  assert.equal(accessItemKind("file:art-1"), "file");
  assert.equal(accessItemKind("memory:u-1"), "memory");
  assert.equal(accessItemKind(null), null);
});

test("conversation, search and person-data actions read in words", () => {
  assert.equal(accessActionLabel(CONVERSATION_VIEW_ACTION), "Opened a conversation");
  assert.equal(accessActionLabel(CONVERSATION_EXPORT_ACTION), "Exported a conversation");
  assert.equal(accessActionLabel(CONVERSATION_DELETE_ACTION), "Deleted a conversation");
  assert.equal(accessActionLabel(FILE_SEARCH_ACTION), "Searched files");
  assert.equal(accessActionLabel(CONVERSATION_SEARCH_ACTION), "Searched conversations");
  assert.equal(accessActionLabel(PERSON_DATA_DELETED_ACTION), "Deleted a person's data");
  assert.equal(accessActionOf(CONVERSATION_VIEW_ACTION), "Opened a conversation of");
  assert.equal(accessActionOf(PERSON_DATA_DELETED_ACTION), "Deleted the data of");
});

test("conversation and person items have their kinds", () => {
  assert.equal(accessItemKind("conversation:conv-1"), "conversation");
  assert.equal(accessItemKind("person:u-1"), "person");
  assert.equal(accessItemKindLabel("conversation:search"), "conversation");
  assert.equal(accessItemKindLabel("person:u-1"), "all their data");
  assert.equal(accessItemKindLabel("other:x"), "other");
  assert.equal(accessItemKindLabel(null), null);
});

test("a row's person links to Memory for facts and Conversations for conversations, else nowhere", () => {
  const scope = { tenantId: "acme", projectId: "default" };
  assert.deepEqual(accessSubjectLink({ subject_id: "ada", item_ref: "memory:ada" }, scope), {
    label: "memory",
    to: "/data/memory?tenant=acme&project=default&person=ada",
  });
  assert.deepEqual(accessSubjectLink({ subject_id: "ada", item_ref: "conversation:conv-1" }, scope), {
    label: "conversations",
    to: "/data/conversations?tenant=acme&project=default&owner=ada",
  });
  assert.equal(accessSubjectLink({ subject_id: "ada", item_ref: "file:art-1" }, scope), null);
  assert.equal(accessSubjectLink({ subject_id: "ada", item_ref: "person:ada" }, scope), null);
  assert.equal(accessSubjectLink({ subject_id: null, item_ref: "memory:ada" }, scope), null);
});
