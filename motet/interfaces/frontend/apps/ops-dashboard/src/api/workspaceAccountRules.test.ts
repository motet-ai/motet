/**
 * Motet - Ops Dashboard - Workspace Account Rules tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-18
 *
 * Description:
 *     The Workspaces page's Accounts column: which names a row shows and
 *     what its tooltip says.
 *
 * Dependencies:
 *     - node:test
 *     - ./workspaceAccountRules
 *
 * Usage:
 *     npx tsx --test src/api/workspaceAccountRules.test.ts
 *
 * Notes:
 *     - None.
 */
import { test } from "node:test";
import assert from "node:assert/strict";

import { accountNames, accountsNote } from "./workspaceAccountRules";

test("a row shows the entries its workspace was given, and none for an older row", () => {
  assert.deepEqual(accountNames(["github"]), ["github"]);
  assert.deepEqual(accountNames(undefined), []);
  assert.deepEqual(accountNames(null), []);
});

test("the tooltip says the proxy adds the credential and the network is open through it", () => {
  const note = accountsNote(["github", "linear"]);
  assert.match(note, /acts as its person on github, linear/);
  assert.match(note, /the code never holds it/);
  assert.match(note, /open to the internet through that proxy/);
});

test("a skill workspace's tooltip says its network is what its skill's policy allows", () => {
  const note = accountsNote(["github"], "triage");
  assert.match(note, /acts as its person on github/);
  assert.match(note, /Its network is what its skill's policy allows/);
  assert.doesNotMatch(note, /open to the internet/);
  assert.match(accountsNote(["github"], ""), /open to the internet through that proxy/);
});
