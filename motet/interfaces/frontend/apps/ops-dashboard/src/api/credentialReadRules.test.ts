/**
 * Motet - Ops Dashboard - Credential Read Rules Tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-13
 *
 * Description:
 *     Audit's "Credential reads" view: the filters an admin types become
 *     the API's parameters, and a row says which entry was used, its kind,
 *     what used it and which entry it was.
 *
 * Usage:
 *     npx tsx --test src/api/credentialReadRules.test.ts
 */
import { test } from "node:test";
import assert from "node:assert/strict";

import { credentialRead, entryFilter, entryOfFilter, usedByFilter } from "./credentialReadRules";

test("an entry and what used it become the API's filters", () => {
  assert.equal(entryFilter(" github "), "credential_read:lockbox:github");
  assert.equal(entryFilter("  "), undefined);
  assert.equal(entryOfFilter("credential_read:lockbox:github"), "github");
  assert.equal(entryOfFilter("core.agent_turn"), "");
  assert.equal(entryOfFilter(undefined), "");
  assert.equal(usedByFilter("github"), "mcp:github");
  assert.equal(usedByFilter(" mcp:github "), "mcp:github");
  assert.equal(usedByFilter(""), undefined);
});

test("a use of a lockbox entry names the entry, its kind, what used it and which entry it was", () => {
  assert.deepEqual(
    credentialRead({
      command_type: "credential_read:lockbox:github", recorded_by: ["mcp:github"],
      detail: "entry=github kind=token consumer=mcp:github scope=organization",
    }),
    { lockbox: true, what: "github", kind: "token", usedBy: "the github MCP server", scope: "for all projects" });
  assert.deepEqual(
    credentialRead({
      command_type: "credential_read:lockbox:google_workspace", recorded_by: ["mcp:google_workspace"],
      detail: "entry=google_workspace kind=sign_in consumer=mcp:google_workspace scope=project",
    }),
    { lockbox: true, what: "google_workspace", kind: "sign-in", usedBy: "the google_workspace MCP server",
      scope: "the project's own" });
  // A row with no detail still says which entry and, from who recorded it, what used it.
  assert.deepEqual(credentialRead({ command_type: "credential_read:lockbox:linear", recorded_by: ["mcp:linear"] }),
    { lockbox: true, what: "linear", kind: "", usedBy: "the linear MCP server", scope: "" });
});

test("a bundle's read of a vault row names the row, and any other row is not a credential read", () => {
  assert.deepEqual(credentialRead({ command_type: "credential_read:weather_api_key", detail: "found" }),
    { lockbox: false, what: "weather_api_key", kind: "", usedBy: "a bundle", scope: "" });
  assert.equal(credentialRead({ command_type: "core.agent_turn" }), null);
  assert.equal(credentialRead({}), null);
});
