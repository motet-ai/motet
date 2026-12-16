/**
 * Motet - Ops Dashboard - Project Detail Rules
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-30
 *
 * Description:
 *     What is set for one project across Manage, in one list, kept apart
 *     from React so it is unit-tested. Each line counts the project's own
 *     settings beside those for every project and names the page where it
 *     is changed: tool rules, approvers, provider tools, check settings,
 *     the action record and its reviewers, project facts and file sharing.
 *     It only reads; every setting is still changed in one place.
 *
 * Dependencies:
 *     - ./oversightRules, ./checksRules, ./actionRecordRules, ./privacyRules (types, labels)
 *     - @motet/client: countText
 *
 * Usage:
 *     const lines = projectSettingLines("research", { rules, approvers, ... });
 *
 * Notes:
 *     - A setting for one agent in the project counts as the project's.
 *     - Missing inputs (a read that failed or is loading) leave their line out.
 */
import { countText } from "@motet/client";
import type { ApproverList, ProviderToolSettings, ToolRuleList } from "./oversightRules";
import type { CheckSettingsList } from "./checksRules";
import type { RecordScopeList, ReviewerList } from "./actionRecordRules";
import { AGENT_ACCOUNTS_TITLE, agentAccountsLabel, fileSharingLabel, workflowSharingLabel } from "./privacyRules";

export interface ProjectSettingLine {
  key: string;
  label: string;
  /** The project's own, in words. */
  value: string;
  /** Where it is changed. */
  path: string;
  /** That page's own query parameters (a tab of it). */
  params?: Record<string, string>;
}

export interface ProjectSettingInputs {
  rules?: ToolRuleList;
  approvers?: ApproverList;
  providerTools?: ProviderToolSettings;
  checks?: CheckSettingsList;
  recordScopes?: RecordScopeList;
  reviewers?: ReviewerList;
  factCount?: number;
  fileSharing?: string | null;
  workflowSharing?: string | null;
  /** Whether members may give the agent's own code their accounts; undefined while the project is not read. */
  agentAccounts?: boolean;
}

type Scoped = { project_id?: string | null };

function split<T extends Scoped>(rows: T[], projectId: string): { here: T[]; wide: T[] } {
  return {
    here: rows.filter((row) => row.project_id === projectId),
    wide: rows.filter((row) => !row.project_id),
  };
}

function counted(here: number, wide: number, noun: string): string {
  const own = here ? `${countText(here, noun)} for this project` : `no ${noun}s of its own`;
  return wide ? `${own}, ${countText(wide, noun)} for every project` : own;
}

export function projectSettingLines(projectId: string, inputs: ProjectSettingInputs): ProjectSettingLine[] {
  const lines: ProjectSettingLine[] = [];
  if (inputs.rules) {
    const { here, wide } = split(inputs.rules.rules, projectId);
    lines.push({ key: "rules", label: "Tool rules", value: counted(here.length, wide.length, "rule"),
      path: "/oversight/tool-policy" });
  }
  if (inputs.approvers) {
    const { here, wide } = split(inputs.approvers.approvers, projectId);
    const value = here.length || wide.length
      ? counted(here.length, wide.length, "approver")
      : "none: your organization's admins approve";
    lines.push({ key: "approvers", label: "Approvers", value, path: "/oversight/tool-policy" });
  }
  if (inputs.providerTools) {
    const settings = inputs.providerTools.settings.filter((s) => !s.agent_id);
    const own = settings.find((s) => s.project_id === projectId);
    const wide = settings.find((s) => !s.project_id);
    const mode = own?.mode ?? wide?.mode ?? inputs.providerTools.default_mode;
    const from = own ? "set for this project" : wide ? "the organization's setting" : "the default";
    lines.push({ key: "provider-tools", label: "Provider tools", value: `${mode} (${from})`,
      path: "/oversight/tool-policy" });
  }
  if (inputs.checks) {
    const { here, wide } = split(inputs.checks.settings, projectId);
    lines.push({ key: "checks", label: "Check settings", value: counted(here.length, wide.length, "setting"),
      path: "/oversight/checks" });
  }
  if (inputs.recordScopes) {
    const { here, wide } = split(inputs.recordScopes.scopes, projectId);
    const kept = [...here, ...wide].map((s) => s.retention_days);
    const value = here.length
      ? `on, kept ${Math.max(...kept)} days`
      : wide.length
        ? `on for every project, kept ${Math.max(...kept)} days`
        : "off";
    lines.push({ key: "action-record", label: "Action record", value, path: "/oversight/action-record" });
  }
  if (inputs.reviewers) {
    const { here, wide } = split(inputs.reviewers.reviewers, projectId);
    lines.push({ key: "reviewers", label: "Reviewers", value: counted(here.length, wide.length, "reviewer"),
      path: "/oversight/action-record" });
  }
  if (inputs.factCount !== undefined) {
    lines.push({ key: "facts", label: "Project facts", value: countText(inputs.factCount, "fact"),
      path: "/data/memory", params: { tab: "project" } });
  }
  if (inputs.fileSharing !== undefined) {
    lines.push({ key: "file-sharing", label: "File sharing", value: fileSharingLabel(inputs.fileSharing),
      path: "/organization" });
  }
  if (inputs.workflowSharing !== undefined) {
    lines.push({ key: "workflow-sharing", label: "Workflow sharing",
      value: workflowSharingLabel(inputs.workflowSharing), path: "/organization" });
  }
  if (inputs.agentAccounts !== undefined) {
    lines.push({ key: "agent-accounts", label: AGENT_ACCOUNTS_TITLE, value: agentAccountsLabel(inputs.agentAccounts),
      path: "/organization" });
  }
  return lines;
}
