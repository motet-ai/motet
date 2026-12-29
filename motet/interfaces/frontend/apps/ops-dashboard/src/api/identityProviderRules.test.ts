/**
 * Motet - Ops Dashboard - App sign-in rules tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-28
 *
 * Description:
 *     What the App sign-ins form refuses before the API is asked, the
 *     request it builds to add a provider and to change one, and the
 *     page's small labels.
 *
 * Usage:
 *     npx tsx --test src/api/identityProviderRules.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";

import {
  changeBody,
  createBody,
  emptyForm,
  formFromProvider,
  formProblems,
  keySourceLabel,
  lines,
  parsePublicKeys,
  peopleCountLabel,
  subjectOf,
  tokenLifetime,
  type IdentityProvider,
  type ProviderForm,
} from "./identityProviderRules";

const KEY = { kty: "OKP", crv: "Ed25519", kid: "2026-12", x: "11qYAYKxCrfVS_7TyWQHOg7hcvPapiMlrwIaaPcHURo" };

const stored: IdentityProvider = {
  tenant_id: "acme", provider_id: "portal", issuer: "https://login.acme.example", audiences: ["acme-portal"],
  audience_claim: "aud", jwks_url: "https://login.acme.example/jwks.json", public_keys: [], project_id: "support",
  surfaces: ["partner_portal"], origins: ["https://portal.acme.example"], max_token_seconds: 3600,
  name_claim: "name", daily_limit_usd: 25, monthly_limit_usd: null, disabled_at: null, created_by: "admin-1",
  created_at: "2026-12-07T12:00:00+00:00", updated_at: "2026-12-07T12:00:00+00:00",
};

const filled = (changes: Partial<ProviderForm> = {}): ProviderForm => ({
  ...emptyForm(), provider_id: "portal", issuer: "https://login.acme.example", audiences: "acme-portal",
  project_id: "support", surfaces: ["partner_portal"], ...changes,
});

test("a text box's entries are trimmed, one a line or comma, without blanks or repeats", () => {
  assert.deepEqual(lines(" a \n\nb, a ,c\n"), ["a", "b", "c"]);
  assert.deepEqual(lines(""), []);
});

test("a new provider with keys to discover names neither way to find them", () => {
  assert.deepEqual(formProblems(filled(), true), []);
  assert.deepEqual(createBody(filled()), {
    provider_id: "portal", issuer: "https://login.acme.example", audiences: ["acme-portal"], audience_claim: "aud",
    project_id: "support", surfaces: ["partner_portal"], origins: [], max_token_seconds: 3600, name_claim: "name",
  });
});

test("a new provider carries the key endpoint or the stored keys it names, and limits only when set", () => {
  const byUrl = createBody(filled({ key_source: "url", jwks_url: " https://login.acme.example/jwks.json ", daily_limit_usd: 25 }));
  assert.equal(byUrl.jwks_url, "https://login.acme.example/jwks.json");
  assert.equal(byUrl.daily_limit_usd, 25);
  assert.ok(!("public_keys" in byUrl) && !("monthly_limit_usd" in byUrl));
  const byKeys = createBody(filled({ key_source: "stored", public_keys: JSON.stringify([KEY]) }));
  assert.deepEqual(byKeys.public_keys, [KEY]);
  assert.ok(!("jwks_url" in byKeys));
});

test("the form says what the API would refuse", () => {
  const problems = formProblems({ ...emptyForm(), provider_id: "Portal!", max_token_minutes: 0, key_source: "url",
                                  origins: "http://portal.acme.example\nhttps://portal.acme.example/app", daily_limit_usd: -1 }, true);
  assert.deepEqual(problems, [
    "The name is 1 to 40 characters of a-z, 0-9 and '-'.",
    "The issuer is the iss claim your application's tokens carry.",
    "Give 1 to 5 audiences.",
    "The key endpoint is an https address.",
    "Choose the project its people work in.",
    "Choose 1 to 5 surfaces.",
    "http://portal.acme.example must be https (http is allowed on localhost only).",
    "https://portal.acme.example/app must be an origin only, with no path: https://portal.acme.example",
    "The longest token lifetime is 1 to 1440 minutes.",
    "The daily limit is zero (no limit) or more.",
  ]);
  assert.deepEqual(formProblems(filled({ origins: "http://localhost:5173" }), true), []);
  // Keys cannot be discovered for a provider that exists: it already has a way to find them.
  assert.deepEqual(formProblems(filled(), false), ["Name a key endpoint or stored public keys."]);
});

test("stored keys are a list or a JWKS document of public keys, never a private one", () => {
  assert.deepEqual(parsePublicKeys(JSON.stringify([KEY])).keys, [KEY]);
  assert.deepEqual(parsePublicKeys(JSON.stringify({ keys: [KEY] })).keys, [KEY]);
  assert.match(parsePublicKeys("not json").problem ?? "", /must be JSON/);
  assert.match(parsePublicKeys("[]").problem ?? "", /at least one key/);
  assert.match(parsePublicKeys(JSON.stringify(Array(6).fill(KEY))).problem ?? "", /At most 5/);
  assert.match(parsePublicKeys(JSON.stringify([{ ...KEY, d: "secret" }])).problem ?? "", /private key/);
  assert.match(parsePublicKeys('["a"]').problem ?? "", /JSON object/);
});

test("the form of a stored provider changes nothing until a field does", () => {
  const form = formFromProvider(stored);
  assert.equal(form.key_source, "url");
  assert.equal(form.max_token_minutes, 60);
  assert.deepEqual(formProblems(form, false), []);
  assert.deepEqual(changeBody(stored, form), {});
});

test("a change sends only the fields that differ", () => {
  const form = { ...formFromProvider(stored), audiences: "acme-portal\nacme-mobile", max_token_minutes: 30, daily_limit_usd: null };
  assert.deepEqual(changeBody(stored, form), {
    audiences: ["acme-portal", "acme-mobile"], max_token_seconds: 1800, daily_limit_usd: 0,
  });
});

test("moving from a key endpoint to stored keys sends the keys and not an emptied endpoint", () => {
  const form: ProviderForm = { ...formFromProvider(stored), key_source: "stored", public_keys: JSON.stringify([KEY]) };
  assert.deepEqual(changeBody(stored, form), { public_keys: [KEY] });
  const withKeys = { ...stored, jwks_url: "", public_keys: [KEY] };
  assert.equal(formFromProvider(withKeys).key_source, "stored");
  const back: ProviderForm = { ...formFromProvider(withKeys), key_source: "url", jwks_url: "https://login.acme.example/jwks.json" };
  assert.deepEqual(changeBody(withKeys, back), { jwks_url: "https://login.acme.example/jwks.json" });
});

test("the page's labels", () => {
  assert.equal(keySourceLabel(stored), "Key endpoint");
  assert.equal(keySourceLabel({ jwks_url: "", public_keys: [KEY] }), "1 stored key");
  assert.equal(keySourceLabel({ jwks_url: "", public_keys: [KEY, KEY] }), "2 stored keys");
  assert.equal(tokenLifetime(3600), "1 hour");
  assert.equal(tokenLifetime(86400), "24 hours");
  assert.equal(tokenLifetime(5400), "90 minutes");
  assert.equal(tokenLifetime(60), "1 minute");
  assert.equal(subjectOf("idp:portal:user-8841", "portal"), "user-8841");
  assert.equal(subjectOf("someone-else", "portal"), "someone-else");
  assert.equal(peopleCountLabel(0, 0), "No one has used this sign-in yet");
  assert.equal(peopleCountLabel(1, 1), "1 person");
  assert.equal(peopleCountLabel(50, 1284), "50 of 1,284 people");
  assert.equal(peopleCountLabel(1284, 1284), "1,284 people");
});
