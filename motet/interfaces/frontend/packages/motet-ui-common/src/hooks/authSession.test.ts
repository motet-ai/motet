/**
 * Motet - Motet UI Common - Auth Session Tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-13
 *
 * Description:
 *     Pins the token path every API request takes: a 401 refreshes once and
 *     retries once; a token that got a 401 is never sent again; a failed
 *     refresh expires the session, sends the person to sign in where they
 *     were (``prompt=login``, never the identity provider's end-session),
 *     and stops every poll from reaching the network. The refresh sends
 *     no token, only the browser's cookie (the refresh handle), and one tab
 *     that waited on the cross-tab refresh lock adopts the token the tab
 *     before it stored instead of refreshing again.
 *     Run: npx tsx --test src/hooks/authSession.test.ts
 */
import assert from "node:assert/strict";
import { beforeEach, test } from "node:test";
import { createAuthSession, SESSION_EXPIRED_CODE, type AuthSessionEvent } from "./authSession";
import { readSsoTokens, writeSsoTokens } from "./ssoTokenStorage";

class MemoryStorage {
  store = new Map<string, string>();
  getItem(key: string): string | null {
    return this.store.has(key) ? this.store.get(key)! : null;
  }
  setItem(key: string, value: string): void {
    this.store.set(key, String(value));
  }
  removeItem(key: string): void {
    this.store.delete(key);
  }
  clear(): void {
    this.store.clear();
  }
}

const local = new MemoryStorage();
const session = new MemoryStorage();
(globalThis as unknown as { localStorage: MemoryStorage }).localStorage = local;
(globalThis as unknown as { sessionStorage: MemoryStorage }).sessionStorage = session;

const PREFIX = "chat_explorer";
const ORIGIN = "http://localhost:8000";

function jwt(label: string): string {
  return `eyJhbGciOiJSUzI1NiJ9.${label}${"x".repeat(24)}.sig`;
}

const A = jwt("A");
const B = jwt("B");
const C = jwt("C");

type Call = { url: string; token: string };

/** What a refresh call carries instead of a token: the same-origin cookie. */
const COOKIE = "<cookie>";

/** A server: ``valid`` tokens get 200 on API routes; refresh answers ``refreshWith``. */
function fakeServer(opts: {
  valid: Set<string>;
  refreshWith?: (token: string) => Response | Promise<Response>;
}) {
  const calls: Call[] = [];
  const fetchImpl = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
    const headers = new Headers(init?.headers ?? (input instanceof Request ? input.headers : undefined));
    const token = (headers.get("Authorization") || "").replace(/^Bearer /, "");
    if (url.endsWith("/api/v1/auth/refresh")) {
      calls.push({ url, token: token || (init?.credentials === "same-origin" ? COOKIE : "") });
      if (!opts.refreshWith) return new Response("{}", { status: 401 });
      return opts.refreshWith(token);
    }
    calls.push({ url, token });
    if (opts.valid.has(token)) return new Response(JSON.stringify({ ok: true }), { status: 200 });
    return new Response(JSON.stringify({ detail: "token expired" }), { status: 401 });
  }) as typeof fetch;
  return { calls, fetchImpl };
}

function refreshTo(token: string) {
  return () => new Response(JSON.stringify({ access_token: token, id_token: "id" }), { status: 200 });
}

function makeSession(fetchImpl: typeof fetch, clock = { t: 1_000_000 }) {
  const navigations: string[] = [];
  const events: AuthSessionEvent[] = [];
  const s = createAuthSession({
    tokenStoragePrefix: PREFIX,
    fetchImpl,
    navigate: (url) => navigations.push(url),
    currentLocation: () => "/chat?c=conv-1#bottom",
    origin: () => ORIGIN,
    now: () => clock.t,
  });
  s.subscribe((e) => events.push(e));
  return { s, navigations, events, clock };
}

const costPoll = (s: { fetch: typeof fetch }, token: string) =>
  s.fetch("/api/v1/cost/conversation/conv-1", { headers: { Authorization: `Bearer ${token}` } });

beforeEach(() => {
  local.clear();
  session.clear();
  writeSsoTokens(PREFIX, { jwt: A, access: A });
});

test("an expired token is refreshed once and the request retried once with the new token", async () => {
  const server = fakeServer({ valid: new Set([B]), refreshWith: refreshTo(B) });
  const { s, events, navigations } = makeSession(server.fetchImpl);

  const res = await costPoll(s, A);
  assert.equal(res.status, 200);
  assert.deepEqual(
    server.calls.map((c) => [new URL(c.url, ORIGIN).pathname, c.token]),
    [
      ["/api/v1/cost/conversation/conv-1", A],
      ["/api/v1/auth/refresh", COOKIE],
      ["/api/v1/cost/conversation/conv-1", B],
    ],
  );
  assert.equal(readSsoTokens(PREFIX).access, B);
  assert.deepEqual(events, [{ type: "refreshed", previousToken: A, token: B }]);
  assert.deepEqual(navigations, []);
});

