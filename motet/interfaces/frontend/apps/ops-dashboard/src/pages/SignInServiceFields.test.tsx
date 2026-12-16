/**
 * Motet - Ops Dashboard - Sign-in Service Fields Render Tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-20
 *
 * Description:
 *     What the Add a service form draws for a sign-in, rendered to
 *     markup: where people sign in, the organization's OAuth app with the
 *     redirect URL to register, where the access token goes, every field
 *     with a label a screen reader reads, the client secret written only
 *     (never drawn back), and an address that is not https said while it is
 *     typed.
 *
 * Usage:
 *     npx tsx --test src/pages/SignInServiceFields.test.tsx
 *
 * Notes:
 *     - Rendered with react-dom/server: what is drawn first. The rules each
 *       field is held to are in src/api/servicesRules.test.ts.
 */
import { test } from "node:test";
import assert from "node:assert/strict";
import { renderToStaticMarkup } from "react-dom/server";

import { EMPTY_SIGN_IN_FORM, type SignInServiceForm } from "../api/servicesRules";
import { SignInServiceFields } from "./SignInServiceFields";

const CALLBACK = "https://motet.example/api/v1/oauth/organizations/acme/org_acme_crm/callback";
const draw = (form: SignInServiceForm, adding = true, secretStored = false) =>
  renderToStaticMarkup(<SignInServiceFields form={form} onChange={() => undefined} adding={adding}
                                            service="org_acme_crm" callback={CALLBACK}
                                            secretStored={secretStored} />).replace(/&#x27;/g, "'");

test("adding asks where people sign in, for the organization's OAuth app and where the access token goes", () => {
  const html = draw({ ...EMPTY_SIGN_IN_FORM, title: "Acme CRM" });
  for (const heading of ["Where people sign in", "Your organization's OAuth app", "Where the access token goes"]) {
    assert.match(html, new RegExp(heading), heading);
  }
  for (const label of ["Name", "Id", "Sign-in address", "Token address", "Revocation address", "Scopes",
                       "Extra parameters", "Redirect URL", "Client id", "Client secret", "How the client authenticates",
                       "Hosts the access token is sent to", "Where the access token goes in a request", "Check address"]) {
    assert.match(html, new RegExp(`<strong>${label}</strong>`), label);
  }
  assert.match(html, new RegExp(CALLBACK.replace(/[.?/]/g, "\\$&")));  // the redirect URL to register
  assert.match(html, /aria-label="access_type"/);
  assert.match(html, /aria-label="prompt"/);
  assert.match(html, /type="password"/);
  assert.match(html, /never shown again, to you included/);
  assert.match(html, /A refresh token is only ever sent here/);
});

test("changing a sign-in shows its id and keeps the stored secret unless a new one is entered", () => {
  const html = draw({ ...EMPTY_SIGN_IN_FORM, title: "Acme CRM", client_id: "motet-acme" }, false, true);
  assert.match(html, /Id: <span[^>]*><code>org_acme_crm<\/code>/);
  assert.match(html, /Stored — leave empty to keep it/);
  assert.match(html, /Leave it empty to keep it/);
  assert.doesNotMatch(html, /for="signin-id"/);
});

test("an address that is not https is said under its field while it is typed", () => {
  const html = draw({ ...EMPTY_SIGN_IN_FORM, title: "Acme CRM", token_url: "http://login.crm.example/token" });
  assert.match(html, /The token address is an https address\./);
});
