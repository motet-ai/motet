/**
 * Motet - Motet UI Common - Tab Organization Tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-13
 *
 * Description:
 *     Pins how a tab picks its organization from one sign-in: the token's
 *     memberships; the path segment the address names; the tab's own choice, else the
 *     browser's last used, else the first membership; nothing for a token
 *     that lists none. Also the identity key the conversation caches use
 *     (the tab's organization is part of it) and the account menu entry.
 *     Run: npx tsx --test src/hooks/tabOrganization.test.ts
 */
import assert from "node:assert/strict";
import { beforeEach, test } from "node:test";
import {
  adoptOrganizationFromUrl,
  chooseOrganization,
  jwtMemberships,
  organizationBasePath,
  organizationFromPath,
  organizationUrl,
  resolvePathOrganization,
  readTabOrganization,
  tabOrganizationFor,
  writeTabOrganization,
} from "./tabOrganization";
import { authIdentityKey } from "./conversationAuth";
import { organizationMenuItems } from "../components/auth/organizationMenu";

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

const tab = new MemoryStorage();
const browser = new MemoryStorage();
(globalThis as unknown as { sessionStorage: MemoryStorage }).sessionStorage = tab;
(globalThis as unknown as { localStorage: MemoryStorage }).localStorage = browser;

function jwt(claims: Record<string, unknown>): string {
  const body = Buffer.from(JSON.stringify(claims)).toString("base64url");
  return `eyJhbGciOiJSUzI1NiJ9.${body}.sig${"x".repeat(20)}`;
}

const TWO = jwt({ sub: "person-1", organization: { acme: { id: "1" }, "demo-org": { id: "2" } } });
const ONE = jwt({ sub: "person-1", organization: { acme: { id: "1" } } });
const NONE = jwt({ sub: "person-1", tenant_id: "acme" });

beforeEach(() => {
  tab.clear();
  browser.clear();
});

test("memberships are the organization claim's keys, or its items", () => {
  assert.deepEqual(jwtMemberships(TWO), ["acme", "demo-org"]);
  assert.deepEqual(jwtMemberships(jwt({ organization: ["Acme", "acme", "globex"] })), ["acme", "globex"]);
  assert.deepEqual(jwtMemberships(NONE), []);
  assert.deepEqual(jwtMemberships("not-a-jwt"), []);
});

test("the tab's choice wins, then the last used, then the first membership", () => {
  assert.equal(chooseOrganization(["acme", "demo-org"], "demo-org", "acme"), "demo-org");
  assert.equal(chooseOrganization(["acme", "demo-org"], "globex", "demo-org"), "demo-org");
  assert.equal(chooseOrganization(["acme", "demo-org"], "", "globex"), "acme");
  assert.equal(chooseOrganization([], "acme", "acme"), "");
});

test("a tab remembers what it sent; another tab keeps its own", () => {
  assert.equal(tabOrganizationFor(TWO), "acme");
  assert.equal(readTabOrganization(), "acme");
  writeTabOrganization("demo-org");
  assert.equal(tabOrganizationFor(TWO), "demo-org");
  // A new tab (empty sessionStorage) starts in the browser's last used.
  tab.clear();
  assert.equal(tabOrganizationFor(TWO), "demo-org");
  // A choice the token no longer lists falls back to a membership.
  writeTabOrganization("globex");
  assert.equal(tabOrganizationFor(ONE), "acme");
  assert.equal(tabOrganizationFor(NONE), "");
});

test("the address names the tab's organization as its first segment after the app", () => {
  assert.equal(organizationFromPath("/chat", "/chat/Demo-Org/c/conv-1"), "demo-org");
  assert.equal(organizationFromPath("/manage", "/manage/acme"), "acme");
  assert.equal(organizationFromPath("/manage/", "/manage/"), "");
  assert.equal(organizationFromPath("/manage", "/manage"), "");
  // Another app's path, and a segment that is not an id, name nothing.
  assert.equal(organizationFromPath("/chat", "/manage/acme"), "");
  assert.equal(organizationFromPath("/chat", "/chatter/acme"), "");
  assert.equal(organizationFromPath("/chat", "/chat/index.html"), "");
  assert.equal(organizationBasePath("/manage/", "Acme"), "/manage/acme");

  assert.equal(adoptOrganizationFromUrl("/chat", { pathname: "/chat/Demo-Org" }), "demo-org");
  assert.equal(tabOrganizationFor(TWO), "demo-org");
  assert.equal(adoptOrganizationFromUrl("/chat", { pathname: "/chat" }), "");
  assert.equal(readTabOrganization(), "demo-org");
});

