/**
 * Motet - Chat Explorer - File Rows Tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-08
 *
 * Description:
 *     The Files panel's one list: uploads, files from chats and other
 *     people's shared files merge newest first with their origin and badge;
 *     Mine is the person's own files and Project every shared one, so a file
 *     the person shared is in both; the delete-all counts cover only the
 *     person's own files. A file from a chat names where it came from in
 *     words.
 *     Run: npx tsx --test src/api/fileRows.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import type { PersonFilesResponse } from "@motet/client";
import { chatFileSource, fileRows, filesCount, filterCounts, filterRows, ownCounts } from "./fileRows";

const base = { kind: "PDF", content_type: "application/pdf", bytes: 1, searchable: true, can_share: true,
  can_unshare: false };

const listing: PersonFilesResponse = {
  files: [
    { ...base, artifact_id: "up", file: "handbook.pdf", uploaded_at: 100, owned: true, shared: false, owner_id: "ada" },
    { ...base, artifact_id: "mine-shared", file: "plan.pdf", uploaded_at: 300, owned: true, shared: true,
      owner_id: "ada", shared_by: "ada", can_share: false, can_unshare: true },
    { ...base, artifact_id: "bobs", file: "chart.png", kind: "image", uploaded_at: 400, owned: false, shared: true,
      owner_id: "bob", shared_by: "bob", from_chat: true, searchable: false, can_share: false },
  ],
  from_chats: [
    { artifact_id: "shot", file: "page.png", source: "screenshot", kind: "image", content_type: "image/png",
      bytes: 1, created_at: 200, shared: false, can_share: true },
  ],
  file_sharing: "members",
  can_share: true,
  principals: { bob: { principal_id: "bob", display_name: "Bob Byte" } },
};

test("every file is one row, newest first, with its origin and badge", () => {
  const rows = fileRows(listing);
  assert.deepEqual(rows.map((r) => [r.artifact_id, r.origin, r.badge]), [
    ["bobs", "chat", "From Bob Byte"],
    ["mine-shared", "upload", "Shared"],
    ["shot", "chat", null],
    ["up", "upload", null],
  ]);
  assert.match(rows[2].details, /^Screenshot · image · /);
  assert.doesNotMatch(rows[0].details, /not searchable/); // a file from a chat is never "not searchable yet"
});

test("Mine is the person's own files and Project every shared one, so a file they shared is in both", () => {
  const rows = fileRows(listing);
  assert.deepEqual(filterRows(rows, "project").map((r) => r.artifact_id), ["bobs", "mine-shared"]);
  assert.deepEqual(filterRows(rows, "mine").map((r) => r.artifact_id), ["mine-shared", "shot", "up"]);
  assert.deepEqual(filterCounts(rows), { all: 4, mine: 3, project: 2 });
});

test("the delete-all counts cover only the person's own files", () => {
  assert.deepEqual(ownCounts(fileRows(listing)), { uploads: 2, chats: 1, shared: 1 });
  assert.equal(filesCount(1), "1 file");
  assert.equal(filesCount(3), "3 files");
});

test("no listing is no rows", () => {
  assert.deepEqual(fileRows(null), []);
});

test("a file from a chat says where it came from", () => {
  assert.equal(chatFileSource({ source: "screenshot", tool_name: "core.http_get_browser" }), "Screenshot");
  assert.equal(chatFileSource({ source: "generated_image" }), "Generated image");
  assert.equal(chatFileSource({ source: "tool_result", tool_name: "core.skill_shell" }),
    "From core.skill_shell");
  assert.equal(chatFileSource({ source: "tool_result", tool_name: null }), "From a tool");
});
