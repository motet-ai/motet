// Motet TypeScript SDK - context tests: option names, event rules, and what each helper sends.
//
// Copyright (c) 2024-2026 Motet Contributors
// Licensed under the Apache License, Version 2.0.

import assert from "node:assert/strict";
import { test } from "node:test";

import { MotetContext, eventForTenant, namespacedKind, toWire, type Session } from "../src/context.ts";
import { CallCancelled, LockboxEntryUnavailable } from "../src/errors.ts";

test("toWire sends snake_case options as named, kwargs grouped, undefined left out, a camelCase name refused", () => {
  assert.deepEqual(toWire("state.set", { key: "k", value: 1, ttl_seconds: 60, if_absent: undefined }),
                   { key: "k", value: 1, ttl_seconds: 60 });
  assert.deepEqual(toWire("models.infer", { provider: "p", model_name: "m", messages: [], max_tokens: 9 }),
                   { provider: "p", model_name: "m", messages: [], kwargs: { max_tokens: 9 } });
  assert.deepEqual(toWire("compose.do", { command: "a.b", data: { keep_case: 1 } }),
                   { command: "a.b", data: { keep_case: 1 }, kwargs: {} });
  assert.throws(() => toWire("state.get", { key: "k", ttl_seconds: 1 }), /state.get takes no option "ttl_seconds"/);
  assert.throws(() => toWire("state.set", { key: "k", value: 1, ttlSeconds: 60 }), /state.set takes no option "ttlSeconds"/);
});

test("an event kind goes under the bundle's namespace, and the tenant is the call's", () => {
  assert.equal(namespacedKind("shop", "order_done"), "shop.order_done");
  assert.equal(namespacedKind("shop", "shop.order_done"), "shop.order_done");
  assert.equal(namespacedKind("core", "anything.x"), "anything.x");
  assert.throws(() => namespacedKind("shop", "billing.paid"), /publishes only shop\.\* events/);
  assert.throws(() => namespacedKind("shop", "order_completed"), /lifecycle/);
  assert.deepEqual(eventForTenant({ kind: "k", data: { a: 1 } }, "acme"), { kind: "k", data: { a: 1, tenant_id: "acme" } });
  assert.throws(() => eventForTenant({ kind: "k", tenant_id: "other" }, "acme"), /names tenant "other"/);
});

function recorder(more: Record<string, unknown> = {}) {
  const sent: Array<{ method: string; params: Record<string, unknown> }> = [];
  const answers: Record<string, unknown> = {
    ...more,
    "state.get": { value: 7 }, "compose.do": { data: { ok: true }, metadata: { m: 1 } }, "memory.recall": { facts: [] },
    "compose.maybe": { data: null, error: { type: "X" } }, "vault.get_api_key": { api_key: "k" },
  };
  const session: Session = {
    namespace: "shop",
    upcall: async (_call, method, params) => {
      sent.push({ method, params });
      return answers[method] ?? {};
    },
    upcallStream: async () => ({ subscription: "s" }),
    notify: (_call, method, params) => sent.push({ method, params }),
  };
  const context = { task_id: "t", command_id: "c", conversation_id: "v", tenant_id: "acme", principal_id: "p",
                    project_id: "default", bundle_id: "shop" };
  return { sent, motet: new MotetContext(session, "call-1", context) };
}

test("lockbox.use gives the person's entry when it is connected and throws its state when it is not", async () => {
  const connected = recorder({ "lockbox.use": { use: {
    state: "connected", value: "tok", kind: "token", account: "octocat", expires_at: null, reason: "", hosts: ["api.github.com"],
  } } });
  assert.deepEqual(await connected.motet.lockbox.use("github"), {
    entry: "github", value: "tok", kind: "token", account: "octocat", expires_at: null, hosts: ["api.github.com"],
  });
  assert.deepEqual(connected.sent.at(-1), { method: "lockbox.use", params: { entry: "github" } });
  const asked = recorder({ "lockbox.use": { use: { state: "needs_consent", value: null } } });
  await assert.rejects(asked.motet.lockbox.use("github"), (e: unknown) =>
    e instanceof LockboxEntryUnavailable && e.name === "LockboxEntryUnavailable" && e.state === "needs_consent" && e.entry === "github");
});

test("helpers send the Python helpers' defaults and return what they return", async () => {
  const { sent, motet } = recorder();
  assert.equal(await motet.state.get("k"), 7);
  assert.deepEqual(sent.at(-1), { method: "state.get", params: { key: "k", scope: "project" } });
  await motet.memory.recall({ query: "q" });
  assert.deepEqual(sent.at(-1)!.params, { query: "q", limit: 10, include_superseded: false });
  assert.deepEqual(await motet.do({ name: "shop.quote" }, { n: 1 }, { timeout_seconds: 5 }), { ok: true });
  assert.deepEqual(sent.at(-1)!.params, { command: "shop.quote", data: { n: 1 }, suspend: false, kwargs: { timeout_seconds: 5 } });
  assert.deepEqual(motet.last_metadata, { m: 1 });
  assert.deepEqual(await motet.maybe("shop.x"), [null, { type: "X" }]);
  assert.equal(await motet.vault.getApiKey("svc"), "k");
  assert.deepEqual(sent.at(-1), { method: "vault.get_api_key", params: { service_name: "svc" } });
  motet.publishEvent({ kind: "order_done", data: {} });
  assert.deepEqual(sent.at(-1), { method: "events.publish", params: { event: { kind: "shop.order_done", data: { tenant_id: "acme" } } } });
});

test("after a cancel the signal is aborted and every helper throws CallCancelled", async () => {
  const { motet } = recorder();
  motet._cancel("deadline");
  assert.ok(motet.signal.aborted);
  await assert.rejects(motet.state.get("k"), CallCancelled);
});
