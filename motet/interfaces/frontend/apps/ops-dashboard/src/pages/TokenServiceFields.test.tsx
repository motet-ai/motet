/**
 * Motet - Ops Dashboard - Token Service Fields Render Tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-20
 *
 * Description:
 *     What the Add a service form draws, rendered to markup: every field
 *     with a label a screen reader reads, the id only when adding (made
 *     from the name when left empty), the header's name only for a header
 *     of the service's own, the account field only with a check address,
 *     and a host that is a pattern said while it is typed.
 *
 * Usage:
 *     npx tsx --test src/pages/TokenServiceFields.test.tsx
 *
 * Notes:
 *     - Rendered with react-dom/server: what is drawn first. The rules each
 *       field is held to are in src/api/servicesRules.test.ts.
 */
import { test } from "node:test";
import assert from "node:assert/strict";
import { renderToStaticMarkup } from "react-dom/server";

import { EMPTY_FORM, type TokenServiceForm } from "../api/servicesRules";
import { TokenServiceFields } from "./TokenServiceFields";

const draw = (form: TokenServiceForm, adding = true) =>
  renderToStaticMarkup(<TokenServiceFields form={form} onChange={() => undefined} adding={adding}
                                           service="org_acme_crm" />).replace(/&#x27;/g, "'");

test("adding asks for a name, an id, how to make a token, the hosts, the header and an optional check", () => {
  const html = draw({ ...EMPTY_FORM, title: "Acme CRM" });
  for (const label of ["Name", "Id", "Description", "How to make a token", "Hosts the token is sent to",
                       "Where the token goes in a request", "Check address"]) {
    assert.match(html, new RegExp(`<strong>${label}</strong>`), label);
  }
  assert.match(html, /for="service-title"/);
  assert.match(html, /placeholder="acme_crm"/);  // the id the name makes
  assert.match(html, /aria-label="Hosts the token is sent to"/);
  assert.match(html, /Authorization: Bearer &lt;token&gt;/);
  assert.match(html, /nowhere else/);
  assert.doesNotMatch(html, /aria-label="Header name"/);
  assert.doesNotMatch(html, /aria-label="Field naming the account"/);
});

test("changing shows the id it has, the header name for a header of its own, and the account field with a check", () => {
  const html = draw({ ...EMPTY_FORM, title: "Acme CRM", hosts: ["api.crm.example"], header_format: "named",
                      header_name: "X-API-Key", check_url: "https://api.crm.example/me" }, false);
  assert.match(html, /Id: <span[^>]*><code>org_acme_crm<\/code>/);
  assert.doesNotMatch(html, /for="service-id"/);
  assert.match(html, /aria-label="Header name"[^>]*value="X-API-Key"|value="X-API-Key"[^>]*aria-label="Header name"/);
  assert.match(html, /aria-label="Field naming the account"/);
  assert.match(html, /api\.crm\.example/);
});

test("a host that is a pattern is said under the hosts while it is typed", () => {
  const html = draw({ ...EMPTY_FORM, title: "Acme CRM", hosts: ["*.crm.example"] });
  assert.match(html, /\*\.crm\.example is a pattern\. Name each host exactly\./);
});
