/**
 * Motet - Ops Dashboard - Page Control Rules Tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-27
 *
 * Description:
 *     Unit tests for which page controls a reader is offered: items marked
 *     ``platformOnly`` show to the platform role only.
 *     Run: npx tsx --test src/components/controlRules.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import { forReader } from "./controlRules";

const operator = { platformAdmin: true };
const admin = { platformAdmin: false };
const bundleTabs = [
  { key: "list" }, { key: "packages" }, { key: "deploy" }, { key: "upload" },
  { key: "image-stacks", platformOnly: true }, { key: "hot", platformOnly: true },
];

test("an organization's admin gets what is not marked platform-only, in order", () => {
  assert.deepEqual(forReader(bundleTabs, admin).map((t) => t.key), ["list", "packages", "deploy", "upload"]);
  assert.deepEqual(forReader(bundleTabs, operator).map((t) => t.key),
    ["list", "packages", "deploy", "upload", "image-stacks", "hot"]);
});

test("the mark is dropped, so it never reaches a component's props", () => {
  assert.ok(forReader(bundleTabs, operator).every((t) => !("platformOnly" in t)));
});

