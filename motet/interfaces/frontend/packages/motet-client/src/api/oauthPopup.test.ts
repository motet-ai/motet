/**
 * Motet Client - Sign-in Popup Tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-12
 *
 * Description:
 *     The popup-ticket request is the sign-in's own address with
 *     ``popup-ticket`` in place of ``initiate``: a POST with the page's
 *     credentials and the hash of a verifier the page keeps. The verifier
 *     itself goes only to the popup the page opened, only when the API's
 *     page there asks for that ticket's. ``signInThroughPopup`` does the
 *     whole exchange and sends the popup to the sign-in with the ticket.
 *
 * Usage:
 *     npx tsx --test src/api/oauthPopup.test.ts
 */
import { test } from "node:test";
import assert from "node:assert/strict";

import {
  answerVerifierRequest, newVerifier, popupTicketPath, signInThroughPopup, verifierHash, VERIFIER_ANSWER, VERIFIER_REQUEST,
  type MessageHost,
} from "./oauthPopup.ts";
import { MotetApiError } from "./errors.ts";

test("the popup's ticket is asked for at the sign-in's own address", () => {
  assert.equal(popupTicketPath("/api/v1/oauth/org_acme_crm/initiate?add_scopes=x"), "/api/v1/oauth/org_acme_crm/popup-ticket");
});

/** The page ``signInThroughPopup`` runs in: where it is, and its message listeners. */
function page(): { listeners: number; restore(): void } {
  const state = { listeners: 0 };
  const before = (globalThis as { window?: unknown }).window;
  (globalThis as { window?: unknown }).window = {
    location: { href: "https://app.example/support" },
    setTimeout: () => 0,
    addEventListener: () => { state.listeners += 1; },
    removeEventListener: () => { state.listeners -= 1; },
  };
  return {
    get listeners() { return state.listeners; },
    restore: () => { (globalThis as { window?: unknown }).window = before; },
  };
}

test("a sign-in through a popup asks for a ticket as the person and sends the popup to the API with it", async () => {
  const here = page();
  try {
    const requests: Array<{ url: string; init: RequestInit }> = [];
    const access = {
      baseUrl: "https://motet.example",
      headers: { Authorization: "Bearer t" },
      fetch: (async (url: string, init: RequestInit) => {
        requests.push({ url, init });
        return new Response(JSON.stringify({ ticket: "T-1" }), { status: 200 });
      }) as typeof fetch,
    };
    const popup = { location: { href: "about:blank" }, postMessage: () => undefined };

    await signInThroughPopup(access, popup as unknown as Window, "/api/v1/oauth/linear/initiate?add_scopes=x", { conversation_id: "c 1" });

    assert.equal(requests.length, 1);
    assert.equal(requests[0].url, "https://motet.example/api/v1/oauth/linear/popup-ticket");
    assert.equal(requests[0].init.method, "POST");
    assert.equal(requests[0].init.credentials, undefined);
    assert.deepEqual(requests[0].init.headers, { Authorization: "Bearer t", "Content-Type": "application/json" });
    assert.match(JSON.parse(String(requests[0].init.body)).verifier_hash, /^[A-Za-z0-9_-]{43}$/);
    assert.equal(popup.location.href, "https://motet.example/api/v1/oauth/linear/initiate?add_scopes=x&conversation_id=c+1&ticket=T-1");
    assert.equal(here.listeners, 1);
  } finally {
    here.restore();
  }
});

test("a refused ticket throws and leaves the popup where it was", async () => {
  const here = page();
  try {
    const access = {
      headers: {},
      fetch: (async () => new Response(JSON.stringify({ detail: "Not allowed" }), { status: 403 })) as typeof fetch,
    };
    const popup = { location: { href: "about:blank" }, postMessage: () => undefined };
    await assert.rejects(
      signInThroughPopup(access, popup as unknown as Window, "/api/v1/oauth/linear/initiate"),
      (error: unknown) => error instanceof MotetApiError && error.status === 403,
    );
    assert.equal(popup.location.href, "about:blank");
    assert.equal(here.listeners, 0);
  } finally {
    here.restore();
  }
});

test("a verifier is 43 URL-safe characters and its hash is the SHA-256 the API compares", async () => {
  const verifier = newVerifier();
  assert.match(verifier, /^[A-Za-z0-9_-]{43}$/);
  assert.notEqual(newVerifier(), verifier);
  // RFC 7636, appendix B.
  assert.equal(await verifierHash("dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"), "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM");
});

function host(): MessageHost & { send(event: Partial<MessageEvent>): void; listening(): boolean } {
  let held: ((event: MessageEvent) => void) | null = null;
  return {
    addEventListener: (_type, listener) => { held = listener; },
    removeEventListener: (_type, listener) => { if (held === listener) held = null; },
    send: (event) => held?.(event as MessageEvent),
    listening: () => held !== null,
  };
}

test("the verifier goes once, to the popup this page opened, when the API's page asks for this ticket's", () => {
  const sent: Array<{ message: unknown; origin: string }> = [];
  const popup = { postMessage: (message: unknown, origin: string) => { sent.push({ message, origin }); } };
  const page = host();
  answerVerifierRequest(popup as unknown as Window, "https://api.example", "t-1", "v-1", page);
  const ask = { type: VERIFIER_REQUEST, ticket: "t-1" };

  page.send({ origin: "https://evil.example", source: popup as unknown as Window, data: ask });
  page.send({ origin: "https://api.example", source: {} as Window, data: ask });
  page.send({ origin: "https://api.example", source: popup as unknown as Window, data: { ...ask, ticket: "t-2" } });
  assert.deepEqual(sent, []);

  page.send({ origin: "https://api.example", source: popup as unknown as Window, data: ask });
  assert.deepEqual(sent, [{ message: { type: VERIFIER_ANSWER, ticket: "t-1", verifier: "v-1" }, origin: "https://api.example" }]);
  assert.equal(page.listening(), false);
});

test("stopping ends the wait for the popup's question", () => {
  const page = host();
  const stop = answerVerifierRequest({ postMessage: () => undefined } as unknown as Window, "https://api.example", "t", "v", page);
  stop();
  assert.equal(page.listening(), false);
});
