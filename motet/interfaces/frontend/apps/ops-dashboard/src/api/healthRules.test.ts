/**
 * Motet - Ops Dashboard - Health rules tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-13
 *
 * Description:
 *     The admin's words for failure causes, attention items and their
 *     pages, agent totals, failure rates, device sandboxes and reconnects.
 *     Run: npx tsx --test src/api/healthRules.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import {
  agentTotals, attentionLine, causeLines, entryServes, failureRate, reconnectReason, sandboxLine,
} from "./healthRules";

test("failure causes read in the admin's words, most first, none left out", () => {
  const lines = causeLines({
    total: 20, failed: 4, starts: 0, start_failures: 0,
    by_cause: { agents: 1, tools: 3, files: 0, handlers: 0, other: 0 },
  });
  assert.deepEqual(lines.map((l) => [l.cause, l.count, l.text]), [
    ["tools", 3, "a tool failed"],
    ["agents", 1, "an agent failed or could not start"],
  ]);
});

test("each attention item says what to do and where", () => {
  assert.deepEqual(attentionLine({ kind: "connection", name: "github", state: "needs_reconnect", count: 2, detail: "" }),
    { text: "2 people must reconnect github", path: "/credentials" });
  assert.equal(attentionLine({ kind: "connection", name: "github", state: "needs_reconnect", count: 1, detail: "" }).text,
    "1 person must reconnect github");
  assert.deepEqual(attentionLine({ kind: "mcp_server", name: "jira", state: "failed", count: 1, detail: "connect refused" }),
    { text: "MCP server jira: failed to start (connect refused)", path: "/tools/mcp-servers" });
  assert.equal(attentionLine({ kind: "mcp_server", name: "github", state: "auth_required", count: 1, detail: "" }).text,
    "MCP server github: needs sign-in");
  assert.deepEqual(attentionLine({ kind: "mcp_server", name: "linear", state: "tool_changes", count: 3,
                                  detail: "1 new, 2 schema changed" }),
    { text: "MCP server linear: tools changed since review (1 new, 2 schema changed)", path: "/tools/mcp-servers" });
  assert.deepEqual(attentionLine({ kind: "bundle", name: "sales", state: "failed", count: 1, detail: "ImportError" }),
    { text: "Bundle sales: failed to start (ImportError)", path: "/tools/bundles" });
  assert.deepEqual(attentionLine({ kind: "seat_budget", name: "", state: "refused", count: 4,
                                  detail: "last: mcp server for playwright" }),
    { text: "4 seats were refused at your seat budget this week (last: mcp server for playwright)", path: "/cost/compute" });
  assert.equal(attentionLine({ kind: "package_size", name: "sales", state: "out_of_memory", count: 3,
                               detail: "uses 92% of medium at peak; raise it to large" }).text,
    "Package sales: 3 runs ran out of memory (uses 92% of medium at peak; raise it to large)");
  assert.equal(attentionLine({ kind: "package_size", name: "crm", state: "near_limit", count: 1, detail: "" }).text,
    "Package crm: came near its memory limit");
});

test("agent totals add up and name the slowest agent that replied", () => {
  const totals = agentTotals([
    { agent_id: "core.default", turns: 10, failed: 1, median_reply_seconds: 2.5 },
    { agent_id: "sales.bot", turns: 3, failed: 0, median_reply_seconds: 6 },
    { agent_id: "new.one", turns: 1, failed: 1, median_reply_seconds: null },
  ]);
  assert.equal(totals.turns, 14);
  assert.equal(totals.failed, 2);
  assert.equal(totals.slowest?.agent_id, "sales.bot");
  assert.equal(agentTotals([]).slowest, null);
});

test("a failure rate is a whole percent, or nothing when nothing ran", () => {
  assert.equal(failureRate(1, 3), 33);
  assert.equal(failureRate(0, 0), null);
});

test("a device's sandbox and a reconnect read plainly", () => {
  assert.equal(sandboxLine({ sandboxed: null, runs_outside_sandbox: false }), "not linked yet");
  assert.equal(sandboxLine({ sandboxed: false, runs_outside_sandbox: false }), "runs commands without a sandbox");
  assert.equal(sandboxLine({ sandboxed: true, runs_outside_sandbox: true }), "sandboxed; may run outside it when approved");
  assert.equal(reconnectReason("refresh_refused"), "the service refused to renew it");
  assert.equal(reconnectReason("validation_failed"), "it no longer works");
  assert.equal(reconnectReason("check_failed"), "it no longer works");
  assert.equal(reconnectReason("expired"), "it expired");
  assert.equal(entryServes("_all"), "all their projects");
  assert.equal(entryServes("research"), "project research");
});
