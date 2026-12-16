/**
 * Motet - Ops Dashboard - The admin's words
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-16
 *
 * Description:
 *     Tenant pages say what ran in the organization's words, not the
 *     platform's: where a log line or an hour of compute came from (an
 *     agent, an MCP server, a bundle, a workspace, never a "seat" or a
 *     "worker"), what printed it, and an error stream as error output. The
 *     operator's term stays on operator pages and in tooltips. One place
 *     for the words, so Logs and Cost say the same thing.
 *
 * Usage:
 *     roleWord("worker")      // "Agents"
 *     mcpStateWord("failed")  // "failed to start"
 *     bundleStateWord("failed")  // "failed to start"
 *     sourceWord("egress")    // "blocked network request"
 *     streamWord("stderr")    // "error output"
 *
 * Notes:
 *     - Run: npx tsx --test src/api/vocabulary.test.ts
 *     - An unknown value is shown as it is: a new role or source still reads.
 */

/** What ran: the seat roles, as the organization knows them. */
const ROLE_WORDS: Record<string, string> = {
  worker: "Agents",
  mcp_server: "MCP server",
  workspace: "Workspace",
  bundle: "Bundle",
  media: "Media",
  device_broker: "Devices",
  valkey: "Data store",
};

/** What printed a log line. */
const SOURCE_WORDS: Record<string, string> = {
  bundle: "bundle",
  mcp: "MCP server",
  workspace: "workspace",
  egress: "blocked network request",
  runtime: "runtime",
  host: "start and stop",
  platform: "platform",
};

/** An MCP server's state. */
const MCP_STATE_WORDS: Record<string, string> = {
  running: "connected",
  ready: "ready (on demand)",
  starting: "starting",
  failed: "failed to start",
  disabled: "disabled",
  auth_required: "needs sign-in",
  not_started: "not started",
  tool_changes: "tools changed since review",
};

/** An installed bundle's one state. */
const BUNDLE_STATE_WORDS: Record<string, string> = {
  installed: "installed",
  starting: "starting",
  failed: "failed to start",
};

/** The roles and log sources Logs filters on, in the order it lists them. */
export const LOG_ROLES = ["worker", "mcp_server", "workspace", "bundle", "media", "device_broker", "valkey"];
export const LOG_SOURCES = ["bundle", "mcp", "workspace", "egress", "runtime", "host", "platform"];

export function mcpStateWord(state: string | null | undefined): string {
  if (!state) return "unknown";
  return MCP_STATE_WORDS[state] ?? state;
}

export function bundleStateWord(state: string | null | undefined): string {
  if (!state) return "—";
  return BUNDLE_STATE_WORDS[state] ?? state;
}

export function roleWord(role: string | null | undefined): string {
  if (!role) return "—";
  return ROLE_WORDS[role] ?? role;
}

export function sourceWord(source: string | null | undefined): string {
  if (!source) return "—";
  return SOURCE_WORDS[source] ?? source;
}

/** A log line's stream: ``stderr`` is error output; the others need no word. */
export function streamWord(stream: string | null | undefined): string | null {
  return stream === "stderr" ? "error output" : null;
}

/** Hours to two places, the way Cost shows compute time. */
export function hoursText(value: number | null | undefined): string {
  return (value || 0).toFixed(2);
}

/** A median reply in seconds, as Home and Agents show it. */
export function replyText(seconds: number): string {
  return `${seconds.toFixed(1)} s`;
}