test("every request carries the tab's organization unless it names one", async () => {
  const seen: Array<string | null> = [];
  const fetchImpl = (async (_input: RequestInfo | URL, init?: RequestInit) => {
    seen.push(new Headers(init?.headers).get("X-Motet-Organization"));
    return new Response("{}", { status: 200 });
  }) as typeof fetch;
  const s = createAuthSession({
    tokenStoragePrefix: PREFIX,
    fetchImpl,
    origin: () => ORIGIN,
    organizationFor: (token) => (token === A ? "demo-org" : ""),
  });
  await costPoll(s, A);
  await s.fetch("/api/v1/agents", { headers: { Authorization: `Bearer ${A}`, "X-Motet-Organization": "acme" } });
  await costPoll(s, B);
  // Not an API request with a JWT: passed through untouched.
  await s.fetch("/api/v1/agents", { headers: { Authorization: "Bearer sa_token" } });
  assert.deepEqual(seen, ["demo-org", "acme", null, null]);
});

test("a poll that still carries the old token is sent with the new one, never with the refused one", async () => {
  const server = fakeServer({ valid: new Set([B]), refreshWith: refreshTo(B) });
  const { s } = makeSession(server.fetchImpl);
  await costPoll(s, A);
  server.calls.length = 0;

  for (let i = 0; i < 3; i += 1) {
    assert.equal((await costPoll(s, A)).status, 200);
  }
  assert.deepEqual(server.calls.map((c) => c.token), [B, B, B]);
});

test("concurrent 401s share one refresh", async () => {
  const server = fakeServer({ valid: new Set([B]), refreshWith: refreshTo(B) });
  const { s } = makeSession(server.fetchImpl);
  const results = await Promise.all([costPoll(s, A), costPoll(s, A), costPoll(s, A)]);
  assert.deepEqual(results.map((r) => r.status), [200, 200, 200]);
  assert.equal(server.calls.filter((c) => c.url.endsWith("/auth/refresh")).length, 1);
  assert.equal(server.calls.filter((c) => c.token === A && !c.url.endsWith("/auth/refresh")).length, 3);
});

test("a failed refresh sends the person to sign in where they were and stops polling", async () => {
  const server = fakeServer({ valid: new Set(), refreshWith: () => new Response("{}", { status: 401 }) });
  const { s, events, navigations } = makeSession(server.fetchImpl);

  assert.equal((await costPoll(s, A)).status, 401);
  assert.deepEqual(navigations, [
    "/api/v1/auth/login?redirect_uri=%2Fchat%3Fc%3Dconv-1%23bottom&storage_prefix=chat_explorer&prompt=login",
  ]);
  assert.deepEqual(events, [{ type: "expired", token: A }]);
  // Recovery re-authenticates; it never ends the browser's sign-in session.
  assert.equal(server.calls.some((c) => /\/auth\/(logout|identity-provider-logout)/.test(c.url)), false);
  assert.equal(readSsoTokens(PREFIX).access, "");
  assert.equal(s.isExpired(A), true);

  // Every later poll with the dead token is answered locally.
  const sent = server.calls.length;
  for (let i = 0; i < 5; i += 1) {
    const res = await costPoll(s, A);
    assert.equal(res.status, 401);
    assert.equal(((await res.json()) as { code: string }).code, SESSION_EXPIRED_CODE);
  }
  assert.equal(server.calls.length, sent);
  assert.equal(server.calls.filter((c) => c.url.endsWith("/auth/refresh")).length, 1);
});

test("a refreshed token that is refused too expires the session without another refresh", async () => {
  const server = fakeServer({ valid: new Set(), refreshWith: refreshTo(B) });
  const { s, events, navigations } = makeSession(server.fetchImpl);
  assert.equal((await costPoll(s, A)).status, 401);
  assert.deepEqual(events.map((e) => e.type), ["refreshed", "expired"]);
  assert.equal(navigations.length, 1);
  const sent = server.calls.length;
  await costPoll(s, A);
  await costPoll(s, B);
  assert.equal(server.calls.length, sent);
});

