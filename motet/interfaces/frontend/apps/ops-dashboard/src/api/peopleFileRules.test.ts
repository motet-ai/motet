/**
 * Motet - Ops Dashboard - People's files rule tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-24
 *
 * Description:
 *     Unit tests for Manage › Artifacts' pure helpers: which preview a
 *     content type gets, sizes in words, the totals of either listing
 *     mode, and an opened file's name.
 *     Run: npx tsx --test src/api/peopleFileRules.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import {
  fileTotals, formatBytes, openedFileName, previewKind, sourceLabel, sourceOptionLabel, type PeopleFile,
} from "./peopleFileRules";

function aFile(patch: Partial<PeopleFile> = {}): PeopleFile {
  return {
    artifact_id: "art-1",
    file: "contract.pdf",
    kind: "PDF",
    content_type: "application/pdf",
    bytes: 1024,
    uploaded_at: 1792800000,
    owner_id: "ada",
    source: "upload",
    shared: false,
    owned: false,
    ...patch,
  };
}

test("a content type picks its preview, or none", () => {
  assert.equal(previewKind("image/png"), "image");
  assert.equal(previewKind("video/mp4"), "video");
  assert.equal(previewKind("audio/mpeg"), "audio");
  assert.equal(previewKind("application/pdf"), "pdf");
  assert.equal(previewKind("text/plain; charset=utf-8"), "text");
  assert.equal(previewKind("application/json"), "text");
  assert.equal(previewKind("application/ld+json"), "text");
  assert.equal(previewKind("application/vnd.openxmlformats-officedocument.wordprocessingml.document"), null);
  assert.equal(previewKind(undefined), null);
});

test("sizes read in words", () => {
  assert.equal(formatBytes(0), "0 B");
  assert.equal(formatBytes(512), "512 B");
  assert.equal(formatBytes(1536), "1.5 KB");
  assert.equal(formatBytes(5 * 1024 * 1024), "5 MB");
});

test("totals count files, size, shared files and people in either mode", () => {
  const files = [aFile(), aFile({ artifact_id: "art-2", bytes: 2048, shared: true }), aFile({ artifact_id: "art-3", owner_id: "bob" })];
  assert.deepEqual(fileTotals({ mode: "files", files, totals: [] }), { files: 3, bytes: 4096, shared: 1, people: 2 });
  assert.deepEqual(
    fileTotals({
      mode: "totals",
      files: [],
      totals: [
        { owner_id: "ada", files: 4, bytes: 100, shared: 1 },
        { owner_id: "bob", files: 2, bytes: 50, shared: 0 },
      ],
    }),
    { files: 6, bytes: 150, shared: 1, people: 2 },
  );
});

test("an opened file is saved under its recorded name, else its id", () => {
  assert.equal(openedFileName({ id: "art-1", metadata: { filename: " contract.pdf " } }), "contract.pdf");
  assert.equal(openedFileName({ id: "art-1", metadata: { original_filename: "scan.png" } }), "scan.png");
  assert.equal(openedFileName({ id: "art-1", metadata: null }), "art-1");
});

test("a file's source reads in words, a tool result or screenshot with its tool", () => {
  assert.equal(sourceLabel(aFile()), "Upload");
  assert.equal(sourceLabel(aFile({ source: "tool_result", tool_name: "core.code_shell" })),
    "Tool result (core.code_shell)");
  assert.equal(sourceLabel(aFile({ source: "tool_result", tool_name: null })), "Tool result");
  assert.equal(sourceLabel(aFile({ source: "generated_image" })), "Generated image");
  assert.equal(sourceOptionLabel("tool_result"), "Tool results");
  assert.equal(sourceLabel(aFile({ source: "screenshot", tool_name: "core.http_get_browser" })),
    "Screenshot (core.http_get_browser)");
  assert.equal(sourceLabel(aFile({ source: "screenshot", tool_name: null })), "Screenshot");
  assert.equal(sourceOptionLabel("screenshot"), "Screenshots");
});
