/**
 * Motet - Ops Dashboard - Automation Rules
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-30
 *
 * Description:
 *     What a schedule's row says, kept apart from React so it is
 *     unit-tested: what it runs, in words and with the page that holds it
 *     (an agent, a workflow, a tool, or a command), and how its last run
 *     went; and which schedules run a workflow.
 *
 * Dependencies:
 *     - none (pure TypeScript)
 *
 * Usage:
 *     const target = scheduleTarget(row.command_type, row.command_data);
 *     const last = lastRunText(row);
 */

export interface ScheduleTarget {
  label: string;
  /** The page that holds what it runs. */
  path: string;
}

/** What a scheduled command runs: an agent's turn, a workflow, a tool, or another command. */
export function scheduleTarget(commandType: string, commandData?: Record<string, unknown> | null): ScheduleTarget {
  const data = commandData ?? {};
  const text = (value: unknown) => (typeof value === "string" && value.trim() ? value.trim() : "");
  switch (commandType) {
    case "core.agent_turn": {
      const agent = text(data.agent_id);
      return { label: agent ? `Agent ${agent}` : "The default agent", path: "/agents" };
    }
    case "core.workflow_execution": {
      const workflow = text(data.workflow_id);
      return { label: workflow ? `Workflow ${workflow}` : "A workflow", path: "/automations/workflows" };
    }
    case "core.tool_execution": {
      const tool = text(data.tool_name);
      return { label: tool ? `Tool ${tool}` : "A tool", path: "/tools" };
    }
    default:
      return { label: `Command ${commandType}`, path: "/tools/commands" };
  }
}

export interface LastRunFields {
  last_execution_at?: string | null;
  consecutive_failures?: number | null;
}

/** "Not run yet", "Succeeded" or "Failed (3 in a row)". */
export function lastRunText(row: LastRunFields): { text: string; failed: boolean } {
  if (!row.last_execution_at) return { text: "Not run yet", failed: false };
  const failures = row.consecutive_failures ?? 0;
  if (failures > 0) return { text: failures > 1 ? `Failed (${failures} in a row)` : "Failed", failed: true };
  return { text: "Succeeded", failed: false };
}

export interface ScheduledCommand {
  schedule_id: string;
  name: string;
  status?: string;
  command_type: string;
  command_data?: Record<string, unknown> | null;
}

/** A workflow's last dotted part: ``acme.web_research`` and ``web_research`` are the same workflow. */
function localName(workflowId: string): string {
  return workflowId.split(".").pop() || workflowId;
}

/** The schedules that run ``workflowId`` (by its full id, or its local name when either side has no namespace). */
export function schedulesUsing<T extends ScheduledCommand>(workflowId: string, schedules: readonly T[]): T[] {
  return schedules.filter((s) => {
    if (s.command_type !== "core.workflow_execution") return false;
    const named = typeof s.command_data?.workflow_id === "string" ? (s.command_data.workflow_id as string) : "";
    if (!named) return false;
    if (named === workflowId) return true;
    const bare = !named.includes(".") || !workflowId.includes(".");
    return bare && localName(named) === localName(workflowId);
  });
}
