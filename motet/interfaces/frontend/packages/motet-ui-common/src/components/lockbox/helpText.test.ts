/**
 * Motet UI Common - Lockbox Help Text Tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-13
 *
 * Description:
 *     A service's help text is split into plain text and https links;
 *     nothing else becomes a link, and closing punctuation stays outside.
 *
 * Usage:
 *     npx tsx --test src/components/lockbox/helpText.test.ts
 */
import { test } from "node:test";
import assert from "node:assert/strict";

import { linkParts } from "./helpText";

test("https addresses become links and the words around them stay words", () => {
  const parts = linkParts(
    "Create a token at https://github.com/settings/personal-access-tokens (fine-grained) or "
    + "https://github.com/settings/tokens (classic), and paste it here.");
  assert.deepEqual(parts, [
    { text: "Create a token at " },
    { text: "https://github.com/settings/personal-access-tokens", href: "https://github.com/settings/personal-access-tokens" },
    { text: " (fine-grained) or " },
    { text: "https://github.com/settings/tokens", href: "https://github.com/settings/tokens" },
    { text: " (classic), and paste it here." },
  ]);
  assert.equal(parts.map((part) => part.text).join(""),
    "Create a token at https://github.com/settings/personal-access-tokens (fine-grained) or "
    + "https://github.com/settings/tokens (classic), and paste it here.");
});

test("closing punctuation stays outside a link, and only https is linked", () => {
  assert.deepEqual(linkParts("See (https://example.com/a)."), [
    { text: "See (" }, { text: "https://example.com/a", href: "https://example.com/a" }, { text: ")." }]);
  assert.deepEqual(linkParts("Open http://example.com or javascript:alert(1)"),
    [{ text: "Open http://example.com or javascript:alert(1)" }]);
  assert.deepEqual(linkParts(""), []);
  assert.deepEqual(linkParts("No links here."), [{ text: "No links here." }]);
});
