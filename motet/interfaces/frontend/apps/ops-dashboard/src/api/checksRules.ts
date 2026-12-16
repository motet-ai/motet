/**
 * Motet - Ops Dashboard - Machine check rules
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-30
 *
 * Description:
 *     The shapes of the machine checks API (``/api/v1/checks``) as Manage
 *     reads them, and the pure rules the Checks page uses: check and mode
 *     labels, what a flag found in words, and where it looked.
 *
 * Usage:
 *     CHECK_LABELS.secrets                 // "Secrets"
 *     flagWhat(flag)                       // "an AWS access key in mcp.github.create_issue's arguments"
 *
 * Notes:
 *     - Tested by ``checksRules.test.ts`` (``npm test``).
 */
import type { PrincipalLabels } from "./principals";

export type CheckName = "secrets" | "personal_data" | "tool_injection";
export type CheckMode = "off" | "flag" | "block";

export interface CheckSummary {
  check: CheckName;
  description: string;
  mode: CheckMode;
  default_mode: CheckMode;
}

export interface CheckSetting {
  setting_id: string;
  check: CheckName;
  mode: CheckMode;
  project_id?: string | null;
  agent_id?: string | null;
  created_by: string;
  created_at: string;
}

export interface CheckSettingsList {
  checks: CheckSummary[];
  settings: CheckSetting[];
  principals: PrincipalLabels;
}

export interface Flag {
  outcome_id: string;
  check: CheckName;
  verdict: "flag" | "block";
  categories: string[];
  location: string;
  tool_name: string;
  principal_id: string;
  project_id: string;
  agent_id: string;
  conversation_id: string;
  task_id: string;
  created_at: string;
}

export interface FlagList {
  flags: Flag[];
  principals: PrincipalLabels;
}

export const CHECK_LABELS: Record<CheckName, string> = {
  secrets: "Secrets",
  personal_data: "Personal data",
  tool_injection: "Injection in tool results",
};

export const MODE_LABELS: Record<CheckMode, string> = { off: "Off", flag: "Flag", block: "Block" };

const CATEGORY_LABELS: Record<string, string> = {
  aws_access_key: "an AWS access key",
  private_key: "a private key",
  github_token: "a GitHub token",
  slack_token: "a Slack token",
  provider_api_key: "an API key",
  google_api_key: "a Google API key",
  stripe_live_key: "a Stripe live key",
  jwt: "a signed token (JWT)",
  card_number: "a card number",
  us_ssn: "a social security number",
  iban: "a bank account number (IBAN)",
  instructions_to_agent: "instructions to the agent",
  data_exfiltration: "a request to send data out",
  tool_call_request: "a request to call tools",
  unchecked: "content that could not be checked",
};

/** What a flag found and where, in words. */
export function flagWhat(flag: Pick<Flag, "categories" | "location" | "tool_name">): string {
  const labels = flag.categories.map((c) => CATEGORY_LABELS[c] ?? c);
  const what = labels.length <= 1 ? labels[0] ?? "something" : `${labels.slice(0, -1).join(", ")} and ${labels[labels.length - 1]}`;
  if (flag.location === "reply") return `${what} in the agent's reply`;
  if (flag.location === "tool_result") return `${what} in what ${flag.tool_name} returned`;
  return `${what} in ${flag.tool_name}'s arguments`;
}
