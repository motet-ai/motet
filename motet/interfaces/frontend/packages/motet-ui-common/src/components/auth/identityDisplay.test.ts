/**
 * Motet - Motet UI Common - Identity Display Tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-13
 *
 * Description:
 *     Unit tests for signed-in user / tenant labels.
 *     Run: npx tsx --test src/components/auth/identityDisplay.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import {
  formatSignedInAs,
  formatUserIdentity,
  organizationLabel,
} from "./identityDisplay";

test("organizationLabel prefers organization name over tenant id", () => {
  assert.equal(organizationLabel("Demo Org", "demo-org"), "Demo Org");
  assert.equal(organizationLabel(null, "demo-org"), "demo-org");
  assert.equal(organizationLabel("", ""), "");
});

test("formatUserIdentity falls back to User when the name is empty", () => {
  assert.deepEqual(formatUserIdentity(null, "Acme", "acme"), {
    name: "User",
    organization: "Acme",
  });
});

test("formatSignedInAs includes organization when present", () => {
  assert.equal(
    formatSignedInAs("Acme User", "Demo Org", "demo-org"),
    "Signed in as Acme User · Demo Org",
  );
  assert.equal(formatSignedInAs("Acme User", null, null), "Signed in as Acme User");
});
