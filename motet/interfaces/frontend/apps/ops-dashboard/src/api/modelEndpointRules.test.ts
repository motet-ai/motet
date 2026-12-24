/**
 * Motet - Ops Dashboard - Model Endpoint Rules Tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-23
 *
 * Description:
 *     What the endpoint form sends.
 *
 * Usage:
 *     npm test
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import { editForm, parseHeaders, saveBody, signInText } from "./modelEndpointRules.ts";

const row = { name: " qwen3 ", context_window_tokens: 32768, max_output_tokens: 4096,
  capabilities: ["tools" as const, "thinking" as const] };

test("a new endpoint carries only the way of signing in that was chosen", () => {
  const body = saveBody({ base_url: " https://llm.example.com/v1 ", sign_in_kind: "api_key", api_key: " sk-1 ",
    username: "left-over", headers: "x-team: a:b", models: [row] });
  assert.deepEqual("sign_in" in body && body.sign_in, { api_key: "sk-1", headers: { "x-team": "a:b" } });
  assert.equal(body.base_url, "https://llm.example.com/v1");
  assert.deepEqual(body.models[0], { name: "qwen3", display_name: null, context_window_tokens: 32768,
    max_output_tokens: 4096, tools: true, structured_output: false, vision: false, thinking: true, price: null });
  const none = saveBody({ sign_in_kind: "none", api_key: "typed then changed", headers: "x: y", models: [] });
  assert.deepEqual("sign_in" in none && none.sign_in, {});
});

test("an edit keeps the stored sign-in by sending none", () => {
  const form = editForm({ name: "gpu", base_url: "https://llm.example.com/v1", protocol: "responses",
    models: [{ name: "qwen3", context_window_tokens: 8192, max_output_tokens: 1024, tools: false,
      structured_output: true, vision: false, thinking: false, price: { input_per_mtok: 1, output_per_mtok: 2 } }] });
  const body = saveBody(form);
  assert.equal("sign_in" in body, false);
  assert.equal(body.protocol, "responses");
  assert.equal(body.models[0].structured_output, true);
  assert.deepEqual(body.models[0].price, { input_per_mtok: 1, output_per_mtok: 2, cache_read_per_mtok: null });
});

test("a header line without a name is refused without repeating it", () => {
  assert.throws(() => parseHeaders("sk-secret"), (err: Error) => !err.message.includes("sk-secret"));
});

test("a stored sign-in is summarised", () => {
  assert.equal(signInText({ api_key_last_four: "9f3a", username: null, header_names: ["x-team"] }),
    "key …9f3a · headers x-team");
  assert.equal(signInText({ api_key_last_four: null, username: null, header_names: [] }), "no sign-in");
});