test("switching replaces the segment; a page is kept or dropped as the app asks", () => {
  adoptOrganizationFromUrl("/manage", { pathname: "/manage/demo-org/cost" });
  assert.equal(
    organizationUrl("acme", "http://localhost:8000/manage/demo-org/cost/calls?tenant=x#top"),
    "http://localhost:8000/manage/acme/cost/calls?tenant=x#top",
  );
  assert.equal(
    organizationUrl("acme", "http://localhost:8000/manage/?open=1"),
    "http://localhost:8000/manage/acme?open=1",
  );
  adoptOrganizationFromUrl("/chat", { pathname: "/chat/demo-org", keepPageOnSwitch: false });
  assert.equal(
    organizationUrl("acme", "http://localhost:8000/chat/demo-org/c/conv-1?x=1"),
    "http://localhost:8000/chat/acme",
  );
});

test("an address is named, missing, refused, or left alone", () => {
  adoptOrganizationFromUrl("/chat", { pathname: "/chat/demo-org" });
  assert.deepEqual(resolvePathOrganization(TWO, "/chat/demo-org"), {
    status: "named", organization: "demo-org", named: "demo-org", memberships: ["acme", "demo-org"],
  });
  // Named and listed: it is now the browser's last used, so a bare address goes there.
  tab.clear();
  assert.equal(resolvePathOrganization(TWO, "/chat").status, "missing");
  assert.equal(resolvePathOrganization(TWO, "/chat").organization, "demo-org");
  // With nothing remembered, the first membership.
  browser.clear();
  assert.equal(resolvePathOrganization(TWO, "/chat/").organization, "acme");

  // An organization the token does not list is refused, and does not become the last used.
  adoptOrganizationFromUrl("/chat", { pathname: "/chat/globex" });
  const refused = resolvePathOrganization(ONE, "/chat/globex");
  assert.equal(refused.status, "not_member");
  assert.equal(refused.named, "globex");
  assert.equal(refused.organization, "");
  assert.equal(browser.getItem("motet_last_organization"), null);

  // A token without the membership claim is left where it is.
  assert.equal(resolvePathOrganization(NONE, "/chat/acme").status, "unlisted");
});

test("the identity key carries the tab's organization", () => {
  writeTabOrganization("acme");
  const inAcme = authIdentityKey({ jwt: TWO, serviceAccountToken: "", apiKey: "" } as never);
  writeTabOrganization("demo-org");
  const inDemo = authIdentityKey({ jwt: TWO, serviceAccountToken: "", apiKey: "" } as never);
  assert.equal(inAcme, "jwt:person-1:acme");
  assert.equal(inDemo, "jwt:person-1:demo-org");
});

test("the account menu switches only with two or more organizations", () => {
  const switched: string[] = [];
  assert.deepEqual(organizationMenuItems([{ id: "acme" }], "acme"), []);
  const items = organizationMenuItems(
    [{ id: "acme", name: "Acme" }, { id: "demo-org", name: "Demo Org" }],
    "acme",
    (org) => switched.push(org),
  );
  const entry = items[0] as unknown as { label: string; children: Array<{ label: string; disabled: boolean; onClick: () => void }> };
  assert.equal(entry.label, "Switch organization");
  assert.deepEqual(entry.children.map((c) => [c.label, c.disabled]), [
    ["Acme (current)", true],
    ["Demo Org", false],
  ]);
  entry.children[1].onClick();
  assert.deepEqual(switched, ["demo-org"]);
});