test("a second expiry right after a sign-in redirect shows the signed-out page instead of looping", async () => {
  const server = fakeServer({ valid: new Set(), refreshWith: () => new Response("{}", { status: 400 }) });
  const first = makeSession(server.fetchImpl);
  await costPoll(first.s, A);
  assert.equal(first.navigations.length, 1);

  // Back from sign-in with a token the API refuses as well.
  writeSsoTokens(PREFIX, { jwt: C, access: C });
  const second = makeSession(server.fetchImpl, { t: first.clock.t + 5_000 });
  await costPoll(second.s, C);
  assert.deepEqual(second.events.map((e) => e.type), ["expired"]);
  assert.deepEqual(second.navigations, []);

  // A minute later an expiry redirects again.
  writeSsoTokens(PREFIX, { jwt: A, access: A });
  const third = makeSession(server.fetchImpl, { t: first.clock.t + 120_000 });
  await costPoll(third.s, A);
  assert.equal(third.navigations.length, 1);
});

test("a new sign-in after expiry replaces the dead token on old requests", async () => {
  const server = fakeServer({ valid: new Set([C]), refreshWith: () => new Response("{}", { status: 401 }) });
  const { s } = makeSession(server.fetchImpl);
  await costPoll(s, A);
  writeSsoTokens(PREFIX, { jwt: C, access: C });
  server.calls.length = 0;
  assert.equal((await costPoll(s, A)).status, 200);
  assert.deepEqual(server.calls.map((c) => c.token), [C]);
});

test("a network error on refresh does not expire the session or resend the refused token", async () => {
  let reachable = false;
  const server = fakeServer({
    valid: new Set([B]),
    refreshWith: () => {
      if (!reachable) throw new TypeError("Failed to fetch");
      return refreshTo(B)();
    },
  });
  const { s, events, navigations, clock } = makeSession(server.fetchImpl);
  assert.equal((await costPoll(s, A)).status, 401);
  assert.deepEqual(events, []);
  assert.deepEqual(navigations, []);

  const sent = server.calls.length;
  assert.equal((await costPoll(s, A)).status, 401);
  assert.equal(server.calls.length, sent, "no request and no refresh within the wait");

  reachable = true;
  clock.t += 11_000;
  assert.equal((await costPoll(s, A)).status, 200);
  assert.deepEqual(server.calls.slice(sent).map((c) => [c.url.endsWith("/auth/refresh"), c.token]), [
    [true, COOKIE],
    [false, B],
  ]);
});

test("auth routes, other origins, service accounts and unauthenticated requests pass through", async () => {
  const server = fakeServer({ valid: new Set(), refreshWith: refreshTo(B) });
  const { s, events } = makeSession(server.fetchImpl);
  const bearer = (token: string) => ({ headers: { Authorization: `Bearer ${token}` } });
  assert.equal((await s.fetch("/api/v1/auth/logout", bearer(A))).status, 401);
  assert.equal((await s.fetch("https://other.example/api/v1/x", bearer(A))).status, 401);
  assert.equal((await s.fetch("/api/v1/agents", bearer("sa_service_token"))).status, 401);
  assert.equal((await s.fetch("/api/v1/agents")).status, 401);
  assert.equal((await s.fetch("/assets/app.js", bearer(A))).status, 401);
  assert.equal(server.calls.filter((c) => c.url.endsWith("/auth/refresh")).length, 0);
  assert.deepEqual(events, []);
});

test("a proactive refresh that is refused leaves the token in use", async () => {
  const server = fakeServer({ valid: new Set([A]), refreshWith: () => new Response("{}", { status: 401 }) });
  const { s, events, navigations } = makeSession(server.fetchImpl);
  assert.equal(await s.refresh(A, { proactive: true }), null);
  assert.deepEqual(events, []);
  assert.deepEqual(navigations, []);
  assert.equal((await costPoll(s, A)).status, 200);
});

test("a tab that waited on the refresh lock adopts the token the other tab stored", async () => {
  const server = fakeServer({ valid: new Set([C]), refreshWith: refreshTo(B) });
  const navigations: string[] = [];
  const s = createAuthSession({
    tokenStoragePrefix: PREFIX,
    fetchImpl: server.fetchImpl,
    navigate: (url) => navigations.push(url),
    currentLocation: () => "/chat",
    origin: () => ORIGIN,
    // While this tab waited, another tab refreshed and stored C.
    refreshLock: async (run) => {
      writeSsoTokens(PREFIX, { jwt: C, access: C });
      return run();
    },
  });
  assert.equal((await costPoll(s, A)).status, 200);
  assert.equal(server.calls.filter((c) => c.url.endsWith("/auth/refresh")).length, 0);
  assert.deepEqual(server.calls.map((c) => c.token), [A, C]);
  assert.deepEqual(navigations, []);
});
