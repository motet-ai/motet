/**
 * Motet - Ops Dashboard - The admin's words tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-27
 *
 * Description:
 *     Roles, log sources and streams read in the organization's words, and
 *     an unknown value is shown as it is.
 *     Run: npx tsx --test src/api/vocabulary.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import { LOG_ROLES, LOG_SOURCES, bundleStateWord, hoursText, mcpStateWord, replyText, roleWord, sourceWord, streamWord } from "./vocabulary";

test("what ran reads as agents, MCP servers, bundles and workspaces, never seats or workers", () => {
  assert.equal(roleWord("worker"), "Agents");
  assert.equal(roleWord("mcp_server"), "MCP server");
  assert.equal(roleWord("bundle"), "Bundle");
  assert.equal(roleWord("something_new"), "something_new");
  assert.equal(roleWord(null), "—");
});

test("what printed a line, and an error stream, read plainly", () => {
  assert.equal(sourceWord("egress"), "blocked network request");
  assert.equal(sourceWord("host"), "start and stop");
  assert.equal(sourceWord("mcp"), "MCP server");
  assert.equal(streamWord("stderr"), "error output");
  assert.equal(streamWord("stdout"), null);
  assert.equal(hoursText(1.234), "1.23");
  assert.equal(hoursText(undefined), "0.00");
});

test("server and bundle states read the same on every page", () => {
  assert.equal(mcpStateWord("failed"), "failed to start");
  assert.equal(mcpStateWord("auth_required"), "needs sign-in");
  assert.equal(mcpStateWord("running"), "connected");
  assert.equal(mcpStateWord("brand_new"), "brand_new");
  assert.equal(bundleStateWord("failed"), "failed to start");
  assert.equal(replyText(2.345), "2.3 s");
  assert.ok(LOG_ROLES.includes("device_broker") && LOG_SOURCES.includes("egress"));
});
