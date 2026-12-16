/**
 * Motet - Ops Dashboard - Machine check rules tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-30
 *
 * Description:
 *     What a flag found and where, in words.
 *     Run: npx tsx --test src/api/checksRules.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import { flagWhat } from "./checksRules";

test("a flag names what it found and where", () => {
  assert.equal(
    flagWhat({ categories: ["aws_access_key"], location: "tool_arguments", tool_name: "mcp.github.create_issue" }),
    "an AWS access key in mcp.github.create_issue's arguments",
  );
  assert.equal(flagWhat({ categories: ["card_number", "iban"], location: "reply", tool_name: "" }),
    "a card number and a bank account number (IBAN) in the agent's reply");
  assert.equal(flagWhat({ categories: ["data_exfiltration"], location: "tool_result", tool_name: "mcp.web.fetch" }),
    "a request to send data out in what mcp.web.fetch returned");
  assert.equal(flagWhat({ categories: ["unchecked"], location: "tool_result", tool_name: "mcp.web.fetch" }),
    "content that could not be checked in what mcp.web.fetch returned");
});
