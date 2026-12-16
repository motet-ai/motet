/**
 * Motet UI Common - Project Selection Tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-13
 *
 * Description:
 *     Unit tests for the chat apps' project rules: the picker only with
 *     more than one active project, X-Project-Id only for an active chosen
 *     project, the choice remembered per signed-in user, and the header
 *     built from ``auth.project``.
 *     Run: npx tsx --test src/hooks/projectSelection.test.ts
 */
import assert from "node:assert/strict";
import { beforeEach, test } from "node:test";
import { defaultAuthState } from "../types";
import { buildAuthHeaders, buildHeaders } from "./useAuth";
import {
  displayedProject,
  readRememberedProject,
  rememberProject,
  requestProjectFor,
  showsProjectPicker,
  withRequestProject,
} from "./projectSelection";

class MemoryStorage {
  private values = new Map<string, string>();
  getItem(key: string): string | null {
    return this.values.has(key) ? this.values.get(key)! : null;
  }
  setItem(key: string, value: string): void {
    this.values.set(key, String(value));
  }
  removeItem(key: string): void {
    this.values.delete(key);
  }
}

beforeEach(() => {
  (globalThis as unknown as { localStorage: MemoryStorage }).localStorage = new MemoryStorage();
});

const one = [{ id: "default", name: "Default" }];
const two = [
  { id: "default", name: "Default" },
  { id: "research", name: "Research" },
];

test("the picker appears only with more than one active project", () => {
  assert.equal(showsProjectPicker(null), false);
  assert.equal(showsProjectPicker([]), false);
  assert.equal(showsProjectPicker(one), false);
  assert.equal(showsProjectPicker(two), true);
});

test("requests name a project only when it is chosen and active", () => {
  assert.equal(requestProjectFor(null, two), null);
  assert.equal(requestProjectFor("research", two), "research");
  assert.equal(requestProjectFor("research", null), "research", "before the list loads, the remembered one is used");
  assert.equal(requestProjectFor("gone", two), null, "a project no longer active is dropped");
  assert.equal(requestProjectFor("default", one), null, "with one project nothing is sent");
});

test("the picker shows the chosen project, else the identity's, else default", () => {
  assert.equal(displayedProject("research", "default"), "research");
  assert.equal(displayedProject(null, "ops"), "ops");
  assert.equal(displayedProject(null, null), "default");
});

test("the choice is remembered per signed-in user", () => {
  const key = "chat_explorer_project";
  rememberProject(key, "jwt:alice:acme", "research");
  rememberProject(key, "jwt:bob:acme", "default");
  assert.equal(readRememberedProject(key, "jwt:alice:acme"), "research");
  assert.equal(readRememberedProject(key, "jwt:bob:acme"), "default");
  assert.equal(readRememberedProject(key, "jwt:carol:acme"), null);
  assert.equal(readRememberedProject(key, ""), null);
  rememberProject(key, "jwt:alice:acme", null);
  assert.equal(readRememberedProject(key, "jwt:alice:acme"), null);
  assert.equal(readRememberedProject(key, "jwt:bob:acme"), "default");
  const stored = localStorage.getItem(key) || "";
  assert.ok(!stored.includes("bob"), "principal identities are stored hashed");
});

test("auth.project becomes X-Project-Id; without it no header is sent", () => {
  const base = { ...defaultAuthState, jwt: "x".repeat(40) };
  assert.equal(buildHeaders(base)["X-Project-Id"], undefined);
  const scoped = withRequestProject(base, "research");
  assert.equal(buildHeaders(scoped)["X-Project-Id"], "research");
  assert.equal(buildAuthHeaders(scoped)["X-Project-Id"], "research");
  assert.equal(withRequestProject(scoped, "research"), scoped, "unchanged auth keeps its identity");
  const cleared = withRequestProject(scoped, null);
  assert.equal(cleared.project, undefined);
  assert.equal(buildHeaders(cleared)["X-Project-Id"], undefined);
  assert.equal(base.project, undefined, "the base auth is not changed");
});
